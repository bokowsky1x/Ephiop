import asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta
from html import escape
import re
import time
import logging
from types import SimpleNamespace

from telethon import errors
from telethon.tl.types import MessageMediaEmpty, MessageMediaWebPage
from telethon.utils import get_peer_id

from ai_dialogue import (DIALOGUE_PAUSE_SECONDS, LOSS_INTENT, LOSS_REPLIES, SOCIAL_INTENTS, allows_social_reply, current_username, dialogue_history,
                         dialogue_payload, is_address_ping, is_addressed, is_social_dialogue, ping_result)
from ai_engine import (BONUS_RULE_INTENTS, EXTERNAL_CASINO_REQUEST, INFO_INTENTS, SCAM_INTENTS, SUPPORT_INTENTS, WITHDRAWAL_METHOD, AnalysisError, analyze, failure_message,
                       fingerprint, image_content, redact, redact_message_text, short_template_result, translate_reply)
from ai_images import generate_picture, image_notice, image_prompt, reserve_image
from ai_knowledge import ingest, telegram_source, verified_facts, archive
from ai_links import has_blocked_link, has_payment_receipt_link, message_links
from ai_locales import (LANGUAGE_LABELS, LANGUAGE_SCRIPTS, NOTICE_LANGUAGES, custom_notice, has_language_hint,
                        locale_payload, matches_language_script, resolve_message_language)
from ai_moderation import (is_official_channel_post, matched_rules, moderation_rules, project_payload, remember_chat_spam,
                           spam_learning_sample)
from ai_queue import (MAX_ACTIVE_CHATS, MAX_AGE, MAX_ATTEMPTS, MAX_IMAGES, collect_message, intake_images, intake_members,
                      intake_reply_claimed, read_intake_members, retry_delay, split_intake)
from models import Account, AIAgent, AIDecision, AIFact, AIMessage, AIUserContext, db, project_settings_owner

SUPPORT_TEMPLATES = {
    'MANAGER_VERIFICATION': 'manager_verification_text',
    'BONUS_HELP': 'bonus_help_text',
    'SUBSCRIPTION_PROMO_CODE': 'subscription_promo_code',
}
GENERAL_SUPPORT_TOPICS = {'ACCOUNT_PROBLEM', 'TECHNICAL_PROBLEM', 'SUPPORT_REQUEST'}
DEFAULT_SUPPORT_SCENARIOS = {
    'MANAGER_VERIFICATION': {
        'RUSSIAN': 'По переписке в личных сообщениях нельзя подтвердить личность менеджера. Проверьте контакт через официальную поддержку. Никому не отправляйте пароли, коды или деньги по просьбе из личных сообщений.',
        'ENGLISH': 'A private conversation cannot confirm a manager’s identity. Verify the contact through official support. Never send passwords, codes or money in response to a private message.',
    },
    'BONUS_HELP': {
        'RUSSIAN': 'Условия конкретного бонуса указаны в правилах акции. Чтобы проверить статус или прогресс бонуса, обратитесь в официальную поддержку.',
        'ENGLISH': 'The promotion rules explain the terms of the specific bonus. To check its status or progress, contact official support.',
    },
}
SUBSCRIPTION_PROMO_REPLIES = {
    'RUSSIAN': (
        'Если вы ещё не использовали промокод за подписку, вот он: {code}. '
        'Следите за нашими постами в основном Telegram-канале. Каждую неделю там публикуются новые промокоды.'
    ),
    'ENGLISH': (
        'If you haven’t used your subscription promo code yet, here it is: {code}. '
        'Follow our posts in the main Telegram channel. New promo codes are published there every week.'
    ),
    'PORTUGUESE': (
        'Se você ainda não usou o código promocional por seguir o canal, aqui está: {code}. '
        'Acompanhe as publicações no nosso canal principal do Telegram. Toda semana publicamos novos códigos promocionais.'
    ),
}
WITHDRAWAL_METHOD_REPLY = {
    'RUSSIAN': (
        'Средства выводятся тем же способом, которым вы пополняли счёт. '
        'Если возникли проблемы, обратитесь в службу поддержки казино через официальный сайт.'
    ),
    'ENGLISH': (
        'Withdrawals are made using the same method you used to make your deposit. '
        "If you experience any issues, please contact the casino's support team through the official website."
    ),
}
FIXED_INFO_REPLIES = {
    WITHDRAWAL_METHOD: (WITHDRAWAL_METHOD_REPLY, 'Подготовлен ответ о способе вывода'),
    EXTERNAL_CASINO_REQUEST: ({
        'RUSSIAN': 'Я отвечаю на вопросы по этому проекту. Могу подсказать, где найти его правила и контакты поддержки.',
        'ENGLISH': 'I can help with questions about this project, including where to find its rules and official support.',
    }, 'Подготовлен ответ о тематике чата'),
}
SENSITIVE = {'PERSONAL_DATA', 'PAYMENT_DATA', 'IDENTITY_DOCUMENT'}
MODERATION_ACTIONS = frozenset(('DELETE', 'BAN', 'DELETE_BAN'))
PROTECTED_SENDER_ROLES = frozenset(('OWNER', 'ADMIN', 'MODERATOR', 'ANONYMOUS_ADMIN', 'OWN_ACCOUNT', 'ALLOWLISTED'))
STAFF_REVIEW = 'Автор имеет права управления чатом. Действие передано на ручную проверку'
ALLOWLISTED_RESULT = 'Автор в белом списке этого чата'
OFFICIAL_POST_RESULT = 'Публикация официального канала проекта'
SPAM_COMMAND = re.compile(r'(?:спам|/?spam)(?:\s*:\s*(.{1,300}))?', re.I)
SLASH_COMMAND = re.compile(r'^\s*/(?:spam(?=:)|[^\W\d]\w{0,31}(?:@[A-Za-z0-9_]{3,32})?(?=\s|$))', re.I)
SLASH_COMMAND_INTENT = 'SLASH_COMMAND'
FINAL_STATES = {'SENT', 'DELETED', 'BANNED', 'DELETED_BANNED', 'PARTIAL', 'UNCERTAIN', 'RUNNING'}
logger = logging.getLogger(__name__)
DELETE_FLAGS = {'PERSONAL_DATA': 'delete_personal_data', 'PAYMENT_DATA': 'delete_payment_data',
                'IDENTITY_DOCUMENT': 'delete_identity_documents'}


SUPPORT_CHANNELS = {
    'ENGLISH': (
        'Please use the live support chat on the official website.',
        'You can also email official support at {email}.',
    ),
    'RUSSIAN': (
        'Напишите в онлайн-чат поддержки на официальном сайте.',
        'Также можно написать на официальную почту поддержки {email}.',
    ),
    'ARABIC': (
        'يرجى التواصل مع الدعم عبر الدردشة المباشرة على الموقع الرسمي.',
        'يمكنك أيضًا مراسلة الدعم الرسمي عبر البريد الإلكتروني {email}.',
    ),
    'AMHARIC': (
        'በኦፊሴላዊው ድረ ገጽ ላይ ባለው የቀጥታ ቻት ድጋፍን ያነጋግሩ።',
        'ወይም ወደ ኦፊሴላዊው የድጋፍ ኢሜይል {email} ይጻፉ።',
    ),
    'OROMO': (
        'Deeggarsa karaa chaatii kallattii marsariitii rasmii qunnamaa.',
        'Yookaan imeelii deeggarsa rasmii {email} irratti barreessaa.',
    ),
    'AMHARIC_LATIN': (
        'Be official website lay yalew live chat bemetekem support anegagru.',
        'Weyim wede official support email {email} tsafu.',
    ),
}
SUPPORT_STATUS_NOTICES = {
    'ENGLISH': 'I cannot check payment or account status.',
    'RUSSIAN': 'Я не могу проверить статус платежа или аккаунта.',
    'ARABIC': 'لا يمكنني التحقق من حالة الدفعة أو الحساب.',
    'AMHARIC': 'የክፍያ ወይም የአካውንት ሁኔታን ማረጋገጥ አልችልም።',
    'OROMO': "Haala kaffaltii yookaan akkaawuntii keessanii mirkaneessuu hin danda'u.",
    'AMHARIC_LATIN': 'Ye payment weyim account status maregageT alchilm.',
}


def _legacy_privacy_warning(language):
    return {'AMHARIC': 'እባክዎ የግል ወይም የክፍያ መረጃ ያለባቸውን ስክሪንሾቶች በዚህ ቻት አይላኩ።',
            'OROMO': 'Odeeffannoo dhuunfaa yookaan kaffaltii chaatii uummataa keessatti hin qoodinaa.',
            'AMHARIC_LATIN': 'Ye gil weyim ye payment mereja be public chat wist ayasayU.'}.get(
                language, 'Do not publish personal or payment details in the public chat. Never send money or credentials to people claiming to be support.')


def support_reply(language, agent=None, *, general=False):
    custom = custom_notice(agent, language, 'support_text')
    contact = agent.support_contact if agent else 'support@betjam.com'
    live_chat, email = SUPPORT_CHANNELS.get(language, SUPPORT_CHANNELS['ENGLISH'])
    intro = custom or ('' if general else SUPPORT_STATUS_NOTICES.get(language, SUPPORT_STATUS_NOTICES['ENGLISH']))
    if contact and contact in intro:
        return f'{intro} {live_chat}'
    if contact and not contact.lower().startswith('https://'):
        return ' '.join(filter(None, (intro, live_chat, email.format(email=contact))))
    return ' '.join(filter(None, (intro, live_chat, contact)))


def privacy_warning(language, payment=False, support=True, agent=None):
    custom = custom_notice(agent, language, 'privacy_text')
    if custom:
        warning = custom
    elif language == 'RUSSIAN':
        warning = 'Не публикуйте персональные или платёжные данные в общем чате. Никому не передавайте пароли и коды.'
    elif language in NOTICE_LANGUAGES:
        warning = _legacy_privacy_warning(language)
    else:
        return ''
    if payment and support:
        warning += ' ' + support_reply(language, agent, general=True)
    return warning


def notice_source_language(agent, language, *template_fields):
    owner = project_settings_owner(agent)
    if any(getattr(owner, field) for field in template_fields):
        return owner.fallback_language
    if language in NOTICE_LANGUAGES:
        return language
    return owner.fallback_language if owner.fallback_language in NOTICE_LANGUAGES else 'ENGLISH'


def warning_language(agent, language, classification):
    fields = ('privacy_text', 'support_text') if classification == 'PAYMENT_DATA' and agent.support_router else ('privacy_text',)
    return notice_source_language(agent, language, *fields)


def general_support(decision):
    return decision.intent in GENERAL_SUPPORT_TOPICS and decision.classification == 'SAFE'


def training_admin_owner(agent):
    return db.session.get(AIAgent, agent.shared_agent_id) if agent.shared_agent_id else agent


def reply_source_language(agent, decision):
    if decision.intent == 'SUBSCRIPTION_PROMO_CODE':
        return decision.language if decision.language in SUBSCRIPTION_PROMO_REPLIES else 'ENGLISH'
    if decision.intent in FIXED_INFO_REPLIES:
        return decision.language if decision.language in FIXED_INFO_REPLIES[decision.intent][0] else 'ENGLISH'
    if decision.intent == LOSS_INTENT:
        return decision.language if decision.language in LOSS_REPLIES else 'ENGLISH'
    if decision.intent in SUPPORT_TEMPLATES:
        if decision.intent in DEFAULT_SUPPORT_SCENARIOS and not getattr(agent, SUPPORT_TEMPLATES[decision.intent]):
            return 'RUSSIAN' if decision.language == 'RUSSIAN' else 'ENGLISH'
        return project_settings_owner(agent).fallback_language
    if decision.classification in SENSITIVE:
        return warning_language(agent, decision.language, decision.classification)
    if decision.intent in SUPPORT_INTENTS:
        if decision.language in SUPPORT_CHANNELS and not project_settings_owner(agent).support_text:
            return decision.language
        return notice_source_language(agent, decision.language, 'support_text')
    if decision.model == 'Прямое обращение' and decision.language not in NOTICE_LANGUAGES:
        return 'ENGLISH'
    return decision.language


def policy(agent, decision, facts, rules=None):
    rules = moderation_rules(getattr(agent, 'id', None)) if rules is None else rules
    community_violation = decision.classification == 'RULE_VIOLATION' and decision.intent in ('COMMUNITY_RULE_VIOLATION', 'SPAM')
    sensitive = decision.classification in SENSITIVE
    if sensitive:
        decision.intent = decision.classification
        decision.reply = privacy_warning(warning_language(agent, decision.language, decision.classification),
                                         payment=decision.classification == 'PAYMENT_DATA', support=agent.support_router, agent=agent)
        if decision.has_image and not agent.vision:
            return 'REVIEW', 'Изображение требует проверки: Vision отключён'
        if decision.action == 'DELETE' and (
                not agent.allow_delete or not getattr(agent, DELETE_FLAGS[decision.classification])
                or (getattr(decision, 'payment_record', False) and decision.confidence < agent.vision_confidence)):
            decision.action = 'WARN'
    if (decision.intent in SOCIAL_INTENTS and decision.action in ('REPLY', 'WARN')
            and not allows_social_reply(decision.intent, addressed=is_social_dialogue(agent, decision),
                                        greetings=agent.community_replies, has_reply=getattr(decision, 'has_reply', False))):
        return 'IGNORED', 'Реплика не требует ответа ассистента'
    if decision.action in ('REPLY', 'WARN') and decision.language not in LANGUAGE_LABELS:
        return 'REVIEW', 'Язык текущего сообщения не удалось определить'
    template_field = SUPPORT_TEMPLATES.get(decision.intent)
    fixed_reply = FIXED_INFO_REPLIES.get(decision.intent)
    if template_field or fixed_reply:
        decision.reply = ''
        if decision.action != 'REPLY' or decision.classification != 'SAFE' or decision.confidence < agent.reply_confidence:
            return 'REVIEW', 'Уточните запрос участника'
        if fixed_reply:
            replies, reason = fixed_reply
            decision.reply = replies[reply_source_language(agent, decision)]
            return 'READY', reason
        decision.reply = getattr(agent, template_field)
        if decision.intent == 'SUBSCRIPTION_PROMO_CODE':
            if not decision.reply:
                return 'REVIEW', 'В настройках модерации не задан промокод за подписку'
            decision.reply = subscription_promo_reply(decision.reply, decision.language)
            return 'READY', 'Подготовлен ответ с актуальным промокодом'
        if not decision.reply and agent.support_router and decision.intent in DEFAULT_SUPPORT_SCENARIOS:
            language = 'RUSSIAN' if decision.language == 'RUSSIAN' else 'ENGLISH'
            decision.reply = DEFAULT_SUPPORT_SCENARIOS[decision.intent][language]
            if agent.support_contact:
                decision.reply += ' ' + agent.support_contact
            return 'READY', 'Подготовлен стандартный ответ поддержки'
        if not decision.reply:
            return 'REVIEW', 'Задайте шаблон для этого сценария в настройках поддержки'
        return 'READY', 'Подготовлен ответ из шаблона поддержки'
    if decision.intent == LOSS_INTENT and decision.classification == 'SAFE' and not (decision.rule_ids or decision.fact_ids):
        decision.reply = ''
        if decision.action == 'IGNORE' or (decision.action == 'REPLY' and not agent.loss_replies):
            return 'IGNORED', 'Ответ о риске проигрыша не требуется'
        if decision.action != 'REPLY' or decision.confidence < agent.reply_confidence:
            return 'REVIEW', 'Недостаточно контекста для ответа о проигрыше'
        decision.reply = LOSS_REPLIES[reply_source_language(agent, decision)]
        return 'READY', 'Подготовлен ответ о риске проигрыша'
    if decision.intent in {'HOW_TO_REGISTER', 'GAMBLING_INSTRUCTIONS', 'UNKNOWN'}:
        return 'REVIEW', 'Требуется ответ человека'
    if decision.action in {'HUMAN_REVIEW', 'ESCALATE', 'MODERATE'}:
        return 'REVIEW', 'Проверка модератором'
    if decision.action == 'IGNORE' or decision.intent in {'CONTEST_ANSWER', 'SIMPLE_REACTION'}:
        return 'IGNORED', 'Ответ не нужен'
    if decision.action in ('BAN', 'DELETE_BAN'):
        if not community_violation or not matched_rules(decision, rules, decision.action) or not agent.allow_ban:
            return 'REVIEW', 'Бан не разрешён или нет подтверждённого правила бана'
        if decision.action == 'DELETE_BAN' and not agent.allow_delete:
            return 'REVIEW', 'Для удаления и бана нужны оба разрешения'
        if decision.has_image and not agent.vision:
            return 'REVIEW', 'Изображение требует проверки: Vision отключён'
        threshold = max(agent.ban_confidence, agent.vision_confidence) if decision.has_image else agent.ban_confidence
        if decision.action == 'DELETE_BAN':
            threshold = max(threshold, agent.moderation_confidence)
        if decision.confidence < threshold:
            return 'REVIEW', 'Недостаточная уверенность для бана'
        return 'READY', 'Рекомендованы удаление и бан по правилу сообщества' if decision.action == 'DELETE_BAN' else 'Рекомендован бан по правилу сообщества; права и автор проверяются перед действием'
    if decision.action == 'DELETE':
        scam = decision.intent in SCAM_INTENTS and agent.scam_detection
        community_delete = community_violation and matched_rules(decision, rules, 'DELETE')
        threshold = agent.vision_confidence if decision.has_image else agent.moderation_confidence
        if not (sensitive or scam or community_delete) or not agent.allow_delete or (decision.has_image and not agent.vision):
            return 'REVIEW', 'Автоудаление не разрешено для этой категории'
        if decision.confidence < threshold:
            return 'REVIEW', 'Недостаточная уверенность для удаления'
        return 'READY', 'Рекомендовано удаление'
    if decision.action not in {'REPLY', 'WARN'} or decision.confidence < agent.reply_confidence:
        return 'REVIEW', 'Недостаточная уверенность для ответа'
    if sensitive:
        if not decision.reply:
            return 'REVIEW', 'Нет проверенного предупреждения на этом языке'
        return 'READY', 'Предупреждение о персональных данных подготовлено'
    if decision.intent in SUPPORT_INTENTS:
        if not agent.support_router or decision.confidence < 0.75:
            return 'REVIEW', 'Проверка обращения в поддержку'
        decision.reply = support_reply(reply_source_language(agent, decision), agent, general=general_support(decision))
        if not decision.reply:
            return 'REVIEW', 'Нет проверенного ответа поддержки на этом языке'
    else:
        if not decision.reply.strip() or redact(decision.reply, 1000) != decision.reply or re.search(r'https?://|www\.|t\.me/', decision.reply, re.I):
            return 'REVIEW', 'Нужно проверить текст ответа'
        if decision.intent in INFO_INTENTS:
            available = {fact['id']: fact for fact in facts}
            if not agent.information or not decision.fact_ids or any(value not in available for value in decision.fact_ids):
                return 'REVIEW', 'Нет подтверждённого свежего источника'
        elif decision.intent in BONUS_RULE_INTENTS:
            if (decision.classification != 'SAFE' or decision.action != 'REPLY'
                    or decision.fact_ids or any(char.isdecimal() for char in decision.reply)):
                return 'REVIEW', 'Условия бонуса требуют проверки'
        elif decision.intent in SCAM_INTENTS:
            if not agent.scam_detection:
                return 'REVIEW', 'Защита от мошенничества отключена'
        elif decision.intent in SENSITIVE:
            decision.reply = privacy_warning(decision.language, agent=agent)
            if not decision.reply:
                return 'REVIEW', 'Нет проверенного предупреждения на этом языке'
        elif decision.intent not in SOCIAL_INTENTS:
            return 'REVIEW', 'Категория требует проверки'
    return 'READY', 'Ответ подготовлен'


def subscription_promo_reply(code, language):
    template = SUBSCRIPTION_PROMO_REPLIES.get(language, SUBSCRIPTION_PROMO_REPLIES['ENGLISH'])
    return template.format(code=code)


def remember_assistant_message(agent, decision, sent, text=''):
    if type(getattr(sent, 'id', None)) is int:
        db.session.add(AIMessage(agent_id=agent.id, message_id=sent.id, user_id=decision.user_id,
                                 text=redact(text), fingerprint=fingerprint(sent), is_ai=True))


def is_slash_command(message):
    text = getattr(message, 'raw_text', None) or getattr(message, 'text', '') or ''
    if not SLASH_COMMAND.match(text):
        return False
    media = getattr(message, 'media', None)
    if isinstance(media, MessageMediaWebPage):
        return True
    return ((media is None or isinstance(media, MessageMediaEmpty))
            and not getattr(message, 'photo', None) and not getattr(message, 'document', None))


class AIAssistant:
    def __init__(self, manager):
        self.manager = manager
        self.image_tasks = set()
        self.locks = defaultdict(asyncio.Lock)
        self.queue_tasks = {}
        self.last_queued_chat = 0
        self.analysis_times = defaultdict(deque)
        self.reply_translations = {}

    async def localize_reply(self, agent, source, source_language, target_language, *,
                             shared_template=False, configured_scenario=False):
        same_script = matches_language_script(source, target_language)
        ambiguous_template = configured_scenario and LANGUAGE_SCRIPTS.get(target_language) in (None, 'LATIN')
        if (source_language == target_language and same_script and not ambiguous_template
                and (not shared_template or target_language != 'CUSTOM'
                     or project_settings_owner(agent).custom_language == agent.custom_language)):
            return source
        target = agent.custom_language if target_language == 'CUSTOM' else LANGUAGE_LABELS.get(target_language)
        if not target:
            raise AnalysisError('Не удалось определить язык для перевода ответа')
        key = (source, target)
        if key not in self.reply_translations:
            translated = await translate_reply(self.manager.app, source, target)
            if not matches_language_script(translated, target_language):
                raise AnalysisError('Перевод шаблона вернулся на другом языке')
            if len(self.reply_translations) >= 128:
                self.reply_translations.pop(next(iter(self.reply_translations)))
            self.reply_translations[key] = translated
        return self.reply_translations[key]

    def account_ready(self, agent):
        account = db.session.get(Account, agent.account_id) if agent.account_id else None
        client = self.manager.clients.get(agent.account_id)
        return bool(account and account.is_active and account.status == 'authorized' and client
                    and self.manager.client_connected(client) and agent.consent and agent.mode != 'OFF')

    @staticmethod
    async def sender_is_allowlisted(client, sender_id, usernames):
        if not usernames or sender_id <= 0:
            return False
        try:
            user = await asyncio.wait_for(client.get_entity(sender_id), 10)
        except (AttributeError, ValueError, OSError, TimeoutError, errors.RPCError):
            return None
        if getattr(user, 'id', None) != sender_id:
            return None
        names = {str(getattr(user, 'username', None) or '').casefold()}
        names.update(alias.username.casefold() for alias in getattr(user, 'usernames', None) or () if alias.active)
        return not names.isdisjoint(usernames.splitlines())

    async def sender_role(self, client, chat_id, message, expected_id, usernames=''):
        sender = getattr(message, 'sender_id', None)
        if type(sender) is not int or sender == 0 or str(sender) != expected_id:
            return 'UNKNOWN'
        if sender < 0:
            return 'ANONYMOUS_ADMIN' if sender == chat_id else 'CHANNEL'
        if any(sender == getattr(account, '_self_id', None) for account in self.manager.clients.values()):
            return 'OWN_ACCOUNT'
        allowlisted = await self.sender_is_allowlisted(client, sender, usernames)
        if allowlisted is True:
            return 'ALLOWLISTED'
        if allowlisted is None:
            return 'UNKNOWN'
        try:
            rights = await asyncio.wait_for(client.get_permissions(chat_id, sender), 10)
        except Exception:
            return 'UNKNOWN'
        is_admin = getattr(rights, 'is_admin', None)
        is_owner = getattr(rights, 'is_creator', None)
        if is_owner is True:
            return 'OWNER'
        if is_admin is True:
            moderates = getattr(rights, 'delete_messages', False) or getattr(rights, 'ban_users', False)
            manages = getattr(rights, 'add_admins', False) or getattr(rights, 'change_info', False)
            return 'MODERATOR' if moderates and not manages else 'ADMIN'
        return 'MEMBER' if is_admin is False and is_owner is False else 'UNKNOWN'

    @staticmethod
    async def training_admin_can_moderate(client, chat_id, user_id):
        rights = await asyncio.wait_for(client.get_permissions(chat_id, user_id), 10)
        return bool(getattr(rights, 'is_creator', False) or (
            getattr(rights, 'is_admin', False) and getattr(rights, 'delete_messages', False)
            and getattr(rights, 'ban_users', False)))

    async def handle_message(self, account_id, client, event, *, collect=False):
        if (self.manager.clients.get(account_id) is not client or getattr(event, 'is_private', False)
                or not getattr(event, 'chat_id', None)):
            return False
        with self.manager.app.app_context():
            agent = AIAgent.query.filter_by(account_id=account_id, chat_id=str(event.chat_id)).first()
            if not agent or agent.mode == 'OFF' or not agent.consent:
                return False
            if getattr(event.message, 'out', False):
                return True
            owned_ids = {getattr(value, '_self_id', None) for value in self.manager.clients.values()}
            if getattr(event, 'sender_id', None) in owned_ids - {None}:
                return True
            if is_official_channel_post(agent, event.message, getattr(event, 'sender_id', None)):
                return True
            agent_id = agent.id
            created_at = agent.created_at
            message = event.message
            text = getattr(message, 'raw_text', None) or getattr(message, 'text', '') or ''
            slash = is_slash_command(message)
            command = (SPAM_COMMAND.fullmatch(text.strip())
                       if getattr(message, 'reply_to_msg_id', None) and not getattr(message, 'edit_date', None) else None)
            if command is not None:
                owner = training_admin_owner(agent)
                if not owner or not owner.training_admin_username:
                    command = None
            if command is None:
                decision = self._queue_message(agent, event, collect=collect and not slash)
                if not decision:
                    return True
                decision_id = decision.id
                if decision.next_analysis_at > datetime.utcnow():
                    return True
        if command is None and self.locks[agent_id].locked():
            return True
        async with self.locks[agent_id]:
            with self.manager.app.app_context():
                agent = db.session.get(AIAgent, agent_id)
                if not agent or agent.created_at != created_at or not self.account_ready(agent) or agent.account_id != account_id or agent.chat_id != str(event.chat_id):
                    return True
                if command is not None:
                    handled = await self._moderate_spam_reply(agent, client, event, command.group(1))
                    decision = self._queue_message(agent, event) if slash and not handled else None
                else:
                    decision = db.session.get(AIDecision, decision_id)
                if decision:
                    await self._process_analysis(agent, client, decision, event)
        return True

    async def _moderate_spam_reply(self, agent, client, event, explanation):
        command = event.message
        author = event.sender_id
        target_id = command.reply_to_msg_id
        chat_id = int(agent.chat_id)
        owner = training_admin_owner(agent)
        if owner is None:
            return
        username, revision = owner.training_admin_username, agent.revision
        training_config = dict(id=owner.id, created_at=owner.created_at, revision=owner.revision,
                               training_admin_username=username)
        if (not username or agent.mode not in ('AUTO', 'ASSIST') or not (agent.allow_delete and agent.allow_ban)
                or not agent.chat_id.startswith('-100') or type(author) is not int or author <= 0
                or getattr(command, 'sender_id', None) != author or owner.training_admin_id not in (None, author)
                or type(target_id) is not int or target_id <= 0):
            return
        if AIDecision.query.filter_by(agent_id=agent.id, moderation_command_id=command.id).first():
            return True
        reply_peer = getattr(getattr(command, 'reply_to', None), 'reply_to_peer_id', None)
        if reply_peer is not None and get_peer_id(reply_peer) != chat_id:
            return
        try:
            admin = await asyncio.wait_for(client.get_entity('@' + username), 10)
            if getattr(admin, 'id', None) != author or not await self.training_admin_can_moderate(client, chat_id, author):
                return
            target = await asyncio.wait_for(client.get_messages(chat_id, ids=target_id), 10)
        except (ValueError, OSError, TimeoutError, errors.RPCError):
            return
        if not target or target.id != target_id or getattr(target, 'out', False):
            return
        sender = getattr(target, 'sender_id', None)
        if type(sender) is not int or sender <= 0 or sender == author or any(
                sender == getattr(account, '_self_id', None) for account in self.manager.clients.values()):
            return
        db.session.expire_all()
        if agent.revision != revision or not self.account_ready(agent) or self.manager.clients.get(agent.account_id) is not client:
            return
        decision = AIDecision.query.filter_by(agent_id=agent.id, message_id=target_id, fingerprint=fingerprint(target)).first()
        if decision is None:
            decision = self._queue_message(agent, SimpleNamespace(message=target, sender_id=sender))
        if not decision or decision.moderation_command_id is not None or decision.state in (FINAL_STATES - {'SENT'}) | {'ERROR'}:
            return
        sample = spam_learning_sample(target, explanation)
        bound = AIAgent.query.filter_by(**training_config).filter(
            db.or_(AIAgent.training_admin_id.is_(None), AIAgent.training_admin_id == author)
        ).update({'training_admin_id': author}, synchronize_session='fetch')
        if not bound:
            db.session.rollback()
            return
        decision.moderation_command_id = command.id
        decision.user_id, decision.agent_revision = str(sender), revision
        decision.created_at, decision.next_analysis_at = datetime.utcnow(), None
        decision.intent, decision.classification = 'COMMUNITY_RULE_VIOLATION', 'RULE_VIOLATION'
        decision.action, decision.state = 'DELETE_BAN', 'READY'
        decision.model, decision.reason = 'Команда из Telegram', f'Спам по команде @{username}'
        decision.confidence, decision.completed_at = 1.0, None
        decision.reply, decision.fact_ids, decision.rule_ids = '', [], []
        decision.blocked_link = decision.training_needed = decision.payment_record = False
        decision.result = 'Проверяются права и актуальность сообщения'
        decision_id = decision.id
        db.session.commit()
        try:
            await self._execute(decision_id, training_command=(author, sample, training_config))
        except Exception as exc:
            db.session.rollback()
            decision = db.session.get(AIDecision, decision_id)
            if decision and decision.state == 'READY':
                decision.state, decision.result = 'REVIEW', failure_message(exc, 'Команда «спам»')
                db.session.commit()
        return True

    def _queue_message(self, agent, event, *, collect=False):
        message = event.message
        digest = fingerprint(message)
        previous = AIDecision.query.filter_by(agent_id=agent.id, message_id=message.id)
        if previous.filter_by(fingerprint=digest).first():
            return
        edited_at = getattr(message, 'edit_date', None)
        if edited_at is not None:
            edited_at = edited_at.replace(tzinfo=None)
        last_edit = previous.with_entities(db.func.max(AIDecision.telegram_edit_at)).scalar()
        if last_edit is not None and (edited_at is None or edited_at < last_edit):
            return
        text = '[PRIVATE MESSAGE]' if has_payment_receipt_link(message) else redact_message_text(message)
        has_image = bool(getattr(message, 'photo', None) or (
            getattr(message, 'document', None) and (message.document.mime_type or '').startswith('image/')))
        user_id = str(getattr(event, 'sender_id', '') or '')
        now = datetime.utcnow()
        prior = (previous.filter_by(user_id=user_id).filter(AIDecision.created_at >= now - MAX_AGE)
                 .order_by(AIDecision.id.desc()).first() if edited_at is not None else None)
        record = AIMessage.query.filter_by(agent_id=agent.id, message_id=message.id).first()
        if not record:
            record = AIMessage(agent_id=agent.id, message_id=message.id)
            db.session.add(record)
        record.text, record.fingerprint, record.user_id = text, digest, user_id
        decision = AIDecision(agent_id=agent.id, message_id=message.id, user_id=user_id, fingerprint=digest,
                              agent_revision=agent.revision, knowledge_revision=project_settings_owner(agent).knowledge_revision,
                              has_image=has_image, has_reply=bool(getattr(message, 'reply_to_msg_id', None)),
                              telegram_edit_at=edited_at, intake_id=prior.intake_id if prior else None,
                              model=self.manager.app.config.get('OPENAI_MODEL', ''),
                              state='QUEUED', created_at=now, next_analysis_at=now, result='Ожидает анализа')
        db.session.add(decision)
        db.session.flush()
        if collect and edited_at is None and user_id.isdecimal() and int(user_id) > 0:
            collect_message(decision, message)
        AIDecision.query.filter_by(agent_id=agent.id, message_id=message.id).filter(
            AIDecision.id != decision.id,
            AIDecision.state.in_(('READY', 'REVIEW', 'OBSERVED', 'QUEUED', 'ANALYZING'))).update({'state': 'STALE', 'training_status': 'SUPERSEDED'}, synchronize_session='fetch')
        AIMessage.query.filter_by(agent_id=agent.id).filter(AIMessage.created_at < datetime.utcnow() - timedelta(days=7)).delete(synchronize_session='fetch')
        AIDecision.query.filter_by(agent_id=agent.id).filter(AIDecision.created_at < datetime.utcnow() - timedelta(days=30),
            AIDecision.state != 'RUNNING').delete(synchronize_session='fetch')
        db.session.commit()
        return decision

    async def process_queue(self, *, wait=True):
        self.queue_tasks = {agent_id: task for agent_id, task in self.queue_tasks.items() if not task.done()}
        active_chats = set(self.queue_tasks)
        locked_chats = {agent_id for agent_id, lock in self.locks.items() if lock.locked()}
        busy_chats = active_chats | locked_chats
        with self.manager.app.app_context():
            now = datetime.utcnow()
            expired = AIDecision.query.filter_by(state='QUEUED').filter(AIDecision.created_at < now - MAX_AGE)
            if expired.first():
                expired.update({'state': 'STALE', 'result': 'Ожидание превысило 10 минут; старое сообщение не обрабатывается автоматически'},
                               synchronize_session=False)
            stalled = AIDecision.query.filter_by(state='ANALYZING').filter(
                AIDecision.analysis_started_at < now - timedelta(minutes=3), AIDecision.agent_id.not_in(busy_chats))
            if stalled.first():
                stalled.update({'state': 'QUEUED', 'next_analysis_at': now,
                                'result': 'Анализ не завершился вовремя; ожидает повторной проверки сообщения'}, synchronize_session=False)
            db.session.commit()
            free_slots = MAX_ACTIVE_CHATS - len(active_chats)
            if free_slots <= 0:
                return
            # One turn per ready chat, then wrap around. Old backlog in one chat
            # cannot take the turn of another chat with ready work.
            candidates = db.session.query(AIDecision.agent_id).filter(
                AIDecision.state == 'QUEUED', AIDecision.next_analysis_at <= now,
                AIDecision.agent_id.not_in(busy_chats)).group_by(AIDecision.agent_id).order_by(
                    (AIDecision.agent_id > self.last_queued_chat).desc(), AIDecision.agent_id).limit(free_slots).all()
        started = []
        for (agent_id,) in candidates:
            task = asyncio.create_task(self._run_queue_task(agent_id))
            self.queue_tasks[agent_id] = task
            self.last_queued_chat = agent_id
            started.append(task)
        if wait:
            await asyncio.gather(*started, return_exceptions=True)

    async def _run_queue_task(self, agent_id):
        try:
            await self._drain_agent(agent_id)
        except Exception as exc:
            logger.warning('AI queue failure: error_type=%s', type(exc).__name__)
        finally:
            self.queue_tasks.pop(agent_id, None)

    async def _drain_agent(self, agent_id):
        async with self.locks[agent_id]:
            with self.manager.app.app_context():
                agent = db.session.get(AIAgent, agent_id)
                decision = AIDecision.query.filter_by(agent_id=agent_id, state='QUEUED').filter(
                    AIDecision.next_analysis_at <= datetime.utcnow()).order_by(
                        AIDecision.telegram_edit_at.is_not(None).desc(), AIDecision.id).first()
                if agent and decision:
                    await self._process_analysis(agent, self.manager.clients.get(agent.account_id), decision)

    async def _process_analysis(self, agent, client, decision, event=None):
        now = datetime.utcnow()
        if decision.state != 'QUEUED' or (decision.next_analysis_at and decision.next_analysis_at > now):
            return
        if agent.revision != decision.agent_revision or agent.mode == 'OFF' or not agent.consent or now - decision.created_at > MAX_AGE:
            decision.state, decision.result = 'STALE', 'Настройки изменились или сообщение устарело; анализ отменён'
            db.session.commit()
            return
        if decision.analysis_attempts >= MAX_ATTEMPTS:
            decision.state, decision.result = 'REVIEW', 'Попытки анализа исчерпаны. Требуется проверка администратора'
            db.session.commit()
            return
        if not self.account_ready(agent):
            decision.next_analysis_at = now + timedelta(seconds=10)
            decision.result = 'Ожидает подключения активного авторизованного аккаунта'
            db.session.commit()
            return
        clock = time.monotonic()
        rules = moderation_rules(agent.id)
        check_combined_rule = (agent.allow_delete and agent.allow_ban and (agent.vision or not decision.has_image)
                               and any(rule['action'] == 'DELETE_BAN' for rule in rules))
        if agent.id not in self.analysis_times:
            recent = AIDecision.query.filter_by(agent_id=agent.id).filter(
                AIDecision.analysis_started_at >= now - timedelta(seconds=60)).order_by(AIDecision.analysis_started_at).all()
            for row in recent:
                self.analysis_times[agent.id].extend([clock - max(0, (now - row.analysis_started_at).total_seconds())] * min(3, row.analysis_attempts))
        window = self.analysis_times[agent.id]
        while window and window[0] <= clock - 60:
            window.popleft()
        if len(window) >= 12:
            local_check = False
            if event is not None:
                message = event.message
                text = getattr(message, 'raw_text', None) or getattr(message, 'text', '') or ''
                local_check = (is_slash_command(message) or (not check_combined_rule and has_blocked_link(agent, message)) or
                               (agent.dialogue_enabled and not decision.has_image
                                and not decision.has_reply and is_address_ping(agent, text)))
            if not local_check:
                decision.next_analysis_at = now + timedelta(seconds=max(1, 60 - (clock - window[0])))
                decision.result = 'Лимит 12 анализов в минуту; сообщение остаётся в очереди'
                db.session.commit()
                return
        started = now
        claimed = AIDecision.query.filter_by(id=decision.id, state='QUEUED', agent_revision=agent.revision).filter(
            AIDecision.agent.has(db.and_(AIAgent.revision == decision.agent_revision, AIAgent.consent == True, AIAgent.mode != 'OFF'))).update(
                {'state': 'ANALYZING', 'analysis_attempts': AIDecision.analysis_attempts + 1,
                 'knowledge_revision': project_settings_owner(agent).knowledge_revision,
                 'analysis_started_at': started, 'next_analysis_at': None, 'result': 'Анализируется'}, synchronize_session='fetch')
        if not claimed:
            db.session.rollback()
            return
        window.append(clock)
        decision.model = self.manager.app.config.get('OPENAI_MODEL', '')
        db.session.commit()
        stage = 'Подготовка анализа'
        blocked_link = False
        sender_role = ''
        members = []
        try:
            if event is None:
                stage = 'Повторное чтение сообщения из Telegram'
                message = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
                owned_ids = {getattr(value, '_self_id', None) for value in self.manager.clients.values()}
                if not message or fingerprint(message) != decision.fingerprint or getattr(message, 'out', False) or str(getattr(message, 'sender_id', '') or '') != decision.user_id or getattr(message, 'sender_id', None) in owned_ids - {None}:
                    decision.state, decision.result = 'STALE', 'Сообщение изменено, удалено или автор не подтверждён'
                    db.session.commit()
                    return
                async def get_reply():
                    return await client.get_messages(int(agent.chat_id), ids=message.reply_to_msg_id)
                event = SimpleNamespace(message=message, get_reply_message=get_reply)
            message = event.message
            text = redact_message_text(message)
            has_image, user_id = decision.has_image, decision.user_id
            record = AIMessage.query.filter_by(agent_id=agent.id, message_id=message.id).first()
            if not record or record.fingerprint != decision.fingerprint:
                decision.state, decision.result = 'STALE', 'Исходное сообщение заменено или удалено'
                db.session.commit()
                return
            members = intake_members(decision, 'QUEUED')
            parts = [message]
            if members:
                stage = 'Чтение частей обращения из Telegram'
                extra = await read_intake_members(client, int(agent.chat_id), members)
                db.session.expire_all()
                if decision.state != 'ANALYZING' or decision.analysis_started_at != started:
                    return
                image_count = int(has_image) + sum(row.has_image for row in members)
                if (extra is None or any(row.state != 'QUEUED' for row in members)
                        or (image_count and not agent.vision) or image_count > MAX_IMAGES
                        or any(is_slash_command(part) or has_blocked_link(agent, part) or is_official_channel_post(agent, part)
                               for part in (message, *extra))):
                    split_intake(decision, members)
                    return
                parts = sorted([message, *extra], key=lambda part: part.id)
                text = '\n'.join(redact_message_text(part) for part in parts).strip()
                if len(text) > 4000:
                    split_intake(decision, members)
                    return
                has_image = bool(image_count)
            if is_official_channel_post(agent, message):
                window.pop()
                decision.action, decision.state, decision.result = 'IGNORE', 'IGNORED', OFFICIAL_POST_RESULT
                db.session.commit()
                return
            blocked_link = has_blocked_link(agent, message)
            receipt_link = any(has_payment_receipt_link(part) for part in parts) and not blocked_link
            sender_role = await self.sender_role(client, int(agent.chat_id), message, user_id, agent.allowed_sender_usernames)
            db.session.expire_all()
            if decision.state != 'ANALYZING' or decision.analysis_started_at != started:
                return
            if agent.revision != decision.agent_revision:
                decision.state, decision.result = 'STALE', 'Настройки изменились. Анализ отменён'
                db.session.commit()
                return
            if sender_role == 'ALLOWLISTED':
                window.pop()
                decision.sender_role, decision.action = sender_role, 'IGNORE'
                decision.model, decision.state, decision.result = 'Белый список авторов', 'IGNORED', ALLOWLISTED_RESULT
                for row in members:
                    if row.state == 'QUEUED':
                        row.sender_role, row.action = sender_role, 'IGNORE'
                        row.model, row.state, row.result = decision.model, decision.state, decision.result
                db.session.commit()
                return
            if is_slash_command(message):
                window.pop()
                decision.sender_role = sender_role
                decision.intent, decision.classification = SLASH_COMMAND_INTENT, 'RULE_VIOLATION'
                decision.action, decision.confidence, decision.model = 'DELETE', 1.0, 'Фильтр команд'
                decision.reason = decision.result = 'Слэш-команда в сообщении'
                decision.state = 'OBSERVED' if agent.mode == 'OBSERVE' else 'REVIEW'
                if agent.mode == 'AUTO' and agent.allow_delete and sender_role == 'MEMBER':
                    decision.state = 'READY'
                db.session.commit()
                if decision.state == 'READY':
                    stage = 'Проверка перед действием в Telegram'
                    await self._execute(decision.id)
                return
            if blocked_link and not check_combined_rule:
                window.pop()
                decision.sender_role = sender_role
                self._record_blocked_link(agent, decision, record, 'Проверено локально, без OpenAI')
                db.session.commit()
                if decision.state == 'READY':
                    stage = 'Проверка перед действием в Telegram'
                    await self._execute(decision.id)
                return
            image = None
            if has_image:
                stage = 'Получение изображения из Telegram'
                if not agent.vision:
                    raise AnalysisError('Изображения не анализируются: включите Vision или проверьте вручную')
                if members:
                    image = await asyncio.wait_for(intake_images(client, parts), 35)
                else:
                    image = await asyncio.wait_for(image_content(client, message), 20)
            reply = None
            if getattr(message, 'reply_to_msg_id', None):
                stage = 'Чтение сообщения, на которое ответили'
                replied = await asyncio.wait_for(event.get_reply_message(), 10)
                if replied:
                    reply_chat_id = getattr(replied, 'chat_id', None)
                    ai_reply = bool(getattr(replied, 'out', False) and (reply_chat_id is None or str(reply_chat_id) == agent.chat_id)
                                    and AIMessage.query.filter_by(
                        agent_id=agent.id, message_id=replied.id, is_ai=True).first())
                    reply = dict(text=redact_message_text(replied, 3000),
                                 message_id=replied.id, is_ai=ai_reply,
                                 same_author=str(getattr(replied, 'sender_id', None)) == user_id)
            db.session.expire_all()
            if decision.state != 'ANALYZING' or decision.analysis_started_at != started:
                return
            if not self.account_ready(agent) or agent.revision != decision.agent_revision:
                decision.state, decision.result = 'STALE', 'Настройки изменились. Анализ отменён'
                db.session.commit()
                return
            username = await current_username(client, text) if agent.dialogue_enabled else ''
            addressed = any(is_addressed(agent, part, getattr(part, 'raw_text', None) or getattr(part, 'text', '') or '',
                                         reply, username, getattr(client, '_self_id', None)) for part in parts)
            image_requested = bool(addressed and agent.mode == 'AUTO' and agent.image_generation_enabled and not has_image and
                                   image_prompt(getattr(message, 'raw_text', None) or text, agent.dialogue_alias, username))
            dialogue = dialogue_payload(agent, addressed,
                                        dialogue_history(agent.id, user_id, message.id) if addressed else ())
            facts = verified_facts(agent)
            memory = AIUserContext.query.filter_by(agent_id=agent.id, user_id=user_id).first()
            known_languages = set(LANGUAGE_LABELS)
            preferred_language = memory.language if memory and memory.language in known_languages else agent.fallback_language
            language_hint = has_language_hint(text)
            fixed_question = None
            if not has_image:
                fixed_question = short_template_result(
                    text, preferred_language, has_reply=any(getattr(part, 'reply_to_msg_id', None) for part in parts))
                if fixed_question and any(getattr(part, 'fwd_from', None) or message_links(part) for part in parts):
                    fixed_question = None
            ping = (not members and addressed and not has_image and not getattr(message, 'reply_to_msg_id', None)
                    and is_address_ping(agent, text, username))
            handled_locally = fixed_question is not None or ping
            part_ids = [part.id for part in parts]
            selected = None
            if handled_locally:
                window.pop()
                result = fixed_question or ping_result(preferred_language)
            else:
                stage = 'Поиск пояснений'
                from ai_memory import select_memory
                selected = await select_memory(self.manager.app, agent, text, decision=decision)
                db.session.expire_all()
                if decision.state != 'ANALYZING' or decision.analysis_started_at != started:
                    return
                if agent.revision != decision.agent_revision or agent.mode == 'OFF' or not agent.consent:
                    decision.state, decision.result = 'STALE', 'Настройки изменились. Анализ отменён'
                    db.session.commit()
                    return
                stage = 'Анализ OpenAI'
                rules = moderation_rules(agent.id, text)
                result = await asyncio.wait_for(analyze(self.manager.app, dict(message=text, reply_to=reply, has_reply=decision.has_reply,
                    **({'message_part_count': len(parts)} if members else {}),
                    **({'has_payment_receipt_link': True} if receipt_link else {}),
                    message_edited=decision.telegram_edit_at is not None,
                    sender_role=sender_role,
                    **project_payload(agent, message),
                    preferred_language='UNKNOWN' if language_hint else preferred_language, has_user_language_hint=language_hint,
                    **locale_payload(agent), **dialogue, image_requested=image_requested,
                    approved_examples=selected['examples'],
                    moderation_rules=rules,
                    permissions=dict(allow_delete=agent.allow_delete, allow_ban=agent.allow_ban, support_router=agent.support_router),
                    verified_facts=facts,
                    now=datetime.utcnow().isoformat()), image), 120)
            db.session.expire_all()
            if decision.state != 'ANALYZING' or decision.analysis_started_at != started:
                return
            if members and (any(row.state != 'QUEUED' for row in members) or result['action'] in MODERATION_ACTIONS):
                split_intake(decision, members)
                return
            decision.addressed_to_agent = addressed
            decision.has_image = has_image
            decision.sender_role = sender_role
            if selected is not None:
                decision.memory_method, decision.memory_example_ids = selected['method'], selected['ids']
            else:
                decision.model = 'Прямое обращение'
                if fixed_question:
                    decision.model = 'Запрос промокода' if fixed_question['intent'] == 'SUBSCRIPTION_PROMO_CODE' else fixed_question['reason']
            for key, value in result.items():
                setattr(decision, key, value)
            if not handled_locally:
                decision.language = resolve_message_language(text, decision.language, preferred_language, has_image=has_image)
            stage = 'Проверка результата анализа'
            decision.reason = redact(decision.reason, 500)
            decision.state, decision.result = policy(agent, decision, verified_facts(agent), rules)
            if blocked_link and (decision.state != 'READY' or decision.action not in ('DELETE', 'DELETE_BAN')):
                self._record_blocked_link(agent, decision, record, 'Отдельное нарушение для удаления или бана не подтверждено')
            elif decision.rule_ids and decision.action in ('DELETE', 'BAN', 'DELETE_BAN'):
                names = [rule['title'] for rule in rules if rule['id'] in decision.rule_ids]
                if names:
                    decision.reason = redact('Правило: ' + ', '.join(names) + '. ' + decision.reason, 500)
            if decision.sender_role in PROTECTED_SENDER_ROLES and decision.action in MODERATION_ACTIONS:
                decision.state, decision.result = 'REVIEW', STAFF_REVIEW
            decision.training_needed = decision.state == 'REVIEW' and decision.result != STAFF_REVIEW
            if decision.intent not in SUPPORT_INTENTS and decision.intent not in SENSITIVE and decision.intent not in SUPPORT_TEMPLATES:
                decision.reply = redact(decision.reply, 1000)
            if decision.intent in SENSITIVE or decision.classification in SENSITIVE:
                record.text = '[PRIVATE MESSAGE]'
                decision.embedding, decision.embedding_hash = None, ''
            if datetime.utcnow() - decision.created_at > MAX_AGE:
                decision.state, decision.result = 'STALE', 'Сообщение устарело во время анализа; автоматическое действие отменено'
            elif agent.revision != decision.agent_revision or agent.mode == 'OFF' or not agent.consent:
                decision.state, decision.result = 'STALE', 'Настройки изменились во время анализа'
            elif agent.mode == 'OBSERVE':
                decision.state = 'OBSERVED'
            elif agent.mode == 'ASSIST' and decision.state == 'READY':
                decision.state = 'REVIEW'
            if members and decision.state != 'STALE':
                for row in members:
                    row.state, row.action = 'IGNORED', 'IGNORE'
                    row.result = f'Учтено в обращении к сообщению #{message.id}'
                    row.completed_at = datetime.utcnow()
                if decision.classification in SENSITIVE:
                    AIMessage.query.filter_by(agent_id=agent.id).filter(AIMessage.message_id.in_(part_ids)).update(
                        {'text': '[PRIVATE MESSAGE]'}, synchronize_session='fetch')
            if not handled_locally:
                agent.last_analysis_at, agent.last_error = datetime.utcnow(), ''
                if decision.state != 'STALE' and language_hint and decision.language in known_languages:
                    if memory is None:
                        db.session.add(AIUserContext(agent_id=agent.id, user_id=user_id, language=decision.language))
                    else:
                        memory.language = decision.language
            db.session.commit()
            if decision.state == 'READY' and agent.mode == 'AUTO':
                stage = 'Проверка перед действием в Telegram'
                await self._execute(decision.id)
        except asyncio.CancelledError:
            db.session.rollback()
            current = db.session.get(AIDecision, decision.id)
            if current and current.state == 'ANALYZING' and current.analysis_started_at == started:
                current.state, current.next_analysis_at = 'QUEUED', datetime.utcnow() + timedelta(seconds=10)
                current.result = 'Анализ отменён; ожидает повторной проверки сообщения'
                for row in intake_members(current, 'QUEUED'):
                    row.next_analysis_at = current.next_analysis_at
                db.session.commit()
            raise
        except Exception as exc:
            db.session.rollback()
            decision = db.session.get(AIDecision, decision.id)
            error = failure_message(exc, stage)
            logger.warning('AI failure: stage=%s error_type=%s', stage, type(exc).__name__)
            if not decision or (stage != 'Проверка перед действием в Telegram' and (
                    decision.state != 'ANALYZING' or decision.analysis_started_at != started)):
                return
            if agent.revision != decision.agent_revision or agent.mode == 'OFF' or not agent.consent:
                if decision.state not in FINAL_STATES:
                    decision.state, decision.result = 'STALE', 'Настройки изменились; повтор анализа отменён'
                    db.session.commit()
                return
            if decision.state == 'ANALYZING':
                delay = retry_delay(exc, decision.analysis_attempts)
                if delay is not None and decision.analysis_attempts < MAX_ATTEMPTS and datetime.utcnow() + timedelta(seconds=delay) - decision.created_at < MAX_AGE:
                    decision.state, decision.next_analysis_at = 'QUEUED', datetime.utcnow() + timedelta(seconds=delay)
                    decision.result = error + f' Повтор анализа через {delay} с (попытка {decision.analysis_attempts}/{MAX_ATTEMPTS})'
                    for row in intake_members(decision, 'QUEUED'):
                        row.next_analysis_at = decision.next_analysis_at
                    agent.last_error = error
                    db.session.commit()
                    return
                if members:
                    split_intake(decision, members)
                    return
            if decision.state not in FINAL_STATES:
                decision.state, decision.result = 'REVIEW', error
                if sender_role:
                    decision.sender_role = sender_role
                if blocked_link and stage != 'Проверка перед действием в Telegram':
                    record = AIMessage.query.filter_by(agent_id=agent.id, message_id=decision.message_id,
                                                       fingerprint=decision.fingerprint).first()
                    if record:
                        self._record_blocked_link(agent, decision, record, error)
                        if decision.state == 'READY':
                            decision.state = 'REVIEW'
            agent.last_error = error
            db.session.commit()

    @staticmethod
    def _record_blocked_link(agent, decision, record, result):
        decision.blocked_link = True
        decision.payment_record = False
        decision.intent, decision.classification = 'COMMUNITY_RULE_VIOLATION', 'RULE_VIOLATION'
        decision.action, decision.confidence = 'DELETE', 1.0
        decision.model, decision.reason = 'Фильтр ссылок', 'Адрес вне белого списка'
        decision.reply, decision.fact_ids, decision.rule_ids = '', [], []
        decision.state = 'OBSERVED' if agent.mode == 'OBSERVE' else (
            'READY' if agent.mode == 'AUTO' and agent.allow_delete else 'REVIEW')
        decision.result = result
        if decision.sender_role in PROTECTED_SENDER_ROLES:
            decision.state = 'OBSERVED' if agent.mode == 'OBSERVE' else 'REVIEW'
            decision.result = STAFF_REVIEW
        record.text = '[Сообщение со сторонней ссылкой]'

    def cooldown(self, agent, decision, memory):
        if decision.payment_record:
            return None
        now = datetime.utcnow()
        if decision.intent == 'SUBSCRIPTION_PROMO_CODE':
            recent_promo = AIDecision.query.filter_by(agent_id=agent.id, user_id=decision.user_id,
                intent=decision.intent, agent_revision=decision.agent_revision, state='SENT').filter(
                AIDecision.completed_at >= now - timedelta(seconds=agent.user_cooldown)).first()
            return 'Промокод уже отправлен этому участнику' if recent_promo else None
        if decision.intent in SUPPORT_INTENTS:
            recent_support = AIDecision.query.filter_by(agent_id=agent.id, user_id=decision.user_id,
                agent_revision=decision.agent_revision, state='SENT').filter(
                AIDecision.intent.in_(SUPPORT_INTENTS),
                AIDecision.completed_at >= now - timedelta(seconds=agent.user_cooldown)).first()
            return 'Контакты поддержки уже отправлены этому участнику' if recent_support else None
        if decision.intent == 'GREETING' and memory.greeted:
            return 'Приветствие уже отправлено'
        direct = is_social_dialogue(agent, decision)
        chat_pause = DIALOGUE_PAUSE_SECONDS if direct else agent.chat_cooldown
        if agent.last_reply_at and (now - agent.last_reply_at).total_seconds() < chat_pause:
            return 'Пауза между ответами в чате'
        if direct:
            return None
        if memory.last_reply_at and (now - memory.last_reply_at).total_seconds() < agent.user_cooldown:
            return 'Пауза между ответами пользователю'
        last = AIDecision.query.filter_by(agent_id=agent.id, intent=decision.intent).filter(
            AIDecision.state.in_(('SENT', 'DELETED', 'BANNED', 'DELETED_BANNED', 'PARTIAL')), AIDecision.completed_at >= now - timedelta(seconds=agent.intent_cooldown),
            AIDecision.id != decision.id
        ).first()
        return 'Пауза между одинаковыми темами' if last else None

    async def execute(self, decision_id, action=None, created_at=None):
        with self.manager.app.app_context():
            decision = db.session.get(AIDecision, decision_id)
            if not decision:
                raise AnalysisError('Решение не найдено')
            agent_id = decision.agent_id
        async with self.locks[agent_id]:
            with self.manager.app.app_context():
                decision = db.session.get(AIDecision, decision_id)
                if not decision or (created_at is not None and decision.created_at.isoformat() != created_at):
                    raise AnalysisError('Решение изменилось. Обновите страницу')
                return await self._execute(decision_id, manual=True, action=action)

    async def _execute(self, decision_id, manual=False, action=None, training_command=None):
        decision = db.session.get(AIDecision, decision_id)
        agent = db.session.get(AIAgent, decision.agent_id)
        if decision.state not in ('READY', 'REVIEW'):
            return decision.state
        if not agent or not self.account_ready(agent) or agent.mode not in ('ASSIST', 'AUTO'):
            raise AnalysisError('Аккаунт не подключён или режим не разрешает действия')
        max_age = timedelta(minutes=15) if manual else MAX_AGE
        if agent.revision != decision.agent_revision or datetime.utcnow() - decision.created_at > max_age:
            decision.state, decision.result = 'STALE', 'Решение устарело'
            db.session.commit()
            return decision.state
        candidate = action if manual else decision.action
        if candidate not in ('REPLY', 'DELETE', 'BAN', 'DELETE_BAN', 'WARN'):
            raise AnalysisError('Выберите ответ, удаление или бан')
        slash_cleanup = decision.intent == SLASH_COMMAND_INTENT
        if slash_cleanup and candidate != 'DELETE':
            raise AnalysisError('Для слэш-команды доступно только удаление сообщения')
        client = self.manager.clients[agent.account_id]
        delete_rights = None
        if candidate == 'DELETE' and decision.payment_record and not manual:
            delete_rights = await asyncio.wait_for(client.get_permissions(int(agent.chat_id), 'me'), 10)
            if not getattr(delete_rights, 'delete_messages', False):
                candidate = decision.action = 'WARN'
        if candidate in ('REPLY', 'WARN') and intake_reply_claimed(decision):
            decision.state, decision.result = 'IGNORED', 'Ответ на это обращение уже обработан'
            db.session.commit()
            return decision.state
        facts = verified_facts(agent)
        training_owner = None
        training_sample = None
        if training_command is not None:
            training_author, training_sample, training_config = training_command
            training_owner = db.session.query(AIAgent.id).filter_by(**training_config, training_admin_id=training_author)
            if (candidate != 'DELETE_BAN' or decision.moderation_command_id is None
                    or not (agent.allow_delete and agent.allow_ban) or training_config['id'] != (agent.shared_agent_id or agent.id)
                    or training_owner.first() is None):
                raise AnalysisError('Команда «спам» больше не разрешена')
        if candidate in ('REPLY', 'WARN'):
            if decision.action not in ('REPLY', 'WARN'):
                raise AnalysisError('Нет подготовленного безопасного ответа')
            if decision.intent in INFO_INTENTS and decision.knowledge_revision != project_settings_owner(agent).knowledge_revision:
                raise AnalysisError('Официальные источники изменились. Нужен новый анализ')
            state, reason = policy(agent, decision, facts)
            if state != 'READY':
                raise AnalysisError(reason)
        elif candidate in ('BAN', 'DELETE_BAN'):
            if decision.action != candidate:
                raise AnalysisError('Нет подготовленного решения о бане')
            if training_command is None:
                state, reason = policy(agent, decision, facts)
                if state != 'READY':
                    raise AnalysisError(reason)
        elif not agent.allow_delete:
            raise AnalysisError('Удаление сообщений не разрешено в настройках')
        memory = AIUserContext.query.filter_by(agent_id=agent.id, user_id=decision.user_id).first()
        if not memory:
            memory = AIUserContext(agent_id=agent.id, user_id=decision.user_id)
            db.session.add(memory)
        if candidate not in ('DELETE', 'BAN', 'DELETE_BAN'):
            pause = self.cooldown(agent, decision, memory)
            if pause:
                decision.state, decision.result = 'IGNORED', pause
                db.session.commit()
                return decision.state
            source_language = reply_source_language(agent, decision)
            if source_language not in SUPPORT_CHANNELS and (
                    decision.intent in SUPPORT_INTENTS or (decision.classification == 'PAYMENT_DATA' and agent.support_router)):
                source_language = 'MIXED'
            source = decision.reply
            if decision.intent == 'SUBSCRIPTION_PROMO_CODE':
                source = subscription_promo_reply('{PROMO_CODE}', source_language)
            shared_template = (decision.intent in SUPPORT_TEMPLATES or decision.intent in SUPPORT_INTENTS
                               or decision.intent in FIXED_INFO_REPLIES
                               or decision.classification in SENSITIVE)
            configured_scenario = (decision.intent in DEFAULT_SUPPORT_SCENARIOS
                                   and bool(getattr(agent, SUPPORT_TEMPLATES[decision.intent])))
            localized_reply = await self.localize_reply(agent, source, source_language, decision.language,
                                                        shared_template=shared_template, configured_scenario=configured_scenario)
        current = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
        if not current or fingerprint(current) != decision.fingerprint or getattr(current, 'out', False):
            decision.state, decision.result = 'STALE', 'Сообщение изменено или удалено'
            db.session.commit()
            return decision.state
        if is_official_channel_post(agent, current):
            decision.action, decision.state, decision.result = 'IGNORE', 'IGNORED', OFFICIAL_POST_RESULT
            db.session.commit()
            return decision.state
        if decision.blocked_link and (candidate != 'DELETE' or not has_blocked_link(agent, current)):
            decision.state, decision.result = 'STALE', 'Ссылка больше не нарушает белый список'
            db.session.commit()
            return decision.state
        prompt = None
        if (not manual and agent.image_generation_enabled and not decision.has_image
                and is_social_dialogue(agent, decision) and decision.intent == 'CASUAL_CHAT'
                and str(getattr(current, 'sender_id', '') or '') == decision.user_id
                and decision.user_id.isascii() and decision.user_id.isdecimal() and int(decision.user_id) > 0):
            text = getattr(current, 'raw_text', None) or getattr(current, 'text', '')
            prompt = image_prompt(text, agent.dialogue_alias, await current_username(client, text))
        if candidate in ('DELETE', 'DELETE_BAN'):
            permissions = delete_rights or await asyncio.wait_for(client.get_permissions(int(agent.chat_id), 'me'), 10)
            if not permissions or not permissions.delete_messages:
                raise AnalysisError('У аккаунта нет права удалять сообщения в этом чате')
        if decision.blocked_link or slash_cleanup:
            current = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
            if (not current or getattr(current, 'out', False) or fingerprint(current) != decision.fingerprint
                    or (decision.blocked_link and not has_blocked_link(agent, current))
                    or (slash_cleanup and not is_slash_command(current))):
                decision.state, decision.result = 'STALE', 'Исходное сообщение изменено или удалено'
                db.session.commit()
                return decision.state
        if candidate in ('BAN', 'DELETE_BAN'):
            if not agent.chat_id.startswith('-100'):
                raise AnalysisError('Бан доступен только в супергруппе Telegram')
            permissions = await asyncio.wait_for(client.get_permissions(int(agent.chat_id), 'me'), 10)
            if not permissions or not getattr(permissions, 'ban_users', False):
                raise AnalysisError('У аккаунта нет права блокировать участников')
        role = None
        if candidate in MODERATION_ACTIONS or agent.allowed_sender_usernames:
            role = await self.sender_role(client, int(agent.chat_id), current, decision.user_id, agent.allowed_sender_usernames)
        if training_command is not None:
            if not await self.training_admin_can_moderate(client, int(agent.chat_id), training_author):
                raise AnalysisError('У автора команды больше нет прав удаления и бана')
            current = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
            if not current or fingerprint(current) != decision.fingerprint or str(getattr(current, 'sender_id', None)) != decision.user_id:
                raise AnalysisError('Сообщение изменено или удалено')
        if candidate in ('REPLY', 'WARN'):
            members = intake_members(decision, 'IGNORED')
            if await read_intake_members(client, int(agent.chat_id), members) is None:
                decision.state, decision.result = 'STALE', 'Часть обращения изменена или удалена'
                db.session.commit()
                return decision.state
        db.session.expire_all()
        if decision.state not in ('READY', 'REVIEW'):
            if manual:
                raise AnalysisError('Решение отменено или настройки изменились')
            return decision.state
        if not self.account_ready(agent) or agent.revision != decision.agent_revision:
            raise AnalysisError('Настройки изменились. Действие отменено')
        if datetime.utcnow() - decision.created_at > max_age:
            decision.state, decision.result = 'STALE', 'Решение устарело во время проверки Telegram'
            db.session.commit()
            return decision.state
        if role is not None:
            decision.sender_role = role
            if role == 'ALLOWLISTED':
                decision.action, decision.state, decision.result = 'IGNORE', 'IGNORED', ALLOWLISTED_RESULT
                decision.training_needed = False
                db.session.commit()
                return decision.state
            if role == 'UNKNOWN' and agent.allowed_sender_usernames and candidate not in MODERATION_ACTIONS:
                decision.state, decision.result = 'REVIEW', 'Белый список авторов не удалось проверить'
                db.session.commit()
                return decision.state
            if candidate in MODERATION_ACTIONS and role != 'MEMBER' and (role != 'CHANNEL' or candidate != 'DELETE'):
                decision.state = 'REVIEW'
                decision.result = (STAFF_REVIEW if role in PROTECTED_SENDER_ROLES else
                                   'Для этого действия Telegram должен подтвердить, что автор — участник чата')
                decision.training_needed = False
                db.session.commit()
                return decision.state
        if candidate not in ('DELETE', 'BAN', 'DELETE_BAN') and decision.intent in INFO_INTENTS:
            fresh_ids = {fact['id'] for fact in verified_facts(agent)}
            if decision.knowledge_revision != project_settings_owner(agent).knowledge_revision or any(value not in fresh_ids for value in decision.fact_ids):
                raise AnalysisError('Официальные источники устарели или изменились')
        gate = [AIAgent.revision == decision.agent_revision, AIAgent.consent == True,
                AIAgent.mode.in_(('ASSIST', 'AUTO'))]
        if candidate in ('BAN', 'DELETE_BAN'):
            gate.append(AIAgent.allow_ban == True)
        if candidate in ('DELETE', 'DELETE_BAN'):
            gate.append(AIAgent.allow_delete == True)
        if decision.blocked_link:
            gate.append(AIAgent.block_external_links == True)
        query = AIDecision.query.filter_by(id=decision.id).filter(
            AIDecision.state.in_(('READY', 'REVIEW')), AIDecision.agent.has(db.and_(*gate))
        )
        if training_owner is not None:
            query = query.filter(training_owner.exists())
        if candidate not in ('DELETE', 'BAN', 'DELETE_BAN') and decision.intent in INFO_INTENTS:
            owner_id = project_settings_owner(agent).id
            query = query.filter(db.exists().where(AIAgent.id == owner_id,
                                                   AIAgent.knowledge_revision == decision.knowledge_revision))
        claimed = query.update({'action': candidate, 'state': 'RUNNING', 'result': 'Выполнение'}, synchronize_session='fetch')
        if not claimed:
            db.session.rollback()
            raise AnalysisError('Решение отменено или настройки изменились')
        if decision.intake_id is not None and candidate in ('REPLY', 'WARN'):
            decision.intake_reply_claimed = True
        image_log = ''
        if prompt:
            busy = bool(self.image_tasks)
            if busy or not reserve_image(decision.user_id):
                decision.reply = image_notice(decision.language, busy)
                image_log = ('Генерация занята; лимит участника не списан' if busy
                             else 'Лимит: одна попытка генерации за 24 часа')
                prompt = None
        if prompt:
            decision.reply = ''
            decision.result = 'Генерируется изображение'
            decision.model = self.manager.app.config['OPENAI_IMAGE_MODEL']
        db.session.commit()
        if prompt:
            task = asyncio.create_task(self._finish_image(decision_id, decision.created_at, client, prompt))
            self.image_tasks.add(task)
            task.add_done_callback(self.image_tasks.discard)
            return 'RUNNING'
        try:
            if candidate == 'DELETE_BAN':
                return await self._delete_and_ban(client, agent, decision, max_age, training_sample)
            if candidate == 'BAN':
                await asyncio.wait_for(client.edit_permissions(int(agent.chat_id), int(decision.user_id), view_messages=False), 20)
                decision.state, decision.result = 'BANNED', 'Участник заблокирован по правилу сообщества. Сообщение отдельно не удалялось'
            elif candidate == 'DELETE':
                warning_result = ''
                warning_threshold = agent.vision_confidence if decision.payment_record else agent.moderation_confidence
                if ((decision.classification in SENSITIVE or decision.intent in SCAM_INTENTS)
                        and decision.confidence >= warning_threshold
                        and not self.cooldown(agent, decision, memory) and not intake_reply_claimed(decision)):
                    try:
                        source_language = warning_language(agent, decision.language, decision.classification)
                        warning = privacy_warning(source_language, payment=decision.classification == 'PAYMENT_DATA',
                                                  support=agent.support_router, agent=agent)
                        if not warning:
                            raise AnalysisError('Нет проверенного предупреждения на этом языке')
                        if decision.classification == 'PAYMENT_DATA' and agent.support_router and source_language not in SUPPORT_CHANNELS:
                            source_language = 'MIXED'
                        warning = await self.localize_reply(agent, warning, source_language, decision.language, shared_template=True)
                        if decision.intake_id is not None:
                            decision.intake_reply_claimed = True
                            db.session.commit()
                        sent = await asyncio.wait_for(client.send_message(int(agent.chat_id), warning, reply_to=decision.message_id,
                                                                         parse_mode=None, link_preview=False), 15)
                        remember_assistant_message(agent, decision, sent, warning)
                        agent.last_reply_at = memory.last_reply_at = datetime.utcnow()
                        memory.language, memory.last_intent = decision.language, decision.intent
                        warning_result = '; предупреждение отправлено ответом на исходное сообщение'
                    except Exception:
                        warning_result = '; предупреждение не подтверждено'
                    db.session.commit()
                    current = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
                    refreshed_role = await self.sender_role(client, int(agent.chat_id), current, decision.user_id,
                                                            agent.allowed_sender_usernames)
                    db.session.expire_all()
                    if not current or fingerprint(current) != decision.fingerprint or not self.account_ready(agent) or agent.revision != decision.agent_revision or datetime.utcnow() - decision.created_at > max_age:
                        decision.state, decision.result = 'PARTIAL', 'Предупреждение обработано; удаление отменено: сообщение или настройки изменились'
                        decision.completed_at = datetime.utcnow()
                        agent.last_error = decision.result
                        db.session.commit()
                        return decision.state
                    decision.sender_role = refreshed_role
                    if refreshed_role not in ('MEMBER', 'CHANNEL'):
                        decision.state, decision.result = 'PARTIAL', 'Предупреждение обработано; удаление отменено после повторной проверки роли автора'
                        decision.completed_at = datetime.utcnow()
                        db.session.commit()
                        return decision.state
                await asyncio.wait_for(client.delete_messages(int(agent.chat_id), [decision.message_id], revoke=True), 20)
                decision.state, decision.result = 'DELETED', 'Сообщение удалено' + warning_result
            else:
                reply = decision.reply if image_log else localized_reply
                decision.reply = reply
                if decision.intent in INFO_INTENTS:
                    urls = {fact['id']: [fact['source_url'], *fact.get('related_sources', [])] for fact in facts}
                    reply += '\n' + '\n'.join(dict.fromkeys(url for value in decision.fact_ids for url in urls[value]))
                outgoing_text, parse_mode = reply, None
                if decision.intent == 'SUBSCRIPTION_PROMO_CODE':
                    code = agent.subscription_promo_code
                    outgoing_text = escape(reply).replace('{PROMO_CODE}', f'<b>{escape(code)}</b>')
                    reply = reply.replace('{PROMO_CODE}', code)
                    decision.reply = reply
                    parse_mode = 'html'
                sent = await asyncio.wait_for(client.send_message(int(agent.chat_id), outgoing_text, reply_to=decision.message_id,
                                                                parse_mode=parse_mode, link_preview=False), 20)
                decision.state, decision.result = 'SENT', image_log or 'Ответ отправлен'
                agent.last_reply_at = memory.last_reply_at = datetime.utcnow()
                memory.language, memory.last_intent = decision.language, decision.intent
                if decision.intent == 'GREETING':
                    memory.greeted = True
                remember_assistant_message(agent, decision, sent, reply)
            decision.completed_at = datetime.utcnow()
            db.session.commit()
        except asyncio.CancelledError:
            db.session.rollback()
            decision = db.session.get(AIDecision, decision_id)
            if decision and decision.state == 'RUNNING':
                decision.state, decision.result = 'UNCERTAIN', 'Выполнение прервано. Проверьте Telegram; автоматического повтора нет'
                db.session.commit()
            raise
        except Exception as exc:
            db.session.rollback()
            decision = db.session.get(AIDecision, decision_id)
            if decision.state in ('DELETED', 'BANNED'):
                decision.result = 'Удаление подтверждено, последующие действия не завершены' if decision.state == 'DELETED' else 'Бан подтверждён, последующие действия не завершены'
            else:
                decision.state = 'ERROR' if isinstance(exc, errors.RPCError) else 'UNCERTAIN'
                decision.result = 'Telegram отклонил действие' if decision.state == 'ERROR' else 'Результат не подтверждён. Проверьте Telegram; автоматического повтора нет'
            agent.last_error = decision.result
            db.session.commit()
        return decision.state

    async def _finish_image(self, decision_id, created_at, client, prompt):
        with self.manager.app.app_context():
            decision = db.session.get(AIDecision, decision_id)
            if not decision or decision.created_at != created_at or decision.state != 'RUNNING':
                return
            agent = decision.agent
            upload_started = False
            try:
                if not self._image_ready(agent, decision, client):
                    decision.state, decision.result = 'STALE', 'Генерация отменена: настройки изменились'
                    return
                chat_id, message_id = int(agent.chat_id), decision.message_id
                db.session.commit()
                picture = await generate_picture(self.manager.app, prompt)
                current = await asyncio.wait_for(client.get_messages(chat_id, ids=message_id), 10)
                db.session.expire_all()
                if (not current or fingerprint(current) != decision.fingerprint or getattr(current, 'out', False)
                        or str(getattr(current, 'sender_id', '') or '') != decision.user_id
                        or not self._image_ready(agent, decision, client)):
                    decision.state, decision.result = 'STALE', 'Отправка отменена: сообщение или настройки изменились'
                    return
                upload_started = True
                sent = await asyncio.wait_for(client.send_file(chat_id, picture, reply_to=message_id), 30)
                remember_assistant_message(agent, decision, sent)
                decision.state, decision.result = 'SENT', 'Изображение сгенерировано и отправлено'
                agent.last_reply_at = datetime.utcnow()
            except asyncio.CancelledError:
                decision.state = 'UNCERTAIN' if upload_started else 'ERROR'
                decision.result = 'Генерация или отправка прервана; автоматического повтора нет'
                raise
            except Exception as exc:
                logger.warning('AI image failure: error_type=%s', type(exc).__name__)
                decision.state = 'UNCERTAIN' if upload_started else 'ERROR'
                decision.result = 'Отправка изображения не подтверждена' if upload_started else 'Не удалось создать изображение'
                agent.last_error = decision.result
            finally:
                decision.completed_at = datetime.utcnow()
                db.session.commit()

    def _image_ready(self, agent, decision, client):
        return (decision.state == 'RUNNING' and agent.mode == 'AUTO' and agent.dialogue_enabled
                and agent.image_generation_enabled and agent.revision == decision.agent_revision
                and self.account_ready(agent) and self.manager.clients.get(agent.account_id) is client
                and datetime.utcnow() - decision.created_at <= MAX_AGE)

    async def _delete_and_ban(self, client, agent, decision, max_age, training_sample=None):
        decision_id = decision.id
        ban_confirmed, delete_confirmed, in_flight = False, False, None

        def finish_error(exc):
            db.session.rollback()
            row = db.session.get(AIDecision, decision_id)
            rejected = isinstance(exc, errors.RPCError)
            def status(operation, confirmed):
                if confirmed:
                    return 'DONE'
                return ('ERROR' if rejected else 'UNCERTAIN') if in_flight == operation else 'SKIPPED'
            row.ban_status, row.delete_status = status('ban', ban_confirmed), status('delete', delete_confirmed)
            if ban_confirmed and delete_confirmed:
                row.state, row.result = 'DELETED_BANNED', 'Бан и удаление подтверждены'
            elif ban_confirmed:
                row.state = 'PARTIAL'
                row.result = 'Бан подтверждён; ' + ('удаление отклонено Telegram' if row.delete_status == 'ERROR' else
                    'результат удаления не подтверждён' if row.delete_status == 'UNCERTAIN' else 'удаление не запускалось')
                if isinstance(exc, AnalysisError):
                    row.result += ': ' + str(exc)
            else:
                row.state = 'ERROR' if rejected or in_flight is None else 'UNCERTAIN'
                row.result = 'Бан отклонён; удаление не запускалось' if rejected else (
                    'Результат бана не подтверждён; удаление не запускалось' if in_flight else 'Бан и удаление не запускались')
            row.result += '. Автоматического повтора нет'
            row.completed_at = datetime.utcnow()
            agent.last_error = row.result if row.state != 'DELETED_BANNED' else ''
            logger.warning('AI combined action stopped: phase=%s error_type=%s', in_flight, type(exc).__name__)
            db.session.commit()
            return row.state

        try:
            decision.ban_status, decision.delete_status = 'RUNNING', 'PENDING'
            db.session.commit()
            in_flight = 'ban'
            await asyncio.wait_for(client.edit_permissions(int(agent.chat_id), int(decision.user_id), view_messages=False), 20)
            ban_confirmed, in_flight = True, None
            decision.ban_status, decision.result = 'DONE', 'Бан подтверждён; проверяется удаление'
            db.session.commit()
            # Telegram has no atomic ban+delete; recheck before the second mutation.
            current = await asyncio.wait_for(client.get_messages(int(agent.chat_id), ids=decision.message_id), 10)
            permissions = await asyncio.wait_for(client.get_permissions(int(agent.chat_id), 'me'), 10)
            allowlisted = await self.sender_is_allowlisted(client, int(decision.user_id), agent.allowed_sender_usernames)
            db.session.expire_all()
            record = AIMessage.query.filter_by(agent_id=agent.id, message_id=decision.message_id).first()
            if not self.account_ready(agent) or agent.revision != decision.agent_revision or datetime.utcnow() - decision.created_at > max_age:
                raise AnalysisError('Настройки изменились или решение устарело')
            if not record or record.fingerprint != decision.fingerprint or not current or fingerprint(current) != decision.fingerprint or getattr(current, 'out', False) or str(getattr(current, 'sender_id', '') or '') != decision.user_id:
                raise AnalysisError('Исходное сообщение изменено, удалено или автор не подтверждён')
            if not permissions or not getattr(permissions, 'delete_messages', False) or not agent.allow_delete:
                raise AnalysisError('Нет разрешения или права удаления')
            if allowlisted is not False:
                raise AnalysisError(ALLOWLISTED_RESULT if allowlisted else 'Белый список авторов не удалось проверить')
            decision.delete_status = 'RUNNING'
            db.session.commit()
            in_flight = 'delete'
            await asyncio.wait_for(client.delete_messages(int(agent.chat_id), [decision.message_id], revoke=True), 20)
            delete_confirmed, in_flight = True, None
            decision.delete_status = 'DONE'
            decision.state, decision.result = 'DELETED_BANNED', 'Сообщение удалено; автор заблокирован'
            if training_sample is not None:
                decision.result += '. ' + remember_chat_spam(agent, training_sample)
            decision.completed_at = datetime.utcnow()
            db.session.commit()
            return decision.state
        except asyncio.CancelledError as exc:
            finish_error(exc)
            raise
        except Exception as exc:
            return finish_error(exc)

    async def handle_channel_post(self, account_id, client, event):
        if self.manager.clients.get(account_id) is not client:
            return False
        with self.manager.app.app_context():
            agents = AIAgent.query.filter_by(account_id=account_id, channel_id=str(event.chat_id),
                                            consent=True, inherit_project_settings=False).filter(AIAgent.mode != 'OFF').all()
            if not agents and getattr(event.message, 'post', False):
                projects = AIAgent.query.filter_by(account_id=account_id, shared_agent_id=None, consent=True).filter(
                    AIAgent.mode != 'OFF', AIAgent.additional_channel_ids != '').all()
                return any(str(event.chat_id) in project.additional_channel_ids.splitlines() for project in projects)
            targets = [(agent.id, agent.created_at) for agent in agents]
            for agent_id, created_at in targets:
                async with self.locks[agent_id]:
                    try:
                        db.session.expire_all()
                        agent = db.session.get(AIAgent, agent_id)
                        if not agent or agent.created_at != created_at or not self.account_ready(agent) or agent.account_id != account_id or agent.channel_id != str(event.chat_id):
                            continue
                        text = getattr(event.message, 'raw_text', None) or getattr(event.message, 'text', '') or ''
                        if text:
                            await ingest(self.manager.app, agent, text, 'tg:' + str(event.message.id),
                                         telegram_source(agent.channel_id, event.message.id), event.message.id)
                    except Exception:
                        db.session.rollback()
                        agent = db.session.get(AIAgent, agent_id)
                        if agent and agent.created_at == created_at:
                            agent.last_error = 'Официальный пост не разобран. Старое подтверждение при редактировании снято'
                            db.session.commit()
            return bool(agents)

    async def handle_deleted(self, account_id, event):
        if not event.chat_id:
            return
        with self.manager.app.app_context():
            agents = AIAgent.query.filter_by(account_id=account_id).all()
            targets = [(agent.id, agent.created_at) for agent in agents]
            for agent_id, created_at in targets:
                async with self.locks[agent_id]:
                    db.session.expire_all()
                    agent = db.session.get(AIAgent, agent_id)
                    if not agent or agent.created_at != created_at or agent.account_id != account_id:
                        continue
                    if not agent.inherit_project_settings and str(event.chat_id) == agent.channel_id:
                        for fact in AIFact.query.filter_by(agent_id=agent.id).filter(AIFact.source_message_id.in_(event.deleted_ids)).all():
                            archive(fact)
                            fact.deleted, fact.approved = True, False
                            if fact.related_id:
                                parent = db.session.get(AIFact, fact.related_id)
                                if parent:
                                    parent.approved = False
                            fact.revision += 1
                            agent.knowledge_revision += 1
                    if str(event.chat_id) == agent.chat_id:
                        AIMessage.query.filter_by(agent_id=agent.id).filter(AIMessage.message_id.in_(event.deleted_ids)).delete(synchronize_session='fetch')
                        AIDecision.query.filter_by(agent_id=agent.id).filter(AIDecision.message_id.in_(event.deleted_ids),
                            AIDecision.state.in_(('READY', 'REVIEW', 'OBSERVED', 'QUEUED', 'ANALYZING'))).update({'state': 'STALE', 'training_status': 'SUPERSEDED'}, synchronize_session='fetch')
                    db.session.commit()
