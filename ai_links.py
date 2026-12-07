import re
from urllib.parse import urlsplit

from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl


TELEGRAM_HOSTS = frozenset(('t.me', 'telegram.me', 'telegram.dog'))
HANDLE = re.compile(r'[a-z0-9_]{1,32}', re.I | re.ASCII)
HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', re.ASCII)
LINK = re.compile(r'(?<![\w@./])(?:[a-z][a-z0-9+.-]*://|www\.|(?:t\.me|telegram\.me|telegram\.dog)/)[^\s<>\"\']+', re.I | re.ASCII)
TELEBIRR_RECEIPT_HOST = 'transactioninfo.ethiotelecom.et'
TELEBIRR_RECEIPT_PATH = re.compile(r'/receipt/([A-Z0-9]{8,20})/?', re.I | re.ASCII)


def embedded_links(message):
    values = [entity.url for entity in getattr(message, 'entities', None) or []
              if isinstance(entity, MessageEntityTextUrl)]
    for row in getattr(getattr(message, 'reply_markup', None), 'rows', None) or []:
        values.extend(url for button in row.buttons if isinstance((url := getattr(button, 'url', None)), str))
    return values


def message_links(message):
    text = getattr(message, 'raw_text', None) or getattr(message, 'text', '') or ''
    values = embedded_links(message)
    entities = getattr(message, 'get_entities_text', None)
    if callable(entities):
        values.extend(value for _, value in entities(MessageEntityUrl))
    values.extend(match.group().rstrip('.,!?;:)]}') for match in LINK.finditer(text))
    return dict.fromkeys(url for url in values if url)


def hostname(value):
    domain = value.rstrip('.').encode('idna').decode('ascii').casefold()
    if len(domain) > 253 or not HOST.fullmatch(domain):
        raise ValueError('Неверный домен')
    return domain


def target(value):
    if any(char in value for char in ('\\', '\r', '\n', '\t')):
        raise ValueError('Неверный адрес')
    address = urlsplit(value if '://' in value else 'https://' + value)
    if address.scheme not in ('http', 'https') or address.username is not None or address.password is not None:
        raise ValueError('Недопустимый адрес')
    if address.port not in (None, 443 if address.scheme == 'https' else 80):
        raise ValueError('Нестандартный порт')
    return hostname(address.hostname or ''), address.path.strip('/'), bool(address.query or address.fragment)


def telegram_channel(path):
    parts = path.casefold().split('/')
    if parts[0] == 's':
        parts = parts[1:]
    if not parts:
        return ''
    if parts[0] == 'c':
        return '/'.join(parts[:2]) if len(parts) >= 2 and parts[1].isascii() and parts[1].isdecimal() else ''
    if (not HANDLE.fullmatch(parts[0])
            or parts[0] in {'joinchat', 'share', 'addstickers', 'addemoji', 'proxy', 'socks', 'login'}):
        return ''
    return parts[0]


def normalize_allowlist(text):
    items = []
    for line in text.splitlines():
        value = line.strip()
        if not value:
            continue
        try:
            wildcard = value.startswith('*.')
            domain, path, suffix = target(value[2:] if wildcard else value)
            if domain in TELEGRAM_HOSTS:
                channel = telegram_channel(path)
                if wildcard or suffix or not channel or path.casefold() != channel:
                    raise ValueError
                entry = f't.me/{channel}'
            else:
                if path or suffix:
                    raise ValueError
                entry = ('*.' if wildcard else '') + domain
        except (ValueError, UnicodeError) as exc:
            raise ValueError('Укажите по одному домену или каналу t.me на строку, без параметров ссылки') from exc
        items.append(entry)
    if len(items) > 100 or len(text) > 5000:
        raise ValueError('Белый список: до 100 адресов и 5000 символов')
    return '\n'.join(dict.fromkeys(items))


def link_allowed(url, allowed):
    try:
        domain, path, _ = target(url)
    except (ValueError, UnicodeError):
        return False
    if domain in TELEGRAM_HOSTS:
        return 't.me/' + telegram_channel(path) in allowed
    return domain in allowed or any(entry.startswith('*.') and domain.endswith(entry[1:]) for entry in allowed)


def payment_receipt_reference(url):
    try:
        if not url.lower().startswith('https://'):
            return None
        domain, _, suffix = target(url)
        if domain != TELEBIRR_RECEIPT_HOST or suffix:
            return None
        match = TELEBIRR_RECEIPT_PATH.fullmatch(urlsplit(url).path)
        return match.group(1) if match else None
    except (ValueError, UnicodeError):
        return None


def has_payment_receipt_link(message):
    return any(payment_receipt_reference(url) for url in message_links(message))


def redact_payment_receipt_links(message, text):
    references = set()
    for url in message_links(message):
        reference = payment_receipt_reference(url)
        if reference:
            references.add(reference)
            text = text.replace(url, '[PRIVATE]')
    for reference in references:
        text = re.sub(rf'(?<!\w){re.escape(reference)}(?!\w)', '[PRIVATE]', text, flags=re.I)
    return text


def has_blocked_link(agent, message):
    if not agent.block_external_links:
        return False
    allowed = set((agent.allowed_links or '').splitlines())
    return any(not payment_receipt_reference(url) and not link_allowed(url, allowed) for url in message_links(message))
