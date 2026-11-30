from datetime import datetime, timedelta
import asyncio
import re
import time

from models import AIMessage


SOCIAL_INTENTS = frozenset(('GREETING', 'CASUAL_CHAT', 'FOOTBALL_DISCUSSION'))
DIALOGUE_PAUSE_SECONDS = 5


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
    return re.compile(rf'^\s*{re.escape(alias)}\s*(?:[,!:?…]|$)', re.IGNORECASE) if alias else None


def is_addressed(agent, message, text, reply, username=''):
    if not agent.dialogue_enabled:
        return False
    if getattr(message, 'mentioned', False) or (reply and reply['is_ai']):
        return True
    handle = username_pattern(username)
    alias = address_prefix(agent.dialogue_alias)
    return bool((handle and handle.search(text)) or (alias and alias.match(text)))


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
                dialogue_persona=agent.dialogue_persona if addressed else '',
                dialogue_history=list(history) if addressed else [])


def is_social_dialogue(agent, decision):
    return (getattr(agent, 'dialogue_enabled', False) and getattr(decision, 'addressed_to_agent', False)
            and decision.intent in SOCIAL_INTENTS and decision.classification == 'SAFE' and decision.action == 'REPLY')
