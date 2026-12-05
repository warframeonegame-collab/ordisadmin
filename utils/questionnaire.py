"""Единое описание анкеты рекрута для бота и сайта.

Вопросы задаются в ЛС бота, ответы сохраняются в users.questionnaire (JSONB).
Сайт использует это же описание, чтобы показывать новые поля без дублирования
метаданных в шаблоне.
"""

# Категории нужны для красивого деления вопросов на блоки.
QUESTIONNAIRE_CATEGORIES = {
    'about': {'title': 'О тебе', 'icon': '👤'},
    'game': {'title': 'Игровой опыт', 'icon': '🎮'},
    'clan': {'title': 'В клане', 'icon': '🏯'},
}

# primary=True — поле показывается на карточке анкеты сразу,
# остальные ответы раскрываются кнопкой «Показать все ответы».
RECRUITMENT_QUESTIONS = [
    {
        'key': 'name',
        'label': 'Имя',
        'icon': '👋',
        'category': 'about',
        'type': 'text',
        'primary': True,
        'question': (
            '👋 **Как тебя зовут?**\n'
            '_Напиши имя или ник, которым тебя называть._'
        ),
    },
    {
        'key': 'age',
        'label': 'Возраст',
        'icon': '🎂',
        'category': 'about',
        'type': 'text',
        'primary': True,
        'optional': True,
        'question': (
            '🎂 **Сколько тебе лет?**\n'
            '_Можно не отвечать, если не хочешь._'
        ),
    },
    {
        'key': 'activity',
        'label': 'Активность и часовой пояс',
        'icon': '🕒',
        'category': 'about',
        'type': 'text',
        'primary': True,
        'question': (
            '🕒 **Когда ты обычно играешь?**\n'
            '_Укажи часовой пояс, удобные дни и примерное количество часов в неделю._\n'
            'Например: `МСК, будни после 19:00, выходные — 5–6 часов`.'
        ),
    },
    {
        'key': 'gaming_experience',
        'label': 'Игровой опыт Warframe',
        'icon': '🎮',
        'category': 'game',
        'type': 'text',
        'question': (
            '🎮 **Какой у тебя опыт в Warframe?**\n'
            '_Укажи ранг, примерное количество часов, любимых варфреймов, '
            'опыт рейдов и Стального пути._'
        ),
    },
    {
        'key': 'favorite_activities',
        'label': 'Любимые активности',
        'icon': '⚔️',
        'category': 'game',
        'type': 'multi',
        'display': 'tags',
        'options': [
            {'label': 'Рейды и архонты', 'value': 'Рейды и архонты', 'emoji': '🐉'},
            {'label': 'Стальной путь', 'value': 'Стальной путь', 'emoji': '💀'},
            {'label': 'Фарм ресурсов', 'value': 'Фарм ресурсов', 'emoji': '⛏️'},
            {'label': 'Торговля', 'value': 'Торговля', 'emoji': '💱'},
            {'label': 'PvP и дуэли', 'value': 'PvP и дуэли', 'emoji': '⚔️'},
            {'label': 'Помощь новичкам', 'value': 'Помощь новичкам', 'emoji': '🤝'},
            {'label': 'Ивенты и события', 'value': 'Ивенты и события', 'emoji': '🎉'},
        ],
        'question': (
            '⚔️ **Что тебе больше всего нравится в Warframe?**\n'
            '_Можно выбрать несколько вариантов ниже._'
        ),
    },
    {
        'key': 'voice_chat',
        'label': 'Голосовой чат',
        'icon': '🎙️',
        'category': 'game',
        'type': 'choice',
        'primary': True,
        'options': [
            {'label': 'Да, готов общаться', 'value': 'Да, готов общаться', 'emoji': '🔊'},
            {'label': 'Иногда', 'value': 'Иногда', 'emoji': '🎧'},
            {'label': 'Нет, только текст', 'value': 'Нет, только текст', 'emoji': '💬'},
        ],
        'question': '🎙️ **Готов ли ты общаться в голосовом чате?**',
    },
    {
        'key': 'subdivision_interest',
        'label': 'Интерес к подразделениям',
        'icon': '🏗️',
        'category': 'clan',
        'type': 'text',
        'primary': True,
        'question': (
            '🏗️ **Интересно ли тебе участие в подразделениях клана?**\n'
            '_Например: строитель, рекрутер, наставник, медиа. '
            'Если нет — просто напиши «нет»._'
        ),
    },
    {
        'key': 'expectations',
        'label': 'Ожидания от клана',
        'icon': '🤔',
        'category': 'clan',
        'type': 'text',
        'question': '🤔 **Что ты ожидаешь от клана?**',
    },
    {
        'key': 'contribution',
        'label': 'Что можешь дать клану',
        'icon': '💪',
        'category': 'clan',
        'type': 'text',
        'question': '💪 **Что ты можешь дать клану?**',
    },
    {
        'key': 'clan_history',
        'label': 'Опыт в кланах и откуда узнал',
        'icon': '🏰',
        'category': 'clan',
        'type': 'text',
        'optional': True,
        'question': (
            '🏰 **Расскажи о прошлом опыте в кланах и о том, откуда узнал о нас.**\n'
            '_Если опыта не было — просто напиши «нет»._'
        ),
    },
]

QUESTION_BY_KEY = {question['key']: question for question in RECRUITMENT_QUESTIONS}

# Ключи, по которым работает поиск на сайте (включая служебные поля).
QUESTIONNAIRE_SEARCH_KEYS = (
    'nickname', 'user_id', 'name', 'username', 'age',
    'activity', 'gaming_experience', 'favorite_activities',
    'voice_chat', 'subdivision_interest', 'expectations',
    'contribution', 'clan_history',
)
