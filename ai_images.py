from base64 import b64decode
from datetime import datetime, timedelta
from io import BytesIO
import re

from openai import AsyncOpenAI
from sqlalchemy.exc import IntegrityError

from ai_dialogue import address_prefix, username_pattern
from ai_engine import AnalysisError, normalize_image, redact
from models import AIImageQuota, db


IMAGE_COMMAND = re.compile(r'(?:/картинка|/image|нарисуй|draw|generate an image)\s+(.+)', re.I | re.S)
IMAGE_QUOTA = timedelta(hours=24)


def image_prompt(text, alias, username):
    text = text.strip()
    prefix = address_prefix(alias)
    if prefix:
        text = prefix.sub('', text, count=1).lstrip()
    mention = username_pattern(username)
    if mention:
        text = mention.sub('', text, count=1).lstrip(' ,:;–—')
    match = IMAGE_COMMAND.fullmatch(text)
    if not match:
        return None
    prompt = match.group(1).strip()
    return prompt if prompt and '[PRIVATE]' not in prompt and redact(prompt, 400) == prompt else None


def image_notice(language, busy):
    messages = {
        'RUSSIAN': ('Генератор занят. Попробуй чуть позже.', 'Можно запросить одну картинку за 24 часа.'),
        'AMHARIC': ('ምስል መፍጠሪያው ሥራ ላይ ነው። ትንሽ ቆይተው ይሞክሩ።', 'በ24 ሰዓት ውስጥ አንድ ምስል ብቻ መጠየቅ ይችላሉ።'),
        'ENGLISH': ('Image generation is busy. Try again shortly.', 'You can request one image every 24 hours.'),
    }
    return messages.get(language, messages['ENGLISH'])[0 if busy else 1]


def reserve_image(user_id):
    now = datetime.utcnow()
    renewed = AIImageQuota.query.filter_by(user_id=user_id).filter(
        AIImageQuota.requested_at <= now - IMAGE_QUOTA,
    ).update({'requested_at': now}, synchronize_session=False)
    if renewed:
        return True
    try:
        with db.session.begin_nested():
            db.session.add(AIImageQuota(user_id=user_id, requested_at=now))
            db.session.flush()
    except IntegrityError:
        return False
    return True


async def generate_picture(app, prompt):
    async with AsyncOpenAI(api_key=app.config['OPENAI_API_KEY'], timeout=120, max_retries=0) as client:
        result = await client.images.generate(
            model=app.config['OPENAI_IMAGE_MODEL'], prompt=prompt,
            n=1, size='1024x1024', quality='low', output_format='jpeg',
        )
    encoded = result.data[0].b64_json if result.data else None
    if not encoded or len(encoded) > 14 * 1024 * 1024:
        raise AnalysisError('OpenAI не вернул допустимое изображение')
    file = BytesIO(normalize_image(b64decode(encoded, validate=True)))
    file.name = 'image.jpg'
    return file
