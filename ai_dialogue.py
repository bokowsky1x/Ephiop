from datetime import datetime, timedelta
import asyncio
import re
import time

from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.types import (MessageEntityBlockquote, MessageEntityCode, MessageEntityEmail, MessageEntityMentionName,
                               MessageEntityPre, MessageEntityTextUrl, MessageEntityUrl)

from ai_links import LINK
from models import AIMessage


SOCIAL_INTENTS = frozenset(('GREETING', 'CASUAL_CHAT', 'FOOTBALL_DISCUSSION'))
LOSS_INTENT = 'GAMBLING_LOSS_DISCUSSION'
LOSS_REPLIES = {
    'RUSSIAN': (
        'Понимаю, что проигрыш может расстроить. В азартных играх возможны и выигрыш, и проигрыш. '
        'Рассчитывать на казино как на источник дохода нельзя. Если хочется отыграться, лучше сделать паузу.'
    ),
    'ENGLISH': (
        'Losing can be frustrating. Gambling can lead to both wins and losses and is not a reliable source of income. '
        'If you feel like chasing a loss, consider taking a break.'
    ),
}
DIALOGUE_PAUSE_SECONDS = 5
DIRECT_TURN = (
    r'(?:привет|здравствуй(?:те)?|ты|вы|что|как|где|когда|почему|можно|скажи|ответь|помоги|'
    r'расскажи|объясни|нарисуй|сгенерируй|hello|hi|hey|can|could|how|what|tell|draw|/image|/картинка)(?!\w)'
)
NON_ADDRESS_ENTITIES = (MessageEntityBlockquote, MessageEntityCode, MessageEntityEmail,
                        MessageEntityPre, MessageEntityTextUrl, MessageEntityUrl)


def username_pattern(username):
    return re.compile(rf'(?<![\w@])@{re.escape(username)}(?!\w)', re.IGNORECASE) if username else None


async def current_username(client, text):
    if '@' not in text or not callable(getattr(client, 'get_me', None)):
        return ''
    now = time.monotonic()
    cached = getattr(client, '_ephiop_username', None)
    if cached and cached[1] > now:
        return cached[0]
    try:
        profile = await asyncio.wait_for(client.get_me(), 4)
        username = getattr(profile, 'username', None) or ''
    except Exception:
        username = ''
    client._ephiop_username = username, now + (300 if username else 60)
    return username


def address_prefix(alias):
    if not alias:
        return None
    return re.compile(rf'^\s*(?:(?:привет|здравствуйте|hello|hi|hey)[\s,!،]+)?'
                      rf'{re.escape(alias)}(?:\s*[,!:?…،؟፣፡፧]|\s*$|\s+(?={DIRECT_TURN}))',
                      re.IGNORECASE)


def is_address_ping(agent, text, username=''):
    address = text.strip(' \r\n\t,.!?…:;؟፧').casefold()
    alias = (agent.dialogue_alias or '').casefold()
    return bool(address and ((alias and address == alias) or (username and address == '@' + username.casefold())))


def ping_result(language):
    responses = {
        'RUSSIAN': 'Я на связи! Что обсудим?',
        'AMHARIC': 'እዚህ ነኝ! ምን ልርዳዎት?',
        'AMHARIC_LATIN': 'Ezih negn! Min lirdawot?',
        'OROMO': 'As jira! Maal isin gargaaruu danda’a?',
    }
    return dict(language=language, intent='CASUAL_CHAT', classification='SAFE', confidence=1.0, action='REPLY',
                reply=responses.get(language, "I'm here! What can I help with?"),
                reason='Обращение по имени или @username', fact_ids=[], rule_ids=[])


def is_addressed(agent, message, text, reply, username='', account_user_id=None):
    if not agent.dialogue_enabled or getattr(message, 'fwd_from', None):
        return False
    if reply and reply['is_ai']:
        return True
    entities = getattr(message, 'entities', None) or ()
    visible = add_surrogate(text)
    for entity in entities:
        if isinstance(entity, NON_ADDRESS_ENTITIES):
            end = entity.offset + entity.length
            visible = visible[:entity.offset] + '\0' * entity.length + visible[end:]
    if account_user_id and any(
            isinstance(entity, MessageEntityMentionName) and entity.user_id == account_user_id
            and '\0' not in visible[entity.offset:entity.offset + entity.length]
            for entity in entities):
        return True
    text = LINK.sub('\0', del_surrogate(visible))
    handle = username_pattern(username)
    alias = address_prefix(agent.dialogue_alias)
    return bool(is_address_ping(agent, text, username) or (handle and handle.search(text)) or (alias and alias.match(text)))


def dialogue_history(agent_id, user_id, before_message_id):
    if not user_id:
        return []
    rows = AIMessage.query.filter_by(agent_id=agent_id, user_id=user_id).filter(
        AIMessage.message_id < before_message_id,
        AIMessage.created_at >= datetime.utcnow() - timedelta(minutes=20),
        AIMessage.text.not_in(('', '[PRIVATE MESSAGE]')),
    ).order_by(AIMessage.message_id.desc()).limit(8).all()
    return [dict(role='assistant' if row.is_ai else 'user', text=row.text[:1000]) for row in reversed(rows)]


def dialogue_payload(agent, addressed, history=()):
    addressed = bool(getattr(agent, 'dialogue_enabled', False) and addressed)
    return dict(addressed_to_agent=addressed,
                community_replies=agent.community_replies,
                loss_replies=agent.loss_replies,
                receipt_recheck=agent.receipt_recheck and agent.support_router,
                dialogue_name=getattr(agent, 'dialogue_alias', '') if addressed else '',
                dialogue_persona=agent.dialogue_persona if addressed else '',
                dialogue_history=list(history) if addressed else [])


def is_social_dialogue(agent, decision):
    return (getattr(agent, 'dialogue_enabled', False) and getattr(decision, 'addressed_to_agent', False)
            and decision.intent in SOCIAL_INTENTS and decision.classification == 'SAFE' and decision.action == 'REPLY')


def allows_social_reply(intent, *, addressed, greetings, has_reply):
    return addressed or (intent == 'GREETING' and greetings and not has_reply)
