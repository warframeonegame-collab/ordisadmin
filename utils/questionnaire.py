"""Единое описание анкеты рекрута для бота и сайта.

Вопросы задаются в ЛС бота, ответы сохраняются в users.questionnaire (JSONB).
Сайт использует это же описание, чтобы показывать новые поля без дублирования
метаданных в шаблоне.

Список вопросов можно редактировать на сайте (страница «Конструктор анкеты»).
Он хранится в PostgreSQL (таблица ``questionnaire_config``), поэтому изменения
переживают пересборку контейнера. Если PostgreSQL недоступен, используется
JSON-файл ``questionnaire_questions.json`` в каталоге данных, а при его
отсутствии — стандартный набор вопросов ниже.
"""

import copy
import json
import logging
import os
import re
import time

import config

logger = logging.getLogger(__name__)

# Категории нужны для красивого деления вопросов на блоки.
QUESTIONNAIRE_CATEGORIES = {
    'about': {'title': 'О тебе', 'icon': '👤'},
    'game': {'title': 'Игровой опыт', 'icon': '🎮'},
    'clan': {'title': 'В клане', 'icon': '🏯'},
}

# Стандартный набор вопросов. Используется, пока на сайте не сохранён свой.
DEFAULT_RECRUITMENT_QUESTIONS = [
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

# ==================== ХРАНЕНИЕ КОНФИГУРАЦИИ ====================

# Ключи, которые нельзя использовать для вопроса: они уже заняты
# служебными полями анкеты (метаданные, ник, ID и т.д.).
RESERVED_KEYS = {
    'filled_at', 'user_id', 'username', 'nickname', 'avatar', 'level',
    'notified', 'message_id',
}

KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,31}$')

MAX_QUESTIONS = 25
MAX_OPTIONS = 15
CACHE_TTL_SECONDS = 20.0

_cache = {'questions': None, 'expires_at': 0.0}


def _questions_file_path():
    return os.path.join(config.DATA_DIR, 'questionnaire_questions.json')


def _read_file():
    path = _questions_file_path()
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"[Questionnaire] Не удалось прочитать {path}: {e}")
    return None


def _write_file(questions):
    path = _questions_file_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(questions, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.error(f"[Questionnaire] Не удалось записать {path}: {e}")
        return False


def _db():
    try:
        from utils.postgres_db import Database
        db = Database()
        return db if getattr(db, 'enabled', False) else None
    except Exception as e:
        logger.error(f"[Questionnaire] PostgreSQL недоступен: {e}")
        return None


def load_saved_questions():
    """Сырые сохранённые вопросы (PostgreSQL, затем JSON-файл) или None."""
    db = _db()
    if db is not None:
        try:
            data = db.get_questionnaire_questions()
            if data:
                return data
        except Exception as e:
            logger.error(f"[Questionnaire] Ошибка чтения из PostgreSQL: {e}")
    return _read_file()


def normalize_questions(raw):
    """Проверяет и приводит список вопросов к безопасному виду.

    Бросает ValueError с понятным текстом для сайта.
    """
    if not isinstance(raw, list):
        raise ValueError('Список вопросов должен быть массивом.')
    if not raw:
        raise ValueError('Нужен хотя бы один вопрос.')
    if len(raw) > MAX_QUESTIONS:
        raise ValueError(f'Слишком много вопросов: максимум {MAX_QUESTIONS}.')

    result = []
    used_keys = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'Вопрос №{index}: неверный формат данных.')

        key = str(item.get('key', '')).strip().lower()
        if not KEY_RE.match(key):
            raise ValueError(
                f'Вопрос №{index}: ключ «{key}» должен состоять из латинских '
                'букв, цифр и подчёркиваний и начинаться с буквы.'
            )
        if key in RESERVED_KEYS:
            raise ValueError(f'Вопрос №{index}: ключ «{key}» зарезервирован.')
        if key in used_keys:
            raise ValueError(f'Вопрос №{index}: ключ «{key}» уже используется.')
        used_keys.add(key)

        label = str(item.get('label', '')).strip()
        if not label:
            raise ValueError(f'Вопрос №{index}: не заполнено короткое название.')
        label = label[:80]

        icon = str(item.get('icon', '') or '').strip()[:16]

        category = str(item.get('category', '') or '').strip()
        if category not in QUESTIONNAIRE_CATEGORIES:
            category = 'about'

        q_type = str(item.get('type', 'text') or 'text').strip().lower()
        if q_type not in ('text', 'choice', 'multi'):
            raise ValueError(
                f'Вопрос №{index}: тип «{q_type}» должен быть text, choice или multi.'
            )

        question = str(item.get('question', '')).strip()
        if not question:
            raise ValueError(f'Вопрос №{index}: не заполнен текст вопроса.')
        question = question[:2000]

        clean = {
            'key': key,
            'label': label,
            'icon': icon,
            'category': category,
            'type': q_type,
            'question': question,
            'primary': bool(item.get('primary')),
            'optional': bool(item.get('optional')),
        }

        if q_type in ('choice', 'multi'):
            options = item.get('options')
            if not isinstance(options, list) or not options:
                raise ValueError(
                    f'Вопрос №{index}: для выбора нужен хотя бы один вариант ответа.'
                )
            if len(options) > MAX_OPTIONS:
                raise ValueError(
                    f'Вопрос №{index}: слишком много вариантов '
                    f'(максимум {MAX_OPTIONS}).'
                )
            clean_options = []
            for opt_index, option in enumerate(options, start=1):
                if not isinstance(option, dict):
                    raise ValueError(
                        f'Вопрос №{index}, вариант №{opt_index}: неверный формат.'
                    )
                opt_label = str(option.get('label', '')).strip()
                if not opt_label:
                    raise ValueError(
                        f'Вопрос №{index}, вариант №{opt_index}: пустое название.'
                    )
                opt_value = str(option.get('value', '') or opt_label).strip()[:100]
                clean_options.append({
                    'label': opt_label[:80],
                    'value': opt_value or opt_label[:80],
                    'emoji': str(option.get('emoji', '') or '').strip()[:16],
                })
            clean['options'] = clean_options
            if q_type == 'multi':
                display = str(item.get('display', '') or '').strip()
                clean['display'] = display if display in ('tags', 'text') else 'tags'

        result.append(clean)

    return result


def save_questions(raw, updated_by=''):
    """Проверяет и сохраняет список вопросов. Возвращает сохранённый список."""
    questions = normalize_questions(raw)

    stored = False
    db = _db()
    if db is not None:
        try:
            stored = bool(db.set_questionnaire_questions(questions, updated_by))
        except Exception as e:
            logger.error(f"[Questionnaire] Ошибка записи в PostgreSQL: {e}")
    if not stored:
        stored = _write_file(questions)
    if not stored:
        raise RuntimeError('Не удалось сохранить вопросы.')

    invalidate_cache()
    return questions


def invalidate_cache():
    _cache['questions'] = None
    _cache['expires_at'] = 0.0


def load_questions():
    """Вопросы из хранилища с проверкой; при ошибке — стандартный набор."""
    raw = load_saved_questions()
    if not raw:
        return copy.deepcopy(DEFAULT_RECRUITMENT_QUESTIONS)
    try:
        return normalize_questions(raw)
    except ValueError as e:
        logger.error(f"[Questionnaire] Сохранённая анкета повреждена, беру стандарт: {e}")
        return copy.deepcopy(DEFAULT_RECRUITMENT_QUESTIONS)


def get_questions(force=False):
    """Актуальный список вопросов с коротким кэшем (бот подхватывает правки сам)."""
    now = time.monotonic()
    if not force and _cache['questions'] is not None and now < _cache['expires_at']:
        return _cache['questions']
    questions = load_questions()
    _cache['questions'] = questions
    _cache['expires_at'] = now + CACHE_TTL_SECONDS
    return questions


def get_search_keys():
    """Ключи для поиска по анкетам: служебные поля + все текущие вопросы."""
    keys = ['nickname', 'user_id', 'username', 'filled_at']
    for question in get_questions():
        key = question.get('key')
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


# Обратная совместимость для модулей, которые ещё импортируют константы.
RECRUITMENT_QUESTIONS = DEFAULT_RECRUITMENT_QUESTIONS
QUESTION_BY_KEY = {q['key']: q for q in DEFAULT_RECRUITMENT_QUESTIONS}
QUESTIONNAIRE_SEARCH_KEYS = tuple(
    ['nickname', 'user_id', 'username', 'filled_at']
    + [q['key'] for q in DEFAULT_RECRUITMENT_QUESTIONS]
)
