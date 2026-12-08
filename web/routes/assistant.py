from datetime import datetime
import math
import re
import secrets

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError

from ai_assistant import PROTECTED_SENDER_ROLES
from ai_engine import redact
from ai_examples import invalidate_decisions
from ai_locales import LANGUAGE_LABELS, parse_glossary, valid_contact
from ai_moderation import MODERATION_PRESETS, PROJECT_MODERATION_ACTIONS
from ai_health import checks, telegram_checks
from ai_knowledge import STATUSES, archive, import_site, ingest, source_url_allowed, telegram_source
from ai_links import normalize_allowlist
from models import Account, AIAgent, AIDecision, AIExample, AIReplayRun, AIModerationRule, AIFact, AIFactHistory, AIMessage, AIUserContext, db
from web.assistant_display import ACTION_LABELS, CLASSIFICATION_LABELS, INTENT_LABELS, MODE_LABELS, SENDER_ROLE_LABELS, STATE_LABELS
from web.routes.profile import run

assistant_bp = Blueprint('assistant', __name__)
MODES = ('OFF', 'OBSERVE', 'ASSIST', 'AUTO')
FLAGS = ('consent', 'community_replies', 'loss_replies', 'receipt_recheck', 'support_router', 'information',
         'vision', 'scam_detection', 'allow_delete', 'allow_ban', 'semantic_memory')
DELETE_FLAGS = ('delete_personal_data', 'delete_payment_data', 'delete_identity_documents')
CHAT_DIALOGUE_FLAGS = ('dialogue_enabled', 'community_replies', 'loss_replies', 'receipt_recheck')
SHARED_AGENT_FIELDS = (
    'name', 'account_id', 'dialogue_alias', 'dialogue_persona', *CHAT_DIALOGUE_FLAGS,
    'image_generation_enabled', 'project_name', 'project_aliases', 'project_moderation_action',
    'block_external_links', 'allowed_links', 'support_contact', 'subscription_promo_code',
)
SUPPORT_FIELDS = ('support_contact', 'support_text', 'privacy_text', 'manager_verification_text', 'bonus_help_text')
PROJECT_SETTINGS_FIELDS = tuple(dict.fromkeys((
    *SHARED_AGENT_FIELDS, *FLAGS, *DELETE_FLAGS, *SUPPORT_FIELDS, 'channel_id', 'allowed_sender_usernames',
    'reply_confidence', 'moderation_confidence', 'vision_confidence', 'ban_confidence',
    'chat_cooldown', 'user_cooldown', 'intent_cooldown', 'fact_max_age_hours',
)))
LANGUAGE_FIELDS = ('fallback_language', 'language_profile', 'custom_language', 'language_instructions', 'glossary')
SETTING_FIELDS = {
    'settings': ('name', 'mode', 'account_id', 'chat_id', 'channel_id', 'additional_channel_ids', 'consent', 'vision'),
    'dialogue': (*CHAT_DIALOGUE_FLAGS, 'dialogue_alias', 'dialogue_persona', 'image_generation_enabled'),
    'moderation': ('allow_delete', 'allow_ban', 'scam_detection', *DELETE_FLAGS, 'block_external_links', 'allowed_links',
                   'training_admin_username', 'project_name', 'project_aliases', 'project_moderation_action',
                   'allowed_sender_usernames', 'subscription_promo_code'),
    'advanced': (*LANGUAGE_FIELDS,
                 'information', 'semantic_memory', 'reply_confidence', 'moderation_confidence',
                 'vision_confidence', 'ban_confidence', 'chat_cooldown', 'user_cooldown', 'intent_cooldown', 'fact_max_age_hours'),
}
REVIEW_ACTIONS = {
    'replies': ('REPLY', 'WARN'),
    'moderation': ('DELETE', 'BAN', 'DELETE_BAN', 'MODERATE'),
}


def csrf():
    token = session.setdefault('assistant_csrf', secrets.token_urlsafe(32))
    if request.method == 'POST' and not secrets.compare_digest(request.form.get('csrf_token', '').encode('utf-8'), token.encode('utf-8')):
        abort(400)
    return token


@assistant_bp.before_request
def protect():
    csrf()


@assistant_bp.after_request
def no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def fail(exc):
    db.session.rollback()
    flash(str(exc) if isinstance(exc, ValueError) else 'Не удалось выполнить запрос. Действие не повторялось; проверьте журнал.', 'danger')


@assistant_bp.get('/')
def index():
    agents = AIAgent.query.order_by(db.func.coalesce(AIAgent.shared_agent_id, AIAgent.id), AIAgent.id).all()
    return render_template('assistant_index.html', agents=agents, csrf_token=csrf(), modes=MODES, mode_labels=MODE_LABELS,
                           accounts=Account.query.filter_by(status='authorized').all(), language_labels=LANGUAGE_LABELS,
                           connected_ids=current_app.telegram_manager.connected_accounts if current_app.telegram_manager else [])


def locale_fields(agent, data, language):
    locale = {}
    for key, limit in (('language_profile', 20), ('custom_language', 80), ('language_instructions', 1500),
                       ('glossary', 4000), ('support_contact', 200), ('support_text', 500), ('privacy_text', 300),
                       ('manager_verification_text', 500), ('bonus_help_text', 500)):
        default = getattr(agent, key, None)
        if default is None:
            default = 'ethiopia' if key == 'language_profile' else 'support@betjam.com' if key == 'support_contact' else ''
        value = data.get(key, default).strip()
        if len(value) > limit:
            raise ValueError(f'{key}: максимум {limit} символов')
        locale[key] = value
    if locale['language_profile'] not in ('ethiopia', 'general'):
        raise ValueError('Выберите языковой профиль')
    if language == 'CUSTOM' and not locale['custom_language']:
        raise ValueError('Укажите название другого языка')
    parse_glossary(locale['glossary'])
    if not valid_contact(locale['support_contact']):
        raise ValueError('Контакт поддержки: email или адрес HTTPS')
    if locale['language_profile'] == 'general' and (agent.language_profile or 'ethiopia') == 'ethiopia' and locale['support_contact'] == 'support@betjam.com':
        locale['support_contact'] = ''
    if len((locale['privacy_text'] + locale['support_text'] + locale['support_contact']).encode('utf-16-le')) // 2 > 750:
        raise ValueError('Предупреждение, ответ поддержки и контакт: не больше 750 символов вместе')
    return locale


def settings(agent, data, *, section=None):
    dialogue_override = False
    if agent.shared_agent_id:
        shared = db.session.get(AIAgent, agent.shared_agent_id)
        dialogue_override = (data.get('dialogue_override') == 'on' if section == 'dialogue'
                             else agent.dialogue_override)
        data = dict(data)
        fields = PROJECT_SETTINGS_FIELDS if agent.inherit_project_settings else SHARED_AGENT_FIELDS
        for key in fields:
            if dialogue_override and key in CHAT_DIALOGUE_FLAGS and section == 'dialogue':
                continue
            source = agent if dialogue_override and key in CHAT_DIALOGUE_FLAGS else shared
            value = getattr(source, key)
            data[key] = ('on' if value else '') if isinstance(value, bool) else str(value or '')
        if agent.inherit_project_settings:
            data['mode'] = 'OFF' if agent.project_chat_paused else shared.mode
    name, mode = data.get('name', '').strip(), data.get('mode', '')
    if not name or len(name) > 100 or mode not in MODES:
        raise ValueError('Укажите название и режим работы')
    account = db.session.get(Account, int(data.get('account_id', '0')))
    if not account or account.status != 'authorized':
        raise ValueError('Выберите авторизованный аккаунт')
    chat_id = str(int(data.get('chat_id', '0')))
    channel_id = data.get('channel_id', '').strip()
    if int(chat_id) >= 0 or len(chat_id) > 20:
        raise ValueError('Укажите отрицательный числовой ID группы, например -100…')
    if agent.id and agent.chat_id != chat_id:
        raise ValueError('Для другого чата создайте отдельного ассистента')
    if channel_id:
        channel_id = str(int(channel_id))
        if (not channel_id.startswith('-100') or len(channel_id) > 20 or channel_id == chat_id
                or (agent.id and AIAgent.query.filter_by(shared_agent_id=agent.id, chat_id=channel_id).first())):
            raise ValueError('Укажите отдельный официальный канал с ID -100…')
    if not agent.shared_agent_id:
        additional = data.get('additional_channel_ids', agent.additional_channel_ids or '')
        channel_ids = list(dict.fromkeys(value for value in re.split(r'[\s,]+', additional) if value))
        if len(channel_ids) > 20 or any(not re.fullmatch(r'-100[0-9]{1,16}', value) for value in channel_ids):
            raise ValueError('Укажите до 20 дополнительных каналов. Каждый ID должен начинаться с -100')
        if chat_id in channel_ids or (agent.id and channel_ids and AIAgent.query.filter_by(shared_agent_id=agent.id)
                                     .filter(AIAgent.chat_id.in_(channel_ids)).first()):
            raise ValueError('В списке официальных каналов должны быть каналы проекта, отдельные от подключённых чатов')
        agent.additional_channel_ids = '\n'.join(value for value in channel_ids if value != channel_id)
    flags = {flag: data.get(flag) == 'on' for flag in FLAGS}
    flags.update({flag: data.get(flag) == 'on' for flag in DELETE_FLAGS})
    block_external_links = data.get('block_external_links', 'on' if agent.block_external_links else '') == 'on'
    allowed_links = normalize_allowlist(data.get('allowed_links', agent.allowed_links or ''))
    usernames_text = data.get('allowed_sender_usernames', agent.allowed_sender_usernames or '')
    usernames = list(dict.fromkeys(value.removeprefix('@').lower() for value in re.split(r'[\s,]+', usernames_text) if value))
    if len(usernames_text) > 4000 or len(usernames) > 100 or any(
            not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', value, flags=re.ASCII) for value in usernames):
        raise ValueError('Белый список авторов: до 100 Telegram @username латиницей, по одному на строку')
    training_admin = agent.training_admin_username
    if not agent.shared_agent_id:
        training_admin = data.get('training_admin_username', training_admin or '').strip().removeprefix('@').lower()
        if training_admin and not re.fullmatch(r'[a-z][a-z0-9_]{3,31}', training_admin, flags=re.ASCII):
            raise ValueError('Укажите Telegram @username администратора латинскими буквами, цифрами и подчёркиванием')
    project_name = ' '.join(data.get('project_name', agent.project_name or '').split())
    project_aliases = data.get('project_aliases', agent.project_aliases or '')
    aliases = list(dict.fromkeys(line.strip() for line in project_aliases.splitlines() if line.strip()))
    project_action = data.get('project_moderation_action', agent.project_moderation_action or 'OFF')
    promo_code = data.get('subscription_promo_code', agent.subscription_promo_code or '').strip()
    if promo_code and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', promo_code):
        raise ValueError('Промокод за подписку может содержать до 64 латинских букв, цифр, дефисов и подчёркиваний')
    if len(project_name) > 100 or len(project_aliases) > 1000 or len(aliases) > 20 or any(len(alias) > 100 for alias in aliases):
        raise ValueError('Название проекта до 100 символов. Можно указать до 20 вариантов названия, всего до 1000 символов')
    if project_action not in PROJECT_MODERATION_ACTIONS:
        raise ValueError('Выберите действие для упоминаний других проектов')
    if project_action != 'OFF' and not project_name:
        raise ValueError('Укажите название проекта, чтобы включить модерацию упоминаний')
    dialogue_enabled = data.get('dialogue_enabled', 'on' if agent.dialogue_enabled else '') == 'on'
    image_generation = data.get('image_generation_enabled', 'on' if agent.image_generation_enabled else '') == 'on'
    alias = ' '.join(data.get('dialogue_alias', agent.dialogue_alias or '').split())
    persona = data.get('dialogue_persona', agent.dialogue_persona or '').strip()
    if alias and (len(alias) > 40 or not alias.replace('-', '').replace(' ', '').isalnum()):
        raise ValueError('Имя для обращения: до 40 символов, только буквы, цифры, пробелы и дефисы')
    if len(persona) > 600:
        raise ValueError('Характер агента: не больше 600 символов')
    language = data.get('fallback_language', agent.fallback_language or 'ENGLISH')
    if language not in LANGUAGE_LABELS:
        raise ValueError('Выберите язык ответов без подписи')
    locale = locale_fields(agent, data, language)
    if agent.shared_agent_id:
        locale['support_contact'] = shared.support_contact
    if mode == 'AUTO' and section in (None, 'settings') and data.get('auto_confirm') != 'on':
        raise ValueError('Подтвердите автоматические действия или выберите другой режим')
    if mode != 'OFF' and (not flags['consent'] or not current_app.config.get('OPENAI_API_KEY')):
        raise ValueError('Для анализа нужны OPENAI_API_KEY и разрешение передачи данных в OpenAI')
    if flags['semantic_memory'] and (not flags['consent'] or not current_app.config.get('OPENAI_API_KEY')):
        raise ValueError('Для смысловой памяти нужны OPENAI_API_KEY и разрешение передачи данных в OpenAI')
    numbers = {}
    ban_confidence = float(data.get('ban_confidence', agent.ban_confidence or 0.98))
    if not math.isfinite(ban_confidence) or not 0.95 <= ban_confidence <= 1:
        raise ValueError('Порог бана: от 0.95 до 1')
    numbers['ban_confidence'] = ban_confidence
    for field in ('reply_confidence', 'moderation_confidence', 'vision_confidence'):
        value = float(data.get(field, '0'))
        if not math.isfinite(value) or not 0.5 <= value <= 1:
            raise ValueError('Порог уверенности должен быть от 0.5 до 1')
        numbers[field] = value
    for field in ('chat_cooldown', 'user_cooldown', 'intent_cooldown'):
        value = int(data.get(field, '0'))
        if not 10 <= value <= 86400:
            raise ValueError('Пауза между ответами: от 10 до 86400 секунд')
        numbers[field] = value
    age = int(data.get('fact_max_age_hours', '72'))
    if not 1 <= age <= 168:
        raise ValueError('Свежесть источника: от 1 до 168 часов')
    if agent.id and (agent.channel_id != channel_id or agent.account_id != account.id or (agent.mode == 'OFF' and mode != 'OFF')):
        for fact in AIFact.query.filter_by(agent_id=agent.id).all():
            archive(fact)
            fact.approved = False
        agent.knowledge_revision += 1
    agent.name, agent.mode, agent.chat_id, agent.channel_id, agent.account_id = name, mode, chat_id, channel_id, account.id
    agent.fallback_language = language
    agent.block_external_links, agent.allowed_links = block_external_links, allowed_links
    agent.allowed_sender_usernames = '\n'.join(usernames)
    if training_admin != agent.training_admin_username:
        agent.training_admin_username, agent.training_admin_id = training_admin, None
    agent.project_name, agent.project_aliases, agent.project_moderation_action = project_name, '\n'.join(aliases), project_action
    agent.subscription_promo_code = promo_code
    agent.dialogue_enabled, agent.dialogue_alias, agent.dialogue_persona = dialogue_enabled, alias, persona
    agent.dialogue_override = dialogue_override
    agent.image_generation_enabled = image_generation
    for key, value in locale.items():
        setattr(agent, key, value)
    for key, value in {**flags, **numbers, 'fact_max_age_hours': age}.items():
        setattr(agent, key, value)
    agent.memory_error, agent.memory_retry_at = '', None
    agent.revision = (agent.revision or 0) + 1


def section_settings(agent, section):
    form = request.form
    if (form.get('agent_created_at') != agent.created_at.isoformat()
            or form.get('agent_revision') != str(agent.revision)):
        raise ValueError('Настройки изменились. Обновите страницу')
    section_fields = SETTING_FIELDS[section]
    if agent.inherit_project_settings:
        section_fields = CHAT_DIALOGUE_FLAGS if section == 'dialogue' else LANGUAGE_FIELDS
    data = {}
    for fields in SETTING_FIELDS.values():
        for key in fields:
            value = getattr(agent, key)
            if key in FLAGS or key in DELETE_FLAGS or key in ('dialogue_enabled', 'image_generation_enabled', 'block_external_links'):
                data[key] = form.get(key) if key in section_fields else ('on' if value else '')
            elif key in section_fields:
                data[key] = form.get(key, str(value) if value is not None else '')
            elif value is not None:
                data[key] = str(value)
    data['support_router'] = 'on' if agent.support_router else ''
    if section == 'dialogue':
        data['dialogue_override'] = form.get('dialogue_override')
    if section == 'settings':
        data['auto_confirm'] = form.get('auto_confirm')
    return data


def inherited_settings(primary, paused=False):
    return {key: getattr(primary, key) for key in PROJECT_SETTINGS_FIELDS} | {'mode': 'OFF' if paused else primary.mode}


def apply_linked_settings(primary, chat, *, stopping=False, refresh=False):
    if chat.inherit_project_settings:
        shared = inherited_settings(primary, chat.project_chat_paused)
    else:
        shared = {key: getattr(primary, key) for key in SHARED_AGENT_FIELDS}
    if chat.dialogue_override:
        for key in CHAT_DIALOGUE_FLAGS:
            shared.pop(key, None)
    updates = {key: value for key, value in shared.items() if getattr(chat, key) != value}
    if not updates and not refresh:
        return
    if not stopping and AIDecision.query.filter_by(agent_id=chat.id, state='RUNNING').first():
        raise ValueError('Дождитесь завершения действия в подключённом чате')
    if 'account_id' in updates and not chat.inherit_project_settings:
        chat.mode = 'OFF'
    if not chat.inherit_project_settings and 'support_contact' in updates:
        notices = chat.privacy_text + chat.support_text + shared['support_contact']
        if len(notices.encode('utf-16-le')) // 2 > 750:
            raise ValueError(f'Сократите шаблоны поддержки в чате {chat.chat_id}: вместе с контактом разрешено до 750 символов')
    for key, value in updates.items():
        setattr(chat, key, value)
    invalidate_decisions(chat)


def sync_linked_chats(agent, *, stopping=False, source_language_changed=False, shared_policy_changed=False):
    if agent.shared_agent_id:
        return
    for chat in AIAgent.query.filter_by(shared_agent_id=agent.id).all():
        if not stopping or chat.inherit_project_settings:
            apply_linked_settings(agent, chat, stopping=stopping,
                                  refresh=shared_policy_changed or (source_language_changed and chat.inherit_project_settings))


def review_context(agent_id, query):
    category = request.args.get('category', 'all')
    if category in REVIEW_ACTIONS:
        query = query.filter(AIDecision.action.in_(REVIEW_ACTIONS[category]))
    else:
        category = 'all'
    page = max(1, min(request.args.get('page', 1, type=int), 100000))
    items = query.order_by(AIDecision.id.desc()).paginate(page=page, per_page=20, error_out=False)
    if not items.items and items.total and items.page > 1:
        items = query.order_by(AIDecision.id.desc()).paginate(page=items.pages, per_page=20, error_out=False)
    case_id = request.args.get('case', type=int)
    selected = next((item for item in items.items if item.id == case_id), None)
    selected = selected or (items.items[0] if items.items else None)
    message = AIMessage.query.filter_by(agent_id=agent_id, message_id=selected.message_id,
                                       fingerprint=selected.fingerprint).first() if selected else None
    return dict(review_page=items, review_category=category, selected_case=selected,
                recorded_text=message.text if message else '')


@assistant_bp.post('/add')
def add():
    agent = AIAgent()
    try:
        settings(agent, request.form)
        db.session.add(agent)
        db.session.commit()
        flash('Ассистент назначен. Подключение аккаунта и членство в чате не менялись.', 'success')
        return redirect(url_for('assistant.edit', agent_id=agent.id))
    except IntegrityError:
        fail(ValueError('Для этого чата ассистент уже назначен'))
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.index'))


@assistant_bp.route('/<int:agent_id>', methods=['GET', 'POST'])
def edit(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    tab = request.args.get('tab', 'review')
    if request.method == 'POST':
        section = request.form.get('section')
        if section and section not in SETTING_FIELDS:
            abort(400)
        tab = section or 'settings'
        try:
            if agent.inherit_project_settings and section not in ('advanced', 'dialogue'):
                raise ValueError('Рабочие настройки меняются у основного агента')
            if AIDecision.query.filter_by(agent_id=agent.id, state='RUNNING').first():
                raise ValueError('Дождитесь завершения текущего действия')
            source_language = (agent.fallback_language, agent.custom_language)
            shared_policy = (agent.training_admin_username, agent.channel_id, agent.additional_channel_ids)
            settings(agent, section_settings(agent, section) if section else request.form, section=section or None)
            sync_linked_chats(agent, source_language_changed=source_language != (agent.fallback_language, agent.custom_language),
                              shared_policy_changed=shared_policy != (
                                  agent.training_admin_username, agent.channel_id, agent.additional_channel_ids))
            AIDecision.query.filter_by(agent_id=agent.id).filter(AIDecision.state.in_(('READY', 'REVIEW'))).update({'state': 'STALE'}, synchronize_session='fetch')
            db.session.commit()
            flash('Настройки сохранены', 'success')
            return redirect(url_for('assistant.edit', agent_id=agent.id, tab=tab))
        except Exception as exc:
            fail(exc)
    if tab not in ('journal', 'review', 'knowledge', 'deleted', 'scam', 'examples', 'training',
                   'scenarios', 'moderation', 'queue', 'settings', 'diagnostics', 'advanced', 'dialogue', 'chats'):
        tab = 'review'
    query = AIDecision.query.filter_by(agent_id=agent.id)
    review_count = query.filter_by(state='REVIEW').count()
    if tab == 'review':
        query = query.filter_by(state='REVIEW')
    if tab == 'queue':
        query = query.filter(AIDecision.state.in_(('QUEUED', 'ANALYZING')))
    elif tab == 'deleted':
        query = query.filter(AIDecision.state.in_(('DELETED', 'DELETED_BANNED')))
    elif tab == 'scam':
        query = query.filter(AIDecision.intent.in_(('SCAM', 'FAKE_AGENT', 'FAKE_SUPPORT')))
    activity_tabs = ('journal', 'queue', 'deleted', 'scam')
    decisions = query.order_by(AIDecision.id.desc()).limit(100).all() if tab in activity_tabs else []
    stats = (db.session.query(AIDecision.intent, db.func.count(AIDecision.id))
             .filter_by(agent_id=agent.id).group_by(AIDecision.intent).all()) if tab == 'journal' else []
    from web.routes.assistant_examples import example_context
    from web.routes.assistant_training import training_context
    primary = db.session.get(AIAgent, agent.shared_agent_id) if agent.shared_agent_id else agent
    linked_chats = AIAgent.query.filter_by(shared_agent_id=primary.id).order_by(AIAgent.id).all() if tab == 'chats' else []
    return render_template('assistant_edit.html', agent=agent, modes=MODES, csrf_token=csrf(), tab=tab,
        mode_labels=MODE_LABELS, action_labels=ACTION_LABELS, classification_labels=CLASSIFICATION_LABELS,
        intent_labels=INTENT_LABELS, state_labels=STATE_LABELS,
        sender_role_labels=SENDER_ROLE_LABELS, protected_sender_roles=PROTECTED_SENDER_ROLES,
        primary_agent=primary, linked_chats=linked_chats,
        **(review_context(agent.id, query) if tab == 'review' else {}),
        **(example_context(agent) if tab == 'examples' else {}),
        **(training_context(agent, tab) if tab == 'training' else {}),
        moderation_rules=(AIModerationRule.query.filter_by(agent_id=agent.id)
                          .order_by(AIModerationRule.id.desc()).all()) if tab == 'moderation' else [],
        moderation_presets=MODERATION_PRESETS,
        training_count=AIDecision.query.filter_by(agent_id=agent.id, training_needed=True, training_status='OPEN').filter(
            ~AIDecision.state.in_(('QUEUED', 'ANALYZING', 'RUNNING', 'SENT', 'DELETED', 'BANNED', 'DELETED_BANNED', 'PARTIAL', 'UNCERTAIN'))).count(),
        accounts=Account.query.filter_by(status='authorized').all() if tab == 'settings' else [],
        decisions=decisions, review_count=review_count,
        facts=AIFact.query.filter_by(agent_id=agent.id).order_by(AIFact.id.desc()).limit(100).all() if tab == 'knowledge' else [],
        stats=stats, connected=bool(current_app.telegram_manager and agent.account_id in current_app.telegram_manager.connected_accounts),
        health=checks(current_app, agent, session.get('assistant_checks', {}).get(str(agent.id))) if tab == 'diagnostics' else None)


@assistant_bp.post('/<int:agent_id>/chats')
def attach_chat(agent_id):
    primary = AIAgent.query.get_or_404(agent_id)
    try:
        if (primary.shared_agent_id or request.form.get('agent_created_at') != primary.created_at.isoformat()
                or request.form.get('agent_revision') != str(primary.revision)):
            raise ValueError('Настройки основного агента изменились. Обновите страницу')
        if not primary.account or primary.account.status != 'authorized':
            raise ValueError('Выберите авторизованный Telegram-аккаунт в настройках основного агента')
        try:
            chat_id = str(int(request.form.get('chat_id', '0')))
        except ValueError:
            raise ValueError('Укажите отрицательный числовой ID чата') from None
        if int(chat_id) >= 0 or len(chat_id) > 20:
            raise ValueError('Укажите отрицательный числовой ID чата')
        if chat_id == primary.channel_id or chat_id in primary.additional_channel_ids.splitlines():
            raise ValueError('Этот ID уже указан как официальный канал проекта')
        language = request.form.get('fallback_language', primary.fallback_language)
        custom_language = request.form.get('custom_language', primary.custom_language).strip() if language == 'CUSTOM' else ''
        if language not in LANGUAGE_LABELS or (language == 'CUSTOM' and not 0 < len(custom_language) <= 80):
            raise ValueError('Выберите язык чата. Для другого языка укажите его название')
        if not AIAgent.query.filter_by(id=primary.id, revision=primary.revision, created_at=primary.created_at).update(
                {'revision': primary.revision}, synchronize_session=False):
            raise ValueError('Настройки основного агента изменились. Обновите страницу')
        locale = {}
        profile = 'ethiopia' if language in ('AMHARIC', 'AMHARIC_LATIN', 'OROMO') else 'general'
        if language == primary.fallback_language and (language != 'CUSTOM' or custom_language == primary.custom_language):
            profile = primary.language_profile
            locale = {key: getattr(primary, key) for key in ('language_instructions', 'glossary')}
        chat = AIAgent(shared_agent_id=primary.id, inherit_project_settings=True, chat_id=chat_id, fallback_language=language,
                       custom_language=custom_language, language_profile=profile,
                       **locale, **inherited_settings(primary))
        db.session.add(chat)
        db.session.commit()
        flash('Чат подключён с настройками основного агента. Язык можно изменить в дополнительных настройках.', 'success')
        return redirect(url_for('assistant.edit', agent_id=chat.id, tab='settings'))
    except IntegrityError:
        fail(ValueError('Для этого чата ассистент уже назначен'))
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='chats'))


@assistant_bp.post('/<int:agent_id>/support')
def save_support(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    try:
        if agent.inherit_project_settings:
            raise ValueError('Шаблоны поддержки меняются у основного агента')
        if (request.form.get('agent_created_at') != agent.created_at.isoformat()
                or request.form.get('agent_revision') != str(agent.revision)):
            raise ValueError('Настройки изменились. Обновите страницу')
        if AIDecision.query.filter_by(agent_id=agent.id, state='RUNNING').first():
            raise ValueError('Дождитесь завершения текущего действия')
        enabled = request.form.get('support_router') == 'on'
        fields = SUPPORT_FIELDS
        form = {key: request.form[key] for key in fields if key in request.form}
        if agent.shared_agent_id:
            form['support_contact'] = db.session.get(AIAgent, agent.shared_agent_id).support_contact
        locale = locale_fields(agent, form, agent.fallback_language)
        updates = {key: locale[key] for key in fields} | {'support_router': enabled}
        if any(getattr(agent, key) != value for key, value in updates.items()):
            for key, value in updates.items():
                setattr(agent, key, value)
            sync_linked_chats(agent)
            agent.revision += 1
            AIDecision.query.filter_by(agent_id=agent.id).filter(AIDecision.state.in_(('READY', 'REVIEW'))).update(
                {'state': 'STALE', 'result': 'Настройки поддержки изменились. Нужен новый анализ'}, synchronize_session='fetch')
            db.session.commit()
        flash('Настройки поддержки сохранены', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='scenarios', _anchor='support'))


@assistant_bp.post('/<int:agent_id>/stop')
def stop(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    agent.mode, agent.revision = 'OFF', agent.revision + 1
    if agent.inherit_project_settings:
        agent.project_chat_paused = True
    sync_linked_chats(agent, stopping=True)
    db.session.commit()
    flash('Ассистент выключен. Уже отправленный запрос Telegram нельзя отменить.', 'warning')
    return redirect(url_for('assistant.edit', agent_id=agent.id))


@assistant_bp.post('/<int:agent_id>/inherit')
def inherit(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    primary = db.session.get(AIAgent, agent.shared_agent_id) if agent.shared_agent_id else None
    try:
        if primary is None or request.form.get('agent_revision') != str(agent.revision) or (
                request.form.get('agent_created_at') != agent.created_at.isoformat()):
            raise ValueError('Настройки изменились. Обновите страницу')
        if primary.channel_id and primary.channel_id == agent.chat_id:
            raise ValueError('Укажите у основного агента отдельный официальный канал')
        if AIDecision.query.filter_by(agent_id=agent.id, state='RUNNING').first():
            raise ValueError('Дождитесь завершения текущего действия')
        agent.inherit_project_settings, agent.project_chat_paused, agent.dialogue_override = True, False, False
        apply_linked_settings(primary, agent, refresh=True)
        db.session.commit()
        flash('Чат использует настройки основного агента', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='settings'))


@assistant_bp.post('/<int:agent_id>/check')
def check(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    try:
        manager = current_app.telegram_manager
        client = manager.clients.get(agent.account_id) if manager else None
        if not client or not manager.client_connected(client):
            raise ValueError('Аккаунт не подключён к Telegram')
        revision, account_id = agent.revision, agent.account_id
        rows = run(telegram_checks(client, agent.chat_id, agent.channel_id, agent.allow_delete, agent.allow_ban), timeout=25)
        db.session.expire_all()
        if agent.revision != revision or agent.account_id != account_id:
            raise ValueError('Настройки изменились во время проверки. Запустите проверку снова')
        saved = dict(session.get('assistant_checks', {}))
        saved[str(agent.id)] = dict(revision=revision, account_id=account_id, created_at=agent.created_at.isoformat(),
                                   at=datetime.utcnow().isoformat(), rows=rows)
        session['assistant_checks'] = dict(list(saved.items())[-3:])
        flash('Проверка Telegram завершена. Сообщения не отправлялись и не удалялись.', 'info')
    except Exception as exc:
        saved = dict(session.get('assistant_checks', {}))
        saved.pop(str(agent_id), None)
        session['assistant_checks'] = saved
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='diagnostics'))


def delete_assignment(agent_id, created_at=None):
    agent = db.session.get(AIAgent, agent_id)
    if not agent:
        raise ValueError('Назначение уже удалено')
    if created_at is not None and agent.created_at.isoformat() != created_at:
        raise ValueError('Назначение изменилось. Обновите страницу')
    if agent.mode != 'OFF':
        raise ValueError('Сначала выключите ассистента')
    if AIDecision.query.filter_by(agent_id=agent_id).filter(AIDecision.state.in_(('ANALYZING', 'RUNNING'))).first():
        raise ValueError('Дождитесь завершения текущего анализа или действия')
    if AIReplayRun.query.join(AIExample).filter(AIExample.agent_id == agent_id, AIReplayRun.state == 'RUNNING').first():
        raise ValueError('Дождитесь завершения тестового анализа')
    revision = agent.revision
    running_examples = db.session.query(AIExample.agent_id).filter_by(running=True)
    if not AIAgent.query.filter_by(id=agent_id, revision=revision, mode='OFF').filter(
            ~AIAgent.id.in_(running_examples)).update({'revision': revision}, synchronize_session='fetch'):
        raise ValueError('Назначение изменилось или выполняется тестовый анализ')
    if AIAgent.query.filter_by(shared_agent_id=agent_id).first():
        raise ValueError('У основного агента есть подключённые чаты. Управляйте ими в разделе «Чаты»')
    fact_ids = db.session.query(AIFact.id).filter_by(agent_id=agent_id)
    AIFactHistory.query.filter(AIFactHistory.fact_id.in_(fact_ids)).delete(synchronize_session='fetch')
    AIFact.query.filter_by(agent_id=agent_id).update({'related_id': None}, synchronize_session='fetch')
    AIReplayRun.query.filter(AIReplayRun.example_id.in_(db.session.query(AIExample.id).filter_by(agent_id=agent_id))).delete(synchronize_session='fetch')
    for model in (AIModerationRule, AIExample, AIDecision, AIMessage, AIUserContext, AIFact):
        model.query.filter_by(agent_id=agent_id).delete(synchronize_session='fetch')
    if not AIAgent.query.filter_by(id=agent_id, revision=revision, mode='OFF').delete(synchronize_session='fetch'):
        raise ValueError('Настройки изменились. Удаление отменено')
    db.session.commit()


@assistant_bp.post('/<int:agent_id>/delete')
def delete(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    try:
        if request.form.get('confirm_delete') != 'on':
            raise ValueError('Подтвердите удаление назначения и его данных')
        created_at = request.form.get('agent_created_at')
        if created_at != agent.created_at.isoformat():
            raise ValueError('Назначение изменилось. Обновите страницу')
        manager = current_app.telegram_manager
        if manager and manager.loop is not None:
            app = current_app._get_current_object()
            async def remove():
                async with manager.assistant().locks[agent_id]:
                    with app.app_context():
                        try:
                            delete_assignment(agent_id, created_at)
                        except Exception:
                            db.session.rollback()
                            raise
            run(remove())
        else:
            delete_assignment(agent_id, created_at)
        saved = dict(session.get('assistant_checks', {}))
        saved.pop(str(agent_id), None)
        session['assistant_checks'] = saved
        flash('Назначение ассистента удалено. Telegram-аккаунт и сообщения в чате сохранены.', 'success')
        return redirect(url_for('assistant.index'))
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id))


@assistant_bp.post('/decisions/<int:decision_id>')
def review(decision_id):
    decision = AIDecision.query.get_or_404(decision_id)
    agent_id = decision.agent_id
    action = request.form.get('action')
    try:
        created_at = request.form.get('decision_created_at')
        if created_at != decision.created_at.isoformat():
            raise ValueError('Решение изменилось. Обновите страницу')
        if action == 'dismiss':
            AIDecision.query.filter_by(id=decision.id).filter(AIDecision.state.in_(('REVIEW', 'OBSERVED', 'READY'))).update(
                {'state': 'DISMISSED', 'result': 'Отклонено модератором'}, synchronize_session='fetch')
            db.session.commit()
        elif action in ('REPLY', 'DELETE', 'BAN', 'DELETE_BAN'):
            if request.form.get('confirm') != 'on':
                raise ValueError('Подтвердите действие в Telegram')
            manager = current_app.telegram_manager
            if not manager:
                raise ValueError('Telegram не запущен')
            # Release the route's snapshot before the Telegram loop writes the decision.
            db.session.commit()
            state = run(manager.assistant().execute(decision.id, action, created_at=created_at), timeout=65)
            flash('Результат: ' + state, 'success' if state in ('SENT', 'DELETED', 'BANNED', 'DELETED_BANNED') else 'warning')
        else:
            raise ValueError('Неизвестное действие')
    except Exception as exc:
        fail(exc)
    category = request.form.get('category')
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='review',
                            category=category if category in REVIEW_ACTIONS else None,
                            page=request.form.get('page', type=int)))


@assistant_bp.post('/<int:agent_id>/site')
def site(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    if agent.inherit_project_settings:
        return redirect(url_for('assistant.edit', agent_id=agent.shared_agent_id, tab='knowledge'))
    try:
        if not agent.consent:
            raise ValueError('Разрешите передачу данных в OpenAI')
        url = request.form.get('url', '').strip()
        db.session.commit()
        # Capture the app outside the coroutine: Flask globals are thread-local.
        app = current_app._get_current_object()
        manager = current_app.telegram_manager
        if not manager:
            raise ValueError('Telegram не запущен')
        async def perform():
            async with manager.assistant().locks[agent_id]:
                with app.app_context():
                    return (await import_site(app, db.session.get(AIAgent, agent_id), url)).id
        run(perform(), timeout=65)
        flash('Страница разобрана. Проверьте запись перед подтверждением.', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='knowledge'))


@assistant_bp.post('/<int:agent_id>/channel')
def channel(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    if agent.inherit_project_settings:
        return redirect(url_for('assistant.edit', agent_id=agent.shared_agent_id, tab='knowledge'))
    app, manager = current_app._get_current_object(), current_app.telegram_manager
    try:
        if not manager or not agent.channel_id or not agent.consent:
            raise ValueError('Назначьте канал и разрешите передачу данных в OpenAI')
        channel_id, account_id = agent.channel_id, agent.account_id
        db.session.commit()
        async def perform():
            async with manager.assistant().locks[agent_id]:
                with app.app_context():
                    current = db.session.get(AIAgent, agent_id)
                    if current.account_id != account_id or current.channel_id != channel_id or not current.consent:
                        raise ValueError('Настройки изменились. Импорт отменён')
                    client = manager.clients.get(account_id)
                    if not client or not manager.client_connected(client):
                        raise ValueError('Аккаунт не подключён')
                    messages = await client.get_messages(int(channel_id), limit=3)
                    db.session.expire_all()
                    if current.account_id != account_id or current.channel_id != channel_id or not current.consent:
                        raise ValueError('Настройки изменились. Импорт отменён')
                    count = 0
                    for message in reversed(messages):
                        if message.raw_text:
                            await ingest(app, current, message.raw_text,
                                         'tg:' + str(message.id), telegram_source(channel_id, message.id), message.id)
                            count += 1
                    return count
        count = run(perform(), timeout=110)
        flash(f'Проверено постов: {count}. Подтвердите справочные записи.', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='knowledge'))


@assistant_bp.post('/<int:agent_id>/facts')
def manual_fact(agent_id):
    agent = AIAgent.query.get_or_404(agent_id)
    if agent.inherit_project_settings:
        return redirect(url_for('assistant.edit', agent_id=agent.shared_agent_id, tab='knowledge'))
    try:
        title, summary = request.form.get('title', '').strip(), request.form.get('summary', '').strip()
        url, status = request.form.get('source_url', '').strip(), request.form.get('status', '')
        code = request.form.get('code', '').strip()
        if not title or len(title) > 200 or not summary or len(summary) > 1500 or len(code) > 100 or len(url) > 500 or status not in STATUSES:
            raise ValueError('Проверьте название, справочный текст и статус')
        if not source_url_allowed(url, agent.channel_id):
            raise ValueError('Нужна ссылка на настроенный официальный канал или амхарскую версию сайта')
        approved = request.form.get('verified') == 'on'
        db.session.add(AIFact(agent_id=agent.id, source_key='manual:' + secrets.token_hex(16),
            source_url=url, title=redact(title, 200), summary=redact(summary), code=code, status=status,
            approved=approved, verified_at=datetime.utcnow() if approved else None))
        agent.knowledge_revision += 1
        db.session.commit()
        flash('Справочная запись сохранена', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent_id, tab='knowledge'))


@assistant_bp.post('/facts/<int:fact_id>')
def verify_fact(fact_id):
    fact = AIFact.query.get_or_404(fact_id)
    agent = AIAgent.query.get_or_404(fact.agent_id)
    try:
        action = request.form.get('action')
        if action not in ('approve', 'unapprove', 'save') or (action == 'approve' and (fact.deleted or request.form.get('verified') != 'on')):
            raise ValueError('Проверьте официальный источник и подтвердите запись')
        archive(fact)
        if action == 'save':
            title, summary, code = (request.form.get(key, '').strip() for key in ('title', 'summary', 'code'))
            status = request.form.get('status')
            if not title or len(title) > 200 or not summary or len(summary) > 1500 or len(code) > 100 or status not in STATUSES or fact.deleted:
                raise ValueError('Проверьте справочные поля')
            fact.title, fact.summary, fact.code, fact.status = redact(title, 200), redact(summary), code, status
            end = request.form.get('end_at', '').strip()
            fact.end_at = datetime.fromisoformat(end) if end else None
        fact.approved = action == 'approve' or (action == 'save' and request.form.get('verified') == 'on')
        old_related = fact.related_id
        related = request.form.get('related_id', str(old_related or '')).strip()
        new_related = int(related) if related else None
        if old_related and old_related != new_related:
            previous_parent = db.session.get(AIFact, old_related)
            if previous_parent:
                archive(previous_parent)
                previous_parent.approved, previous_parent.verified_at = False, None
                previous_parent.revision += 1
        fact.related_id = new_related
        if related:
            parent = db.session.get(AIFact, new_related)
            if not parent or parent.id == fact.id or parent.agent_id != agent.id or parent.related_id or parent.deleted or fact.status not in ('FINISHED', 'EXPIRED'):
                raise ValueError('Для связывания выберите исходную запись и подтверждённый статус FINISHED или EXPIRED')
            fact.related_id = parent.id
            archive(parent)
            parent.status, parent.approved = fact.status, fact.approved
            parent.verified_at = datetime.utcnow() if fact.approved else None
            parent.revision += 1
        fact.verified_at = datetime.utcnow() if fact.approved else None
        fact.revision += 1
        agent.knowledge_revision += 1
        db.session.commit()
        flash('Подтверждение обновлено', 'success')
    except Exception as exc:
        fail(exc)
    return redirect(url_for('assistant.edit', agent_id=agent.id, tab='knowledge'))
