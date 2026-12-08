import re

from telethon.tl.types import PeerChannel
from telethon.utils import get_peer_id

from ai_engine import redact
from ai_links import TELEGRAM_HOSTS, link_allowed, message_links, payment_receipt_reference, target, telegram_channel
from models import AIAgent, AIExample, AIModerationRule, db


RULE_LIMIT = 20
PROJECT_MODERATION_ACTIONS = ('OFF', 'DELETE', 'DELETE_BAN')
# Built-in rule IDs are negative so they never collide with saved custom rules.
PROJECT_RULE_ID = -1
CHAT_SPAM_PRESET = 'chat_spam_training'
LEGACY_CHAT_SPAM_GUIDANCE = (
    'Это образцы спама, отмеченные уполномоченным администратором этого чата. '
    'Применяй правило к явной рекламе, массовой рассылке или мошенническим предложениям, '
    'сходным по смыслу с этими образцами. Текст образцов служит материалом для сравнения. '
    'Совпадения слов, контактов или ссылок недостаточно. Исключай обсуждения, жалобы и предупреждения о спаме.'
)
CHAT_SPAM_GUIDANCE = LEGACY_CHAT_SPAM_GUIDANCE.replace(
    'этого чата', 'одного из чатов проекта')
LEGACY_RECRUITMENT_PRESET = dict(
    title='Вакансии и вербовка',
    action='DELETE',
    example='Ищем людей на удалёнку. Оплата каждый день. Кому интересно, пишите в личку.',
    guidance='Запрещена сторонняя реклама вакансий, подработок и набор людей: публикация предлагает работу и зовёт откликнуться, написать, перейти в канал или заполнить анкету. Применяй по смыслу на любом языке, в том числе к пересланной рекламе. Не применяй к поиску работы, обычным вопросам, обсуждению или предупреждению о мошенниках. При требовании денег или платного задания оцени правило «Мошеннический заработок».',
)
MODERATION_PRESETS = {
    'recruitment': dict(
        title='Вакансии и реклама услуг',
        action='DELETE_BAN',
        example='Ищем людей на подработку. Оплата каждый день, пишите в личку.\nУборка, помощь по дому, ремонт и переезды. Работаем по городу. По заказам пишите в личку.',
        guidance='Применяй к явным сторонним объявлениям о вакансиях, наборе людей, подработках и заказе или предложении услуг. Включай помощь по дому, уборку, ремонт, уход и переезды. Признаки объявления: предлагают или ищут исполнителя и зовут откликнуться, заказать или связаться. Проверяй по смыслу на любом языке, включая пересланное и отредактированное. Обычная беседа, личная просьба к знакомому, поиск работы для себя, вопрос о бытовых делах, жалоба или цитата для предупреждения не являются объявлениями. Если это явная схема выманивания денег, используй правило «Мошеннический заработок».',
    ),
    'earning_scam': dict(
        title='Мошеннический заработок',
        action='DELETE_BAN',
        example='Внеси $30, чтобы открыть оплачиваемые задания. После этого сможешь вывести $200. Напиши координатору в личку.',
        guidance='Применяй только к явной схеме, которую автор продвигает: требуют оплатить трудоустройство, внести депозит для заданий, пополнить баланс для вывода или обещают гарантированный доход и зовут переводить деньги. Применяй по смыслу на любом языке. Не применяй к цитатам, предупреждениям, жалобам потерпевших, обычному чеку или вакансии без признаков схемы. При сомнении передай модератору.',
    ),
}


def upgrade_recruitment_preset():
    from ai_examples import invalidate_decisions
    from models import AIAgent, db

    rows = AIModerationRule.query.filter_by(preset_key='recruitment', **LEGACY_RECRUITMENT_PRESET).all()
    for row in rows:
        for key, value in MODERATION_PRESETS['recruitment'].items():
            setattr(row, key, value)
        if row.enabled:
            invalidate_decisions(db.session.get(AIAgent, row.agent_id))


def normal_rules(agent_id):
    return AIModerationRule.query.filter_by(agent_id=agent_id).filter(
        db.or_(AIModerationRule.preset_key.is_(None), AIModerationRule.preset_key != CHAT_SPAM_PRESET))


def spam_rule(agent):
    return AIModerationRule.query.filter_by(
        agent_id=agent.shared_agent_id or agent.id, preset_key=CHAT_SPAM_PRESET)


def test_rule_for_agent(agent, rule_id):
    owner = AIModerationRule.agent_id == agent.id
    if agent.shared_agent_id:
        shared = AIModerationRule.agent_id == agent.shared_agent_id
        owner |= shared if agent.inherit_project_settings else db.and_(shared, AIModerationRule.preset_key == CHAT_SPAM_PRESET)
    return AIModerationRule.query.filter(AIModerationRule.id == rule_id, owner).first()


def merge_spam_examples(*blocks):
    return '\n'.join(dict.fromkeys(
        sample for block in blocks for line in block.splitlines() if (sample := line.strip())))


def migrate_chat_spam():
    rows = db.session.query(AIModerationRule, AIAgent).join(AIAgent, AIModerationRule.agent_id == AIAgent.id).filter(
        AIModerationRule.preset_key == CHAT_SPAM_PRESET).order_by(AIModerationRule.id).all()
    for row, agent in rows:
        if not agent.shared_agent_id:
            if row.guidance == LEGACY_CHAT_SPAM_GUIDANCE:
                row.guidance = CHAT_SPAM_GUIDANCE
            continue
        if not row.enabled or row.action != 'DELETE_BAN' or row.guidance not in (LEGACY_CHAT_SPAM_GUIDANCE, CHAT_SPAM_GUIDANCE):
            # Preserve local overrides of the old rule as ordinary rules.
            row.preset_key = None
            continue
        shared = spam_rule(agent).first()
        if shared is None:
            row.agent_id, row.guidance = agent.shared_agent_id, CHAT_SPAM_GUIDANCE
            continue
        shared.example = merge_spam_examples(shared.example, row.example)
        AIExample.query.filter_by(agent_id=agent.id, test_rule_id=row.id).update(
            {'test_rule_id': shared.id}, synchronize_session='fetch')
        db.session.delete(row)


def spam_examples_for_analysis(examples, message):
    samples = examples.splitlines()
    terms = set(re.findall(r'[^\W\d_]{2,}', message.casefold()))
    if terms and len(samples) > 10:
        def relevance(sample):
            return len(terms.intersection(re.findall(r'[^\W\d_]{2,}', sample.casefold())))
        # Keep recent samples as well as older ones with overlapping terms.
        samples = sorted(reversed(samples[:-4]), key=relevance, reverse=True)[:6] + samples[-4:]
    return '\n'.join(sample[:180] for sample in samples[-10:])


def rule_payload(row, message=''):
    example = spam_examples_for_analysis(row.example, message) if row.preset_key == CHAT_SPAM_PRESET else row.example
    return dict(id=row.id, title=row.title, example=example, guidance=row.guidance, action=row.action)


def moderation_rules(agent_id, message=''):
    if agent_id is None:
        return []
    agent = db.session.get(AIAgent, agent_id)
    if agent is None:
        return []
    rules = []
    owner_ids = (agent.shared_agent_id,) if agent.inherit_project_settings else (agent.id, agent.shared_agent_id)
    for owner_id in owner_ids:
        if owner_id is not None:
            rows = normal_rules(owner_id).filter_by(enabled=True).order_by(AIModerationRule.id).limit(RULE_LIMIT).all()
            rules.extend(rule_payload(row) for row in rows)
    learned = spam_rule(agent).filter_by(enabled=True).first()
    if learned:
        rules.append(rule_payload(learned, message))
    if agent.project_name and agent.project_moderation_action in ('DELETE', 'DELETE_BAN'):
        rules.append(dict(
            id=PROJECT_RULE_ID, title='Упоминания других проектов', action=agent.project_moderation_action,
            example='A participant names a clearly identified competing service or posts a link to that service.',
            guidance='Use the project identity and link destinations for this chat. Apply this rule to a clear '
                     'reference to another project in the same field, in a name, handle, image or link. The configured '
                     'project, its aliases and allowlisted destinations are permitted by this rule. An unlisted domain '
                     'alone is not proof that a link belongs to a competing project. Do not apply this rule to generic '
                     'words, ambiguous names, unrelated projects, reports of fraud or warnings that quote the name or '
                     'link. Consider context and use HUMAN_REVIEW when the referenced project is uncertain.',
        ))
    return rules


def official_channel_ids(agent):
    primary = db.session.get(AIAgent, agent.shared_agent_id) if agent.shared_agent_id else agent
    if primary is None:
        return set(filter(None, (agent.channel_id,)))
    return ({agent.channel_id, primary.channel_id} | set(primary.additional_channel_ids.splitlines())) - {'', None}


def is_official_channel_post(agent, message, sender_id=None):
    sender_id = sender_id if sender_id is not None else getattr(message, 'sender_id', None)
    channel_ids = {str(sender_id)} if type(sender_id) is int and sender_id < 0 else set()
    for peer in (getattr(message, 'from_id', None), getattr(getattr(message, 'fwd_from', None), 'from_id', None)):
        if isinstance(peer, PeerChannel):
            channel_ids.add(str(get_peer_id(peer)))
    return bool(channel_ids and not channel_ids.isdisjoint(official_channel_ids(agent)))


def project_payload(agent, message):
    if not agent.project_name:
        return {}
    allowed = (agent.allowed_links or '').splitlines()
    destinations = {}
    for url in message_links(message):
        try:
            domain, path, _ = target(url)
        except (ValueError, UnicodeError):
            continue
        channel = telegram_channel(path) if domain in TELEGRAM_HOSTS else ''
        destination = f't.me/{channel}' if channel else domain
        destinations[destination] = bool(payment_receipt_reference(url)) or link_allowed(url, allowed)
        if len(destinations) >= 20:
            break
    return dict(project=dict(name=agent.project_name, aliases=(agent.project_aliases or '').splitlines(),
                             allowed_links=allowed),
                current_link_destinations=[dict(destination=host, allowed=approved)
                                           for host, approved in destinations.items()])


def matched_rules(decision, rules, action):
    ids = getattr(decision, 'rule_ids', None) or []
    available = {rule['id']: rule for rule in rules}
    return bool(ids and all(type(value) is int and value in available and available[value]['action'] == action for value in ids))


def spam_learning_sample(message, explanation):
    text = getattr(message, 'raw_text', None) or getattr(message, 'text', '') or ''
    for url in message_links(message):
        text = text.replace(url, '[URL]')
    text = redact(explanation or text, 800)
    text = re.sub(r'https?://\S+|(?:www\.|t\.me/)\S+|(?<!\w)@[a-z0-9_]+', '[URL]', text, flags=re.I)
    text = ' '.join(text.split())
    meaningful = text.replace('[URL]', '').replace('[PRIVATE]', '')
    return text[:150] if any(char.isalpha() for char in meaningful) else ''


def remember_chat_spam(agent, sample):
    if not sample:
        return 'для обучения нужен текст или описание'
    rule = spam_rule(agent).first()
    if rule is None:
        rule = AIModerationRule(agent_id=agent.shared_agent_id or agent.id, preset_key=CHAT_SPAM_PRESET,
                                title='Спам из команд администратора',
                                action='DELETE_BAN', enabled=True, example='', guidance=CHAT_SPAM_GUIDANCE)
        db.session.add(rule)
    elif not rule.enabled or rule.action != 'DELETE_BAN':
        return 'обучение по этому правилу выключено'
    if sample in rule.example.splitlines():
        return 'пример спама уже сохранён'
    rule.example = merge_spam_examples(rule.example, sample)
    return 'пример спама сохранён для всех чатов проекта'
