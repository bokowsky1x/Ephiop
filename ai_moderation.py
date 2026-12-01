from models import AIModerationRule


RULE_LIMIT = 20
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


def rule_payload(row):
    return dict(id=row.id, title=row.title, example=row.example, guidance=row.guidance, action=row.action)


def moderation_rules(agent_id):
    if agent_id is None:
        return []
    rows = AIModerationRule.query.filter_by(agent_id=agent_id, enabled=True).order_by(AIModerationRule.id).limit(RULE_LIMIT).all()
    return [rule_payload(row) for row in rows]


def matched_rules(decision, rules, action):
    ids = getattr(decision, 'rule_ids', None) or []
    available = {rule['id']: rule for rule in rules}
    return bool(ids and all(type(value) is int and value in available and available[value]['action'] == action for value in ids))
