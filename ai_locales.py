from collections import Counter
import re
from unicodedata import combining, name, normalize
from urllib.parse import urlsplit


LANGUAGE_LABELS = {
    'AMHARIC': 'Амхарский', 'AMHARIC_LATIN': 'Амхарский латиницей', 'OROMO': 'Оромо',
    'ENGLISH': 'Английский', 'RUSSIAN': 'Русский', 'UKRAINIAN': 'Украинский',
    'SPANISH': 'Испанский', 'PORTUGUESE': 'Португальский', 'FRENCH': 'Французский',
    'ARABIC': 'Арабский', 'HINDI': 'Хинди', 'BENGALI': 'Бенгальский', 'CHINESE': 'Китайский', 'TURKISH': 'Турецкий',
    'INDONESIAN': 'Индонезийский', 'VIETNAMESE': 'Вьетнамский', 'THAI': 'Тайский',
    'JAPANESE': 'Японский', 'KOREAN': 'Корейский', 'CUSTOM': 'Другой язык',
}
NOTICE_LANGUAGES = {'AMHARIC', 'AMHARIC_LATIN', 'OROMO', 'ENGLISH', 'RUSSIAN'}
NON_LANGUAGE_TEXT = re.compile(r'\[PRIVATE(?: MESSAGE)?\]|(?:https?://|www\.|t\.me/)\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\w)[@#][\w-]+', re.I)
VIETNAMESE_MARKED_WORD = re.compile(r'\b\w*[ơưấầẩẫậắằẳẵặếềểễệốồổỗộớờởỡợứừửữựỉủảỹịụọạ]\w*\b')
VIETNAMESE_PHRASE = re.compile(
    r'\b(?:xin chao|chao ban|cho hoi|cam on ban|khong nhan|tai khoan|nap tien|rut tien|ma khuyen mai|giup minh|'
    r'vui long|ho tro|bao lau|dung vay)\b')
SCRIPT_LANGUAGES = {'ETHIOPIC': 'AMHARIC', 'CYRILLIC': 'RUSSIAN', 'ARABIC': 'ARABIC',
                    'BENGALI': 'BENGALI', 'DEVANAGARI': 'HINDI', 'CJK': 'CHINESE',
                    'JAPANESE': 'JAPANESE', 'HANGUL': 'KOREAN', 'THAI': 'THAI'}
LANGUAGE_SCRIPTS = {language: script for script, language in SCRIPT_LANGUAGES.items()} | {
    'UKRAINIAN': 'CYRILLIC',
    **dict.fromkeys(('AMHARIC_LATIN', 'OROMO', 'ENGLISH', 'SPANISH', 'PORTUGUESE',
                     'FRENCH', 'TURKISH', 'INDONESIAN', 'VIETNAMESE'), 'LATIN'),
}


def language_text(text):
    return normalize('NFC', NON_LANGUAGE_TEXT.sub(' ', str(text or ''))).strip()


def has_language_hint(text):
    return any(char.isalpha() for char in language_text(text))


def primary_script(text):
    counts = Counter(name(char, '').partition(' ')[0] for char in language_text(text) if char.isalpha())
    kana = counts.pop('HIRAGANA', 0) + counts.pop('KATAKANA', 0)
    if kana:
        counts['JAPANESE'] = kana + counts.pop('CJK', 0)
    return counts.most_common(1)[0][0] if counts else None


def distinctive_language(text, script):
    prose = language_text(text).casefold()
    if script == 'CYRILLIC':
        if any(letter in prose for letter in 'іїєґ'):
            return 'UKRAINIAN'
        if any(letter in prose for letter in 'ъыэё'):
            return 'RUSSIAN'
    if script == 'LATIN':
        if len(VIETNAMESE_MARKED_WORD.findall(prose)) >= 2:
            return 'VIETNAMESE'
        without_tones = ''.join(char for char in normalize('NFD', prose.replace('đ', 'd')) if not combining(char))
        if VIETNAMESE_PHRASE.search(' '.join(re.findall(r'[a-z]+', without_tones))):
            return 'VIETNAMESE'
    return None


def matches_language_script(text, language):
    script = primary_script(text)
    expected = LANGUAGE_SCRIPTS.get(language)
    if expected is None or script is None:
        return True
    if script != expected:
        return False
    return distinctive_language(text, script) in (None, language)


def resolve_message_language(text, detected, preferred, *, has_image=False):
    if not has_language_hint(text) and (has_image or detected in ('UNKNOWN', 'MIXED')):
        return preferred
    script = primary_script(text)
    distinctive = distinctive_language(text, script)
    if distinctive:
        return distinctive
    if detected in LANGUAGE_LABELS and matches_language_script(text, detected):
        return detected
    return SCRIPT_LANGUAGES.get(script, 'UNKNOWN')


def parse_glossary(text):
    if len(text) > 4000:
        raise ValueError('Словарь: максимум 4000 символов')
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        term, separator, meaning = line.partition('=')
        term, meaning = term.strip(), meaning.strip()
        if not separator or not term or not meaning or len(term) > 80 or len(meaning) > 200:
            raise ValueError('Словарь: одна строка «выражение = значение», до 80 / 200 символов')
        result[term] = meaning
    if len(result) > 30:
        raise ValueError('Словарь: максимум 30 выражений')
    return result


def valid_contact(value):
    if not value:
        return True
    if re.fullmatch(r'[A-Za-z0-9.+_-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', value):
        return True
    parsed = urlsplit(value)
    return bool(parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password
                and not re.search(r'\s|[<>]', value))


def locale_payload(agent):
    return dict(language_profile=agent.language_profile, custom_language=agent.custom_language,
                language_instructions=agent.language_instructions, glossary=parse_glossary(agent.glossary or ''))


def custom_notice(agent, language, field):
    from models import project_settings_owner
    agent = project_settings_owner(agent)
    if agent and language == agent.fallback_language:
        return getattr(agent, field, '') or ''
    return ''
