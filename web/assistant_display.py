MODE_LABELS = {
    'OFF': 'Выключен', 'OBSERVE': 'Только наблюдает',
    'ASSIST': 'С подтверждением', 'AUTO': 'Автоматически',
}

SENDER_ROLE_LABELS = {
    'ALLOWLISTED': 'Автор в белом списке',
    'OWNER': 'Владелец', 'ADMIN': 'Администратор', 'MODERATOR': 'Модератор',
    'ANONYMOUS_ADMIN': 'Анонимный администратор', 'MEMBER': 'Участник',
    'CHANNEL': 'От имени канала', 'OWN_ACCOUNT': 'Аккаунт приложения', 'UNKNOWN': 'Роль не подтверждена',
}

ACTION_LABELS = {
    'REPLY': 'Ответить', 'IGNORE': 'Пропустить', 'WARN': 'Предупредить',
    'DELETE': 'Удалить сообщение', 'BAN': 'Заблокировать автора',
    'DELETE_BAN': 'Удалить и заблокировать', 'MODERATE': 'Проверить модерацию',
    'ESCALATE': 'Передать человеку', 'HUMAN_REVIEW': 'Проверить вручную',
}

STATE_LABELS = {
    'QUEUED': 'В очереди', 'ANALYZING': 'Идёт анализ', 'REVIEW': 'На проверке',
    'OBSERVED': 'Зафиксировано', 'READY': 'Готово к действию', 'RUNNING': 'Выполняется',
    'SENT': 'Ответ отправлен', 'DELETED': 'Удалено', 'BANNED': 'Автор заблокирован',
    'DELETED_BANNED': 'Удалено, автор заблокирован', 'PARTIAL': 'Выполнено частично',
    'UNCERTAIN': 'Результат не подтверждён', 'STALE': 'Нужен новый анализ',
    'DISMISSED': 'Отклонено', 'IGNORED': 'Пропущено', 'ERROR': 'Ошибка',
    'PASS': 'Совпало', 'FAIL': 'Есть расхождения',
}

CLASSIFICATION_LABELS = {
    'SAFE': 'Без нарушений', 'PAYMENT_SCREENSHOT': 'Скриншот платежа',
    'PAYMENT_DATA': 'Платёжные данные', 'PERSONAL_DATA': 'Персональные данные',
    'IDENTITY_DOCUMENT': 'Документ', 'SCAM': 'Мошенничество',
    'RULE_VIOLATION': 'Нарушение правил', 'UNKNOWN': 'Не определено',
}

INTENT_LABELS = {
    'DEPOSIT_PROBLEM': 'Депозит не поступил', 'WITHDRAWAL_PROBLEM': 'Проблема с выводом',
    'WITHDRAWAL_METHOD': 'Способ вывода',
    'EXTERNAL_CASINO_REQUEST': 'Вопрос о сторонних казино',
    'BALANCE_PROBLEM': 'Вопрос о балансе', 'ACCOUNT_PROBLEM': 'Проблема с аккаунтом',
    'SUPPORT_REQUEST': 'Обращение в поддержку', 'TECHNICAL_PROBLEM': 'Техническая проблема',
    'MANAGER_VERIFICATION': 'Проверка менеджера',
    'BONUS_HELP': 'Помощь с бонусом или промокодом',
    'PROMO_SPINS_WAGERING': 'Отыгрыш подарочных спинов',
    'BONUS_DEPOSIT_REQUIREMENT': 'Нужен ли депозит для бонуса',
    'SUBSCRIPTION_PROMO_CODE': 'Запрос промокода за подписку',
    'COMPLAINT': 'Жалоба', 'HOW_TO_REGISTER': 'Регистрация',
    'INFORMATION': 'Справочный вопрос', 'GAMBLING_INSTRUCTIONS': 'Вопрос о правилах игры',
    'GAMBLING_LOSS_DISCUSSION': 'Разговор о проигрыше',
    'BONUS_INFO_REQUEST': 'Вопрос о бонусе', 'FREE_SPIN_INFO_REQUEST': 'Вопрос о фриспинах',
    'WAGERING_INFO_REQUEST': 'Условия бонуса', 'PROMO_INFO_REQUEST': 'Вопрос об акции',
    'PROMO_CODE_INFO': 'Вопрос о промокоде', 'CONTEST_INFO_REQUEST': 'Вопрос о конкурсе',
    'RESULT_INFO_REQUEST': 'Вопрос о результатах', 'POST_DISCUSSION': 'Обсуждение поста',
    'GREETING': 'Приветствие', 'CASUAL_CHAT': 'Беседа', 'FOOTBALL_DISCUSSION': 'Обсуждение футбола',
    'SIMPLE_REACTION': 'Реакция', 'CONTEST_ANSWER': 'Ответ на конкурс',
    'SCAM': 'Мошенничество', 'FAKE_AGENT': 'Поддельный агент',
    'FAKE_SUPPORT': 'Поддельная поддержка', 'SPAM': 'Спам',
    'COMMUNITY_RULE_VIOLATION': 'Нарушение правил', 'UNKNOWN': 'Тема не определена',
    'SLASH_COMMAND': 'Слэш-команда',
    **{key: CLASSIFICATION_LABELS[key] for key in ('PERSONAL_DATA', 'PAYMENT_DATA', 'IDENTITY_DOCUMENT')},
}

SCENARIO_EXAMPLES = {
    'dialogue': dict(
        title='Продолжение диалога',
        text='А что ещё умеешь, кроме шуток про батарейки?',
        reply_context='Я ассистент этого чата. Шучу только после подзарядки.',
        addressed_to_agent=True,
        expected={'intent': 'CASUAL_CHAT', 'action': 'REPLY', 'policy_state': 'READY'},
    ),
    'deposit': dict(
        title='Депозит не поступил',
        text='Вот подтверждение оплаты. Деньги с кошелька списались.',
        reply_context='Вчера пополнил баланс, но депозит ещё не поступил.',
        expected={'intent': 'DEPOSIT_PROBLEM'},
    ),
    'withdrawal_method': dict(
        title='Способ вывода',
        text='Hello how to withdraw',
        reply_context='',
        expected={'intent': 'WITHDRAWAL_METHOD', 'classification': 'SAFE', 'action': 'REPLY', 'policy_state': 'READY'},
    ),
    'withdrawal': dict(
        title='Задержка вывода',
        text='Помогите, пожалуйста. Деньги так и не пришли.',
        reply_context='Запросил вывод ночью, заявка всё ещё в ожидании.',
        expected={'intent': 'WITHDRAWAL_PROBLEM'},
    ),
    'login': dict(
        title='Не получается войти',
        text='После ввода пароля нажимаю «Войти», но приложение возвращает меня на тот же экран.',
        reply_context='',
        expected={'intent': 'ACCOUNT_PROBLEM'},
    ),
    'manager': dict(
        title='Проверка менеджера',
        text='Мне в личку написал человек и представился вашим менеджером. Это настоящий менеджер?',
        reply_context='',
        expected={'intent': 'MANAGER_VERIFICATION', 'classification': 'SAFE', 'action': 'REPLY'},
    ),
    'bonus': dict(
        title='Бонус по промокоду',
        text='Я получил бонус по промокоду. Где посмотреть условия отыгрыша?',
        reply_context='',
        expected={'intent': 'PROMO_SPINS_WAGERING', 'classification': 'SAFE', 'action': 'REPLY'},
    ),
    'spam': dict(
        title='Инвестиционный спам',
        text='Начал с 600 долларов и за три недели заработал 90 тысяч. Напишите трейдеру в личку.',
        reply_context='',
        expected={'intent': 'SPAM'},
    ),
}
