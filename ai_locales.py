from collections import Counter
import re
from unicodedata import name
from urllib.parse import urlsplit


LANGUAGE_LABELS = {
    'AMHARIC': 'Амхарский', 'AMHARIC_LATIN': 'Амхарский латиницей', 'OROMO': 'Оромо',
    'ENGLISH': 'Английский', 'RUSSIAN': 'Русский', 'UKRAINIAN': 'Украинский',
    'SPANISH': 'Испанский', 'PORTUGUESE': 'Португальский', 'FRENCH': 'Французский',
    'ARABIC': 'Арабский', 'HINDI': 'Хинди', 'BENGALI': 'Бенгальский', 'CHINESE': 'Китайский', 'TURKISH': 'Турецкий',
    'INDONESIAN': 'Индонезийский', 'CUSTOM': 'Другой язык',
}
NOTICE_LANGUAGES = {'AMHARIC', 'AMHARIC_LATIN', 'OROMO', 'ENGLISH', 'RUSSIAN'}
NON_LANGUAGE_TEXT = re.compile(r'\[PRIVATE\]|(?:https?://|www\.|t\.me/)\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\w)[@#][\w-]+', re.I)
SCRIPT_LANGUAGES = {'ETHIOPIC': 'AMHARIC', 'CYRILLIC': 'RUSSIAN', 'ARABIC': 'ARABIC',
                    'BENGALI': 'BENGALI', 'DEVANAGARI': 'HINDI', 'CJK': 'CHINESE'}
LANGUAGE_SCRIPTS = {language: script for script, language in SCRIPT_LANGUAGES.items()} | {
    'UKRAINIAN': 'CYRILLIC',
    **dict.fromkeys(('AMHARIC_LATIN', 'OROMO', 'ENGLISH', 'SPANISH', 'PORTUGUESE',
                     'FRENCH', 'TURKISH', 'INDONESIAN'), 'LATIN'),
}


def has_language_hint(text):
    return any(char.isalpha() for char in NON_LANGUAGE_TEXT.sub('', str(text or '')))


def primary_script(text):
    prose = NON_LANGUAGE_TEXT.sub('', text)
    counts = Counter(name(char, '').partition(' ')[0] for char in prose if char.isalpha())
    return counts.most_common(1)[0][0] if counts else None


def matches_language_script(text, language):
    expected = LANGUAGE_SCRIPTS.get(language)
    return expected is None or primary_script(text) in (expected, None)


def resolve_message_language(text, detected, preferred, *, has_image=False):
    if not has_language_hint(text) and (has_image or detected in ('UNKNOWN', 'MIXED')):
        return preferred
    if detected not in ('UNKNOWN', 'MIXED'):
        return detected
    script = primary_script(text)
    if script == 'CYRILLIC' and any(letter in text.casefold() for letter in 'іїєґ'):
        return 'UKRAINIAN'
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
