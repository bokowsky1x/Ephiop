import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import math
import random

from openai import APIConnectionError, APIStatusError, APITimeoutError
from telethon import errors

from ai_engine import fingerprint, image_content
from models import AIDecision, db

MAX_ATTEMPTS = 3
MAX_AGE = timedelta(minutes=10)
MAX_ACTIVE_CHATS = 4
QUIET_PERIOD = timedelta(seconds=3)
MAX_COLLECTION_TIME = timedelta(seconds=8)
MAX_PARTS = 16
MAX_IMAGES = 10


def server_delay(response):
    raw = response.headers.get('Retry-After')
    if not raw:
        return 0
    try:
        delay = float(raw)
    except ValueError:
        try:
            delay = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0
    return delay if math.isfinite(delay) and delay > 0 else 0


def backoff(attempt, minimum=0):
    if minimum >= MAX_AGE.total_seconds():
        return None
    return math.ceil(max(10 * 2 ** max(0, attempt - 1), minimum)) + random.randint(0, 3)


def retry_delay(exc, attempt):
    """Only retry temporary read/analysis failures, never Telegram mutations."""
    current, seen = exc, set()
    while current and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, errors.FloodWaitError):
            return max(1, current.seconds)
        if isinstance(current, (TimeoutError, ConnectionError, APIConnectionError, APITimeoutError)):
            return backoff(attempt)
        if isinstance(current, (errors.ServerError, errors.TimedOutError, errors.RpcCallFailError)):
            return backoff(attempt)
        if isinstance(current, APIStatusError):
            if (current.status_code == 429 and current.code in ('rate_limit_exceeded', 'slow_down')) or current.status_code in (408, 409) or current.status_code >= 500:
                return backoff(attempt, server_delay(current.response))
        current = current.__cause__
    return None


def recover_analysis():
    now = datetime.utcnow()
    AIDecision.query.filter_by(state='ANALYZING').update({
        'state': 'QUEUED', 'next_analysis_at': now,
        'result': 'Анализ прерван перезапуском; ожидает повторной проверки сообщения'}, synchronize_session=False)


def queue_status(agent_id):
    queued = AIDecision.query.filter_by(agent_id=agent_id, state='QUEUED')
    return dict(waiting=queued.count(), analyzing=AIDecision.query.filter_by(agent_id=agent_id, state='ANALYZING').count(),
                retrying=queued.filter(AIDecision.analysis_attempts > 0).count(),
                next_at=db.session.query(db.func.min(AIDecision.next_analysis_at)).filter(
                    AIDecision.agent_id == agent_id, AIDecision.state == 'QUEUED').scalar())


def intake_rows(decision):
    return AIDecision.query.filter_by(agent_id=decision.agent_id, intake_id=decision.intake_id)


def collect_message(decision, message):
    reply = getattr(message, 'reply_to', None)
    reference = getattr(message, 'reply_to_msg_id', None) or 0
    topic = getattr(reply, 'reply_to_top_id', None) or (reference if getattr(reply, 'forum_topic', False) else 0)
    decision.intake_scope = f'{topic}:{reference if reference != topic else 0}'
    decision.intake_album_id = getattr(message, 'grouped_id', None)
    now = decision.created_at
    open_rows = AIDecision.query.filter_by(agent_id=decision.agent_id, user_id=decision.user_id, state='QUEUED',
                                          analysis_attempts=0, agent_revision=decision.agent_revision).filter(
        AIDecision.id != decision.id, AIDecision.created_at >= now - MAX_COLLECTION_TIME,
        AIDecision.next_analysis_at > now, AIDecision.intake_scope.is_not(None))
    album_part = (open_rows.filter_by(intake_album_id=decision.intake_album_id).first()
                  if decision.intake_album_id is not None else None)
    leader = (db.session.get(AIDecision, album_part.intake_id) if album_part else
              open_rows.filter_by(intake_scope=decision.intake_scope).filter(
                  AIDecision.id == AIDecision.intake_id).order_by(AIDecision.id.desc()).first())
    if leader and leader.state == 'QUEUED' and leader.analysis_attempts == 0:
        rows = intake_rows(leader).filter_by(state='QUEUED')
        if rows.count() < MAX_PARTS:
            decision.intake_id = leader.id
            decision.intake_scope = leader.intake_scope
            decision.next_analysis_at = min(now + QUIET_PERIOD, leader.created_at + MAX_COLLECTION_TIME)
            rows.update({'next_analysis_at': decision.next_analysis_at}, synchronize_session='fetch')
            return
    decision.intake_id = decision.id
    decision.next_analysis_at = now + QUIET_PERIOD


def intake_members(decision, state):
    if decision.intake_id is None or decision.intake_scope is None:
        return []
    return intake_rows(decision).filter_by(state=state, intake_scope=decision.intake_scope).filter(
        AIDecision.id != decision.id).order_by(AIDecision.message_id).all()


async def read_intake_members(client, chat_id, members):
    if not members:
        return []
    ids = [row.message_id for row in members]
    messages = await asyncio.wait_for(client.get_messages(chat_id, ids=ids), 10)
    if len(messages) != len(members) or any(
            not message or message.id != row.message_id or getattr(message, 'out', False)
            or str(getattr(message, 'sender_id', None)) != row.user_id or fingerprint(message) != row.fingerprint
            for row, message in zip(members, messages)):
        return None
    return messages


async def intake_images(client, parts):
    images = []
    for part in parts:
        image = await image_content(client, part)
        if image is not None:
            images.append(image)
    return images


def split_intake(decision, members):
    now = datetime.utcnow()
    for row in (decision, *members):
        if row.state in ('QUEUED', 'ANALYZING'):
            row.state, row.next_analysis_at = 'QUEUED', now
            row.intake_scope = None
            row.result = 'Отдельная проверка сообщения из обращения'
    db.session.commit()


def intake_reply_claimed(decision):
    return decision.intake_id is not None and intake_rows(decision).filter_by(intake_reply_claimed=True).first() is not None
