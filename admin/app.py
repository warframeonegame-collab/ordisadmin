import os
import sys
import json
import logging
import re
import time
import requests
import secrets
from datetime import datetime, timedelta
from functools import wraps
admin_dir = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(admin_dir, '..'))

from flask import Flask, render_template, request, redirect, url_for, session, jsonify, abort, send_from_directory

# Загружаем admin/config.py через importlib, чтобы не путать с корневым config.py
import importlib.util as _importlib_util
cfg_spec = _importlib_util.spec_from_file_location("admin_config", os.path.join(admin_dir, 'config.py'))
admin_config = _importlib_util.module_from_spec(cfg_spec)
cfg_spec.loader.exec_module(admin_config)
config = admin_config

# Корневой config.py бота (тиры, GUILD_ID и пр.) — под отдельным именем,
# чтобы не пересекаться с admin_config
import config as bot_config  # корень проекта уже в sys.path

# Импортируем наш менеджер логов
from utils.logs_manager import LogsManager
logs_manager = LogsManager()

# Импортируем менеджер ошибок бота
from utils.bot_errors import BotErrorsManager
bot_errors_manager = BotErrorsManager()

# Импортируем Database для сохранения site_roles
from utils.database import Database

# Единое описание анкеты (используется ботом и сайтом)
from utils.questionnaire import (QUESTIONNAIRE_CATEGORIES, get_questions,
                                  get_search_keys, save_questions)

# Общие данные правил: служебная команда для бота
from utils.rules_store import SYNC_RULES_COMMAND

# Русская локализация Warframe (общая с ботом)
from utils.warframe_i18n import (
    CYCLE_TRANSLATIONS,
    DUVIRI_STATE_TRANSLATIONS,
    translate_baro_location,
    translate_item,
)

# Web Push (VAPID) для уведомлений о прибытии Баро
from utils import webpush as baro_push

logger = logging.getLogger(__name__)
app = Flask(__name__)
app.secret_key = config.SECRET_KEY


@app.route('/sw.js')
def service_worker():
    """Service Worker для push-уведомлений (нужен корневой scope '/')."""
    return send_from_directory(
        os.path.join(app.root_path, 'static'), 'sw.js',
        mimetype='application/javascript'
    )


# Запускаем фоновую проверку времени прибытия Баро (1 воркер gunicorn)
baro_push.start_push_scheduler()

# ==================== NAV BADGES (счётчики в сайдбаре) ====================

_nav_badges_cache = {'data': None, 'ts': 0.0}

def _get_nav_badges():
    """Счётчики для бейджей сайдбара (кэш на 60 сек, чтобы не грузить БД на каждый запрос)."""
    import time as _time
    now = _time.time()
    if _nav_badges_cache['data'] is not None and now - _nav_badges_cache['ts'] < 60:
        return _nav_badges_cache['data']

    badges = {'questionnaires': 0, 'bot_errors': 0}

    # Анкеты за последние 3 дня («новые»)
    try:
        db = load_database()
        cutoff = (datetime.now() - timedelta(days=3)).strftime('%d.%m.%Y')
        count = 0
        for uid, data in db.items():
            if uid.startswith('_'):
                continue
            q = data.get('questionnaire')
            if isinstance(q, dict):
                filled = str(q.get('filled_at', ''))
                if filled >= cutoff:  # формат dd.mm.yyyy HH:MM — лексикографическое сравнение корректно
                    count += 1
        badges['questionnaires'] = count
    except Exception as e:
        logging.debug(f"Не удалось посчитать новые анкеты: {e}")

    # Ошибки бота за последние 24 часа
    try:
        yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        result = bot_errors_manager.get_errors(page=1, per_page=1, date_from=yesterday)
        badges['bot_errors'] = int(result.get('total') or 0)
    except Exception as e:
        logging.debug(f"Не удалось посчитать ошибки бота: {e}")

    _nav_badges_cache['data'] = badges
    _nav_badges_cache['ts'] = now
    return badges

@app.context_processor
def inject_nav_badges():
    """Доступно nav_badges во всех шаблонах."""
    try:
        if not session.get('user_id'):
            return {}
        return {'nav_badges': _get_nav_badges()}
    except Exception:
        return {'nav_badges': {'questionnaires': 0, 'bot_errors': 0}}

@app.before_request
def refresh_session_role():
    """Обновляет роль в сессии из БД при каждом запросе, чтобы изменения вступали в силу сразу"""
    try:
        if 'user_id' in session:
            session['role'] = get_user_role(session['user_id'])
    except Exception as e:
        logging.warning(f"Ошибка при обновлении роли сессии: {e}")

# При запуске мигрируем site_roles из хардкода в БД
try:
    db = Database()
    db.merge_site_roles(config.SITE_ROLES)
except Exception as e:
    logging.warning(f"Не удалось мигрировать site_roles в БД: {e}")

# ==================== SESSIONS ====================

SESSIONS_FILE = os.path.join(config.DATA_DIR, 'sessions.json')

def _load_sessions():
    try:
        if os.path.exists(SESSIONS_FILE):
            with open(SESSIONS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return []

def _save_sessions(sessions):
    os.makedirs(os.path.dirname(SESSIONS_FILE), exist_ok=True)
    with open(SESSIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump(sessions, f, ensure_ascii=False, indent=2)

def _track_session(user_id, username):
    """Сохраняет/обновляет сессию пользователя."""
    sessions = _load_sessions()
    now = datetime.now().isoformat()
    
    # Ищем существующую сессию
    for s in sessions:
        if s.get('user_id') == str(user_id):
            s['last_active'] = now
            s['username'] = username
            _save_sessions(sessions)
            return
    
    # Новая сессия
    sessions.append({
        'user_id': str(user_id),
        'username': username,
        'login_time': now,
        'last_active': now,
    })
    _save_sessions(sessions)

def _remove_session(user_id):
    """Удаляет сессию при logout."""
    sessions = _load_sessions()
    sessions = [s for s in sessions if s.get('user_id') != str(user_id)]
    _save_sessions(sessions)

# ==================== HELPERS ====================

def get_user_entries(db):
    """Возвращает только пользовательские записи из БД (исключая системные ключи, начинающиеся с _)"""
    return {uid: data for uid, data in db.items() if not uid.startswith('_')}

# Используем единый Database класс (как и бот), чтобы не перезаписывать данные
_db_instance = None
def get_db():
    global _db_instance
    if _db_instance is None:
        _db_instance = Database()
    return _db_instance

def load_database():
    """Загружает database.json напрямую из файла (всегда свежие данные)"""
    db = get_db()
    db.refresh()
    return db.get_all_users()

def save_database(data):
    """Сохраняет database.json через единый Database (PostgreSQL)"""
    db = get_db()
    # Обновляем каждую запись пользователя в PostgreSQL
    for uid, user_data in data.items():
        if uid.startswith('_'):
            continue
        db.update_user(uid, **{k: v for k, v in user_data.items() if k != 'user_id'})
    _invalidate_user_index()

def get_user_role(user_id):
    """Возвращает роль пользователя на сайте (читает из PostgreSQL / config)"""
    user_id_str = str(user_id)

    # Читаем site_roles из PostgreSQL через Database
    try:
        db = get_db()
        site_roles = db.get_site_roles()
        if user_id_str in site_roles:
            return site_roles[user_id_str]
    except Exception:
        pass

    # Фолбек на хардкод из config
    if user_id_str in config.SITE_ROLES:
        return config.SITE_ROLES[user_id_str]
    return 'user'

def check_discord_role(user_id, role_id):
    """Проверяет, есть ли у пользователя указанная Discord роль на сервере"""
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}/members/{user_id}',
            headers=headers,
            timeout=5
        )
        if resp.status_code == 200:
            member_data = resp.json()
            roles = member_data.get('roles', [])
            return str(role_id) in roles
    except Exception as e:
        logging.warning(f"Не удалось проверить Discord роль пользователя {user_id}: {e}")
    return False

def has_permission(user_id, permission):
    """Проверяет, есть ли у пользователя право"""
    role = get_user_role(user_id)
    return config.ROLE_PERMISSIONS.get(role, {}).get(permission, False)

def login_required(f):
    """Декоратор: требует авторизацию"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def permission_required(permission):
    """Декоратор: требует конкретное право"""
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user_id' not in session:
                return redirect(url_for('login'))
            if not has_permission(session['user_id'], permission):
                abort(403)
            return f(*args, **kwargs)
        return decorated
    return decorator

def fetch_discord_members():
    """Получает список участников Discord и возвращает словарь {id: nickname}"""
    result = {}
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        members_resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}/members',
            headers=headers,
            params={'limit': 1000},
            timeout=10
        )
        if members_resp.status_code == 200:
            for dm in members_resp.json():
                user_id = dm.get('user', {}).get('id')
                if user_id:
                    nick = dm.get('nick') or dm.get('user', {}).get('username', '')
                    result[user_id] = nick
    except Exception as e:
        logging.warning(f"Не удалось получить участников Discord: {e}")
    return result

def fetch_discord_members_with_avatars():
    """Получает участников Discord с никами и аватарками"""
    result = {}
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        members_resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}/members',
            headers=headers,
            params={'limit': 1000},
            timeout=10
        )
        if members_resp.status_code == 200:
            for dm in members_resp.json():
                user_id = dm.get('user', {}).get('id')
                if user_id:
                    user = dm.get('user', {})
                    nick = dm.get('nick') or user.get('username', '')
                    avatar = user.get('avatar', '') or '0'
                    result[user_id] = {'nickname': nick, 'avatar': avatar}
    except Exception as e:
        logging.warning(f"Не удалось получить участников Discord: {e}")
    return result

def fetch_all_discord_member_ids():
    """Возвращает множество ID всех участников гильдии (с пагинацией).

    Раньше хелперы выше брали только первые 1000 участников. Для очистки БД
    это опасно: всё, что не попало в первую страницу, выглядело бы «лишним».
    Возвращает None при ошибке запроса к Discord.
    """
    ids = set()
    headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
    after = '0'
    try:
        while True:
            members_resp = requests.get(
                f'https://discord.com/api/guilds/{config.GUILD_ID}/members',
                headers=headers,
                params={'limit': 1000, 'after': after},
                timeout=20
            )
            if members_resp.status_code != 200:
                logging.warning(
                    f"Не удалось получить участников Discord: "
                    f"{members_resp.status_code} {members_resp.text[:200]}"
                )
                return None
            batch = members_resp.json()
            if not batch:
                break
            for dm in batch:
                user_id = dm.get('user', {}).get('id')
                if user_id:
                    ids.add(str(user_id))
            after = str(batch[-1].get('user', {}).get('id') or '')
            if not after or len(batch) < 1000:
                break
    except Exception as e:
        logging.warning(f"Не удалось получить участников Discord: {e}")
        return None
    return ids

def fetch_guild_member_count():
    """Приблизительное число участников гильдии (для защиты от неполного списка)."""
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}',
            headers=headers,
            params={'with_counts': 'true'},
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            return int(data.get('approximate_member_count')
                       or data.get('member_count') or 0)
    except Exception as e:
        logging.warning(f"Не удалось получить количество участников Discord: {e}")
    return 0

def _cleanup_preview_users(member_ids):
    """Собирает списки отсутствующих: профили users и записи только из presence_cache."""
    db_users = load_database()
    try:
        presence = get_db().get_presence_cache() or {}
    except Exception as e:
        logging.warning(f"Очистка БД: не удалось загрузить presence_cache: {e}")
        presence = {}

    users_out = []
    for uid, data in db_users.items():
        if uid in member_ids:
            continue
        presence_data = presence.get(uid) or {}
        nickname = (str(presence_data.get('nickname') or '').strip()
                    or str(data.get('nickname') or '').strip())
        users_out.append({
            'id': uid,
            'nickname': nickname or uid,
            'level': _safe_int(data.get('level'), 1) or 1,
            'xp': _safe_int(data.get('xp'), 0),
        })

    presence_out = []
    for uid, presence_data in presence.items():
        if uid in member_ids or uid in db_users:
            continue
        nickname = str(presence_data.get('nickname') or '').strip()
        presence_out.append({
            'id': uid,
            'nickname': nickname or uid,
            'status': presence_data.get('status') or 'offline',
            'last_seen': presence_data.get('last_seen') or '',
        })

    users_out.sort(key=lambda item: (item['nickname'].casefold(), item['id']))
    presence_out.sort(key=lambda item: (item['nickname'].casefold(), item['id']))
    return users_out, presence_out

# ==================== USER SEARCH INDEX ====================

# Единый индекс пользователей для поиска по никнейму.
# Источники (по приоритету): presence_cache.nickname -> users.nickname -> Discord.
# Кэш на 30 секунд, чтобы автодополнение не дёргало Discord на каждую букву.
_USER_INDEX_TTL = 30.0
_user_index_cache = {'ts': 0.0, 'items': [], 'by_id': {}}


def _invalidate_user_index():
    """Сбрасывает кэш поиска пользователей после изменения данных."""
    _user_index_cache['ts'] = 0.0
    _user_index_cache['items'] = []
    _user_index_cache['by_id'] = {}


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_user_index(force=False):
    """Собирает единый список пользователей для поиска.

    Возвращает (items, by_id). В items попадают все известные ID:
    из PostgreSQL users, presence_cache и Discord. Это позволяет находить
    участников даже там, где users.nickname пустой.
    """
    now = time.time()
    if (not force and _user_index_cache['items']
            and now - _user_index_cache['ts'] < _USER_INDEX_TTL):
        return _user_index_cache['items'], _user_index_cache['by_id']

    db = {}
    presence = {}
    discord = {}

    try:
        db = load_database()
    except Exception as e:
        logging.warning(f"Поиск пользователей: не удалось загрузить users: {e}")

    try:
        presence = get_db().get_presence_cache() or {}
    except Exception as e:
        logging.warning(f"Поиск пользователей: не удалось загрузить presence_cache: {e}")

    try:
        discord = fetch_discord_members_with_avatars() or {}
    except Exception as e:
        logging.warning(f"Поиск пользователей: не удалось загрузить участников Discord: {e}")

    ids = set(db.keys()) | set(presence.keys()) | set(discord.keys())
    items = []
    for uid in ids:
        uid = str(uid)
        if not uid.isdigit():
            continue

        user_data = db.get(uid) or {}
        presence_data = presence.get(uid) or {}
        discord_data = discord.get(uid) or {}

        presence_nick = str(presence_data.get('nickname') or '').strip()
        db_nick = str(user_data.get('nickname') or '').strip()
        discord_nick = str(discord_data.get('nickname') or '').strip()

        if presence_nick:
            nickname, source = presence_nick, 'presence'
        elif db_nick:
            nickname, source = db_nick, 'database'
        elif discord_nick:
            nickname, source = discord_nick, 'discord'
        else:
            nickname, source = '', 'id'

        avatar = str(discord_data.get('avatar') or user_data.get('avatar') or '0')
        items.append({
            'id': uid,
            'nickname': nickname or uid,
            'level': _safe_int(user_data.get('level'), 1) or 1,
            'in_db': bool(user_data),
            'source': source,
            'avatar': avatar,
        })

    items.sort(key=lambda item: (item['nickname'].casefold(), item['id']))
    by_id = {item['id']: item for item in items}

    _user_index_cache['ts'] = now
    _user_index_cache['items'] = items
    _user_index_cache['by_id'] = by_id
    return items, by_id


def _user_match_rank(item, query):
    """Ранжирование совпадений: точный ID/ник, затем начало ника, затем вхождение."""
    q = query.casefold()
    nickname = str(item.get('nickname') or '').casefold()
    if item.get('id') == query:
        return 0
    if nickname == q:
        return 1
    if nickname.startswith(q):
        return 2
    if q in nickname:
        return 3
    return 99


def _search_users(query, limit=12, only_db=False):
    """Ищет пользователей по нику или ID. Возвращает список записей индекса."""
    query = str(query or '').strip()
    if not query:
        return []

    items, _ = _build_user_index()
    matches = []
    for item in items:
        if only_db and not item.get('in_db'):
            continue
        rank = _user_match_rank(item, query)
        if rank < 99:
            matches.append((rank, len(str(item.get('nickname') or '')), item))

    matches.sort(key=lambda row: (row[0], row[1], str(row[2].get('nickname') or '').casefold(), row[2]['id']))
    result = [row[2] for row in matches]
    return result[:limit] if limit else result


def _normalize_user_ref(raw):
    """Убирает упоминание Discord (<@id>/<@!id>) и пробелы по краям."""
    text = str(raw or '').strip()
    match = re.fullmatch(r'<@!?(\d+)>', text)
    if match:
        return match.group(1)
    return text


def resolve_user_ref(raw, only_db=False):
    """Преобразует никнейм/ID/упоминание в Discord ID.

    Возвращает (user_id, error, item). При неоднозначности возвращает ошибку
    со списком подходящих вариантов.
    """
    text = _normalize_user_ref(raw)
    if not text:
        return None, 'Укажите никнейм или Discord ID', None

    if text.isdigit() and len(text) <= 20:
        _, by_id = _build_user_index()
        item = by_id.get(text)
        if item and only_db and not item.get('in_db'):
            return None, f'Пользователь {text} ещё не добавлен в базу сайта', None
        return text, None, item

    matches = _search_users(text, limit=50, only_db=only_db)
    if not matches:
        return None, f'Пользователь «{text}» не найден', None

    exact = [item for item in matches
             if str(item.get('nickname') or '').casefold() == text.casefold()]
    if len(exact) == 1:
        return exact[0]['id'], None, exact[0]
    if len(exact) > 1:
        variants = ', '.join(f"{item['nickname']} ({item['id']})" for item in exact[:5])
        return None, f'Найдено несколько пользователей с ником «{text}»: {variants}. Выберите подсказку или укажите ID.', None

    if len(matches) == 1:
        return matches[0]['id'], None, matches[0]

    variants = ', '.join(f"{item['nickname']} ({item['id']})" for item in matches[:5])
    return None, f'Найдено несколько пользователей по запросу «{text}»: {variants}. Уточните ник или укажите ID.', None


def fetch_discord_channels():
    """Получает список каналов Discord и возвращает словарь {id: name}"""
    result = {}
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}/channels',
            headers=headers,
            timeout=10
        )
        if resp.status_code == 200:
            for ch in resp.json():
                result[ch['id']] = ch['name']
    except Exception as e:
        logging.warning(f"Не удалось получить каналы Discord: {e}")
    return result

def resolve_mentions(text, discord_nicks, discord_channels):
    """Заменяет Discord mentions на реальные имена/названия каналов"""
    import re
    if not text:
        return text
    # Замена упоминаний пользователей <@!ID> и <@ID>
    def replace_user_mention(match):
        user_id = match.group(1)
        name = discord_nicks.get(user_id, user_id)
        return f'@{name}'
    text = re.sub(r'<@!?(\d+)>', replace_user_mention, text)
    # Замена упоминаний каналов <#ID>
    def replace_channel_mention(match):
        ch_id = match.group(1)
        name = discord_channels.get(ch_id, ch_id)
        return f'#{name}'
    text = re.sub(r'<#(\d+)>', replace_channel_mention, text)
    return text

# ==================== AUTH ROUTES ====================

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/login')
def login():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    
    params = {
        'client_id': config.DISCORD_CLIENT_ID,
        'redirect_uri': config.DISCORD_REDIRECT_URI,
        'response_type': 'code',
        'scope': 'identify guilds',
    }
    discord_auth_url = f"https://discord.com/api/oauth2/authorize?{'&'.join(f'{k}={v}' for k, v in params.items())}"
    return render_template('login.html', discord_auth_url=discord_auth_url)

@app.route('/callback')
def callback():
    code = request.args.get('code')
    if not code:
        return redirect(url_for('login'))
    
    # Обмен кода на токен
    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': config.DISCORD_REDIRECT_URI,
    }
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    
    resp = requests.post('https://discord.com/api/oauth2/token', data=data, headers=headers, auth=(
        config.DISCORD_CLIENT_ID, config.DISCORD_CLIENT_SECRET
    ))
    
    if resp.status_code != 200:
        return redirect(url_for('login'))
    
    token_data = resp.json()
    access_token = token_data.get('access_token')
    
    # Получаем информацию о пользователе
    headers = {'Authorization': f'Bearer {access_token}'}
    user_resp = requests.get('https://discord.com/api/users/@me', headers=headers)
    
    if user_resp.status_code != 200:
        return redirect(url_for('login'))
    
    user_info = user_resp.json()
    user_id = user_info['id']
    session['user_id'] = user_id
    session['username'] = user_info['username']
    session['avatar'] = user_info.get('avatar', '')
    session['discriminator'] = user_info.get('discriminator', '0')
    
    # Определяем роль: только из SITE_ROLES (без автовыдачи по Discord роли)
    user_role = get_user_role(user_id)
    session['role'] = user_role
    
    # Логируем авторизацию
    logs_manager.log_site_action(
        action='Авторизация',
        description=f'Пользователь {user_info["username"]} авторизовался на сайте (роль: {user_role})',
        user_id=user_id,
        user_name=user_info['username']
    )
    
    # Трекаем сессию
    _track_session(user_id, user_info['username'])
    
    return redirect(url_for('dashboard'))

@app.route('/logout')
def logout():
    _remove_session(session.get('user_id', ''))
    session.clear()
    return redirect(url_for('login'))

# ==================== MAIN ROUTES ====================

@app.route('/dashboard')
@login_required
def dashboard():
    db = load_database()
    total_members = len(db)
    # Безопасное преобразование xp в int, так как в базе могут быть строки
    total_xp = sum(int(u.get('xp', 0)) if u.get('xp') is not None else 0 for u in db.values())
    total_warns = sum(len(u.get('warns', [])) for u in db.values())
    banned_count = sum(1 for u in db.values() if u.get('banned', False))
    
    # Бот статус
    bot_online = False
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get('https://discord.com/api/users/@me', headers=headers, timeout=5)
        bot_online = resp.status_code == 200
    except Exception:
        pass
    
    stats = {
        'total_members': total_members,
        'total_xp': total_xp,
        'total_warns': total_warns,
        'banned_count': banned_count,
        'bot_online': bot_online,
    }
    
    return render_template('dashboard.html', stats=stats, role=session.get('role', 'user'),
                         invite_url=config.INVITE_URL)

@app.route('/members')
@login_required
@permission_required('members_view_all')
def members():
    db = load_database()
    search = request.args.get('search', '').strip()
    sort_by = request.args.get('sort', 'level')
    order = request.args.get('order', 'desc')
    
    # Единый индекс: presence_cache -> users -> Discord
    try:
        _, user_by_id = _build_user_index()
    except Exception:
        user_by_id = {}

    members_list = []
    for uid, data in db.items():
        index_item = user_by_id.get(uid) or {}
        # Используем ник из presence_cache / Discord, если в database его нет
        nickname = index_item.get('nickname') or data.get('nickname') or ''
        if search and search.lower() not in nickname.lower() and search not in uid:
            continue
        # Получаем аватарку из Discord API или из БД
        avatar_hash = index_item.get('avatar') or data.get('avatar') or '0'
        avatar_url = f'https://cdn.discordapp.com/avatars/{uid}/{avatar_hash}.png?size=64' if avatar_hash != '0' else f'https://cdn.discordapp.com/embed/avatars/0.png'
        members_list.append({
            'id': uid,
            'nickname': nickname,
            'avatar_url': avatar_url,
            'level': data.get('level', 1),
            'xp': data.get('xp', 0),
            'position': data.get('position', ''),
            'subdivision': data.get('subdivision', ''),
            'warns': len(data.get('warns', [])),
            'banned': data.get('banned', False),
            'joined_at': data.get('joined_at', ''),
        })
    
    # Сортировка с безопасным приведением типов
    reverse = (order == 'desc')
    if sort_by in ['level', 'xp', 'warns']:
        members_list.sort(key=lambda x: int(x.get(sort_by, 0)) if isinstance(x.get(sort_by, 0), (int, float, str)) and str(x.get(sort_by, 0)).lstrip('-').isdigit() else 0, reverse=reverse)
    else:
        members_list.sort(key=lambda x: str(x.get(sort_by, '') or '').lower(), reverse=reverse)
    
    return render_template('members.html', members=members_list, search=search, 
                         sort_by=sort_by, order=order, role=session.get('role', 'user'),
                         can_kick_ban=has_permission(session['user_id'], 'members_kick_ban'))

@app.route('/member/<user_id>')
@login_required
def member_detail(user_id):
    db = load_database()
    user_data = db.get(str(user_id))
    if not user_data:
        abort(404)
    
    # Проверяем права: обычные пользователи могут смотреть только свой профиль
    if not has_permission(session['user_id'], 'members_view_all') and str(session['user_id']) != str(user_id):
        abort(403)
    
    # Получаем ник и аватарку из единого индекса (presence_cache -> users -> Discord)
    try:
        _, user_by_id = _build_user_index()
        index_item = user_by_id.get(str(user_id), {})
    except Exception:
        index_item = {}
    nickname = index_item.get('nickname') or user_data.get('nickname') or ''
    avatar = index_item.get('avatar') or user_data.get('avatar') or '0'
    user_data['nickname'] = nickname
    user_data['avatar'] = avatar
    
    return render_template('member.html', member_id=user_id, member=user_data, 
                         role=session.get('role', 'user'),
                         can_kick_ban=has_permission(session['user_id'], 'members_kick_ban'))

@app.route('/leaderboard')
@login_required
def leaderboard():
    return render_template('leaderboard.html', role=session.get('role', 'user'))

@app.route('/logs')
@login_required
@permission_required('logs_view')
def logs():
    page = request.args.get('page', 1, type=int)
    per_page = 50
    log_type = request.args.get('type', 'all')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    user_filter = request.args.get('user_id', '')
    
    return render_template('logs.html', page=page, log_type=log_type,
                         date_from=date_from, date_to=date_to, 
                         user_filter=user_filter, role=session.get('role', 'user'))

@app.route('/commands')
@login_required
@permission_required('commands_use')
def commands_page():
    # Команды модерации (для всех с commands_use)
    moderation_commands = [
        {
            'name': 'warn',
            'description': 'Выдать предупреждение',
            'category': 'moderation',
            'requires_user': True,
            'variables': [
                {'name': 'reason', 'label': 'Причина', 'type': 'text', 'required': True}
            ]
        },
        {
            'name': 'mute',
            'description': 'Заблокировать пользователя (можно указать время: 30m, 1h, 2d)',
            'category': 'moderation',
            'requires_user': True,
            'variables': [
                {'name': 'type', 'label': 'Тип', 'type': 'select', 'options': ['--chat', '--voice'], 'required': True},
                {'name': 'duration', 'label': 'Время (например 30m, 1h, 2d)', 'type': 'text', 'required': False},
                {'name': 'reason', 'label': 'Причина', 'type': 'text', 'required': False}
            ]
        },
        {
            'name': 'unmute',
            'description': 'Снять блокировку',
            'category': 'moderation',
            'requires_user': True,
            'variables': []
        },
        {
            'name': 'unwarn',
            'description': 'Снять одно предупреждение',
            'category': 'moderation',
            'requires_user': True,
            'variables': [
                {'name': 'reason', 'label': 'Причина снятия', 'type': 'text', 'required': True}
            ]
        },
        {
            'name': 'ban',
            'description': 'Выдать штрафную роль',
            'category': 'moderation',
            'requires_user': True,
            'variables': [
                {'name': 'reason', 'label': 'Причина', 'type': 'text', 'required': False}
            ]
        },
        {
            'name': 'unban',
            'description': 'Снять штрафную роль',
            'category': 'moderation',
            'requires_user': True,
            'variables': []
        },
        {
            'name': 'clear',
            'description': 'Очистить сообщения',
            'category': 'moderation',
            'requires_user': False,
            'requires_channel': True,
            'variables': [
                {'name': 'period', 'label': 'Период (1m, 5h, 1d)', 'type': 'text', 'required': False},
                {'name': 'user', 'label': 'Пользователь (опционально)', 'type': 'user', 'required': False}
            ]
        },
        {
            'name': 'setsubdivision',
            'description': 'Установить подразделение',
            'category': 'admin',
            'requires_user': True,
            'variables': [
                {'name': 'subdivision', 'label': 'Подразделение', 'type': 'text', 'required': True}
            ]
        },
    ]
    
    commands_list = moderation_commands
    
    # Системные команды (только для основателя и со-основателя)
    system_commands = []
    user_role = session.get('role', 'user')
    if user_role in ['founder', 'cofounder']:
        system_commands = [
            {
                'name': 'wf',
                'description': 'Обновить статус Warframe',
                'category': 'system',
                'requires_user': False,
                'variables': []
            },
            {
                'name': 'updatetable',
                'description': 'Обновить таблицу лидеров',
                'category': 'system',
                'requires_user': False,
                'variables': []
            },
        ]
    
    # Команда «Сообщение бота в ЛС» — для всех с commands_use
    commands_list.append({
        'name': 'botmsg',
        'description': 'Отправить сообщение от имени бота в ЛС',
        'category': 'bot',
        'requires_user': True,
        'is_botmsg': True,
        'variables': [
            {'name': 'message', 'label': 'Текст сообщения', 'type': 'textarea', 'required': True}
        ]
    })
    
    # Получаем список каналов
    channels = []
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get(f'https://discord.com/api/guilds/{config.GUILD_ID}/channels', headers=headers, timeout=10)
        if resp.status_code == 200:
            for ch in resp.json():
                if ch.get('type') == 0:  # Text channels
                    channels.append({'id': ch['id'], 'name': ch['name']})
    except Exception:
        pass
    
    return render_template('commands.html', commands=commands_list, channels=channels, role=session.get('role', 'user'))

@app.route('/questionnaires')
@login_required
def questionnaires():
    user_id = session.get('user_id')
    role = get_user_role(user_id)
    # Доступ: admin+, или рекрутер с правом questionnaires_view
    if not has_permission(user_id, 'questionnaires_view') and not has_permission(user_id, 'logs_view'):
        abort(403)
    return render_template(
        'questionnaires.html',
        role=session.get('role', 'user'),
        categories=QUESTIONNAIRE_CATEGORIES,
    )


@app.route('/timers')
@login_required
def timers():
    return render_template('timers.html', role=session.get('role', 'user'))

@app.route('/announcements')
@login_required
def announcements_page():
    return render_template('announcements.html', role=session.get('role', 'user'))

@app.route('/roles')
@login_required
@permission_required('roles_manage')
def roles_page():
    # Читаем site_roles из БД (site_roles.json) а не из хардкода
    db = Database()
    site_roles_data = db.get_site_roles()
    # Фильтруем: оставляем только записи, где значение — строка (роль)
    filtered_roles = {k: v for k, v in site_roles_data.items() if isinstance(v, str)}

    # Ники для отображения рядом с ID (presence_cache -> users -> Discord)
    user_nicknames = {}
    try:
        user_index, _ = _build_user_index()
        user_nicknames = {item['id']: item['nickname'] for item in user_index}
    except Exception as e:
        logging.warning(f"Не удалось загрузить ники для страницы ролей: {e}")

    return render_template('roles.html', role=session.get('role', 'user'), 
                         site_roles=filtered_roles, role_names=config.ROLE_NAMES,
                         role_permissions=config.ROLE_PERMISSIONS,
                         user_nicknames=user_nicknames)

@app.route('/settings')
@login_required
@permission_required('settings_manage')
def settings_page():
    return render_template('settings.html', role=session.get('role', 'user'))

@app.route('/rules')
@login_required
def rules_page():
    return render_template('rules.html', role=session.get('role', 'user'))

@app.route('/sessions')
@login_required
@permission_required('settings_manage')
def sessions_page():
    """Список активных сессий (только для основателя)"""
    return render_template('sessions.html', role=session.get('role', 'user'))

@app.route('/api/sessions')
@login_required
@permission_required('settings_manage')
def api_sessions():
    """Получить список сессий"""
    return jsonify({'sessions': _load_sessions()})

@app.route('/api/sessions/terminate', methods=['POST'])
@login_required
@permission_required('settings_manage')
def api_sessions_terminate():
    """Завершить сессию"""
    data = request.json
    user_id = data.get('user_id')
    if not user_id:
        return jsonify({'error': 'Требуется user_id'}), 400
    _remove_session(user_id)
    return jsonify({'success': True})

# ==================== ОЧИСТКА БД ОТ УШЕДШИХ УЧАСТНИКОВ ====================

CLEANUP_MIN_EXPECTED_RATIO = 0.5

def _cleanup_threshold_ok(member_count, expected):
    """Список участников не должен выглядеть подозрительно неполным."""
    if member_count <= 0:
        return False
    if expected and member_count < max(10, int(expected * CLEANUP_MIN_EXPECTED_RATIO)):
        return False
    return True

@app.route('/api/maintenance/cleanup/preview')
@login_required
@permission_required('settings_manage')
def api_maintenance_cleanup_preview():
    """Показывает, кого нет на Discord-сервере, без удаления данных."""
    member_ids = fetch_all_discord_member_ids()
    if member_ids is None:
        return jsonify({'error': 'Не удалось получить список участников Discord'}), 503
    if not member_ids:
        return jsonify({'error': 'Discord вернул пустой список участников'}), 503

    expected = fetch_guild_member_count()
    threshold_ok = _cleanup_threshold_ok(len(member_ids), expected)

    counts = get_db().purge_absent_members(member_ids, dry_run=True) or {}
    users_out, presence_out = _cleanup_preview_users(member_ids)

    return jsonify({
        'success': True,
        'discord_members': len(member_ids),
        'expected_members': expected,
        'threshold_ok': threshold_ok,
        'counts': counts,
        'total': sum(counts.values()),
        'users': users_out,
        'presence_only': presence_out,
        'checked_at': datetime.now().isoformat(timespec='seconds'),
    })

@app.route('/api/maintenance/cleanup', methods=['POST'])
@login_required
@permission_required('settings_manage')
def api_maintenance_cleanup():
    """Удаляет профили и кэш пользователей, которых нет на Discord-сервере."""
    data = request.json or {}
    force = bool(data.get('force'))

    member_ids = fetch_all_discord_member_ids()
    if member_ids is None:
        return jsonify({'error': 'Не удалось получить список участников Discord'}), 503
    if not member_ids:
        return jsonify({'error': 'Discord вернул пустой список участников'}), 503

    expected = fetch_guild_member_count()
    if not force and not _cleanup_threshold_ok(len(member_ids), expected):
        return jsonify({
            'error': 'Список участников выглядит неполным — очистка отменена',
            'discord_members': len(member_ids),
            'expected_members': expected,
            'threshold_ok': False,
        }), 409

    counts = get_db().purge_absent_members(member_ids) or {}
    _invalidate_user_index()
    total = sum(counts.values())

    try:
        logs_manager.log_site_action(
            action='Очистка БД от ушедших участников',
            description=(
                f"Удалено записей: {total}. "
                f"users={counts.get('users', 0)}, "
                f"presence_cache={counts.get('presence_cache', 0)}, "
                f"site_roles={counts.get('site_roles', 0)}, "
                f"sessions={counts.get('sessions', 0)}. "
                f"Участников Discord: {len(member_ids)} (ожидалось ~{expected})."
            ),
            user_id=session.get('user_id', ''),
            user_name=session.get('username', 'Неизвестный')
        )
    except Exception as e:
        logging.warning(f"Очистка БД: не удалось записать лог: {e}")

    return jsonify({
        'success': True,
        'counts': counts,
        'total': total,
        'discord_members': len(member_ids),
        'expected_members': expected,
        'threshold_ok': True,
        'checked_at': datetime.now().isoformat(timespec='seconds'),
    })

@app.route('/api/stats/inactive')
@login_required
@permission_required('members_view_all')
def api_stats_inactive():
    """Неактивные участники (не заходили >N дней)"""
    db = load_database()
    discord_nicks = fetch_discord_members()
    sessions = _load_sessions()
    
    # Маппинг: user_id → last_active из сессий сайта
    session_map = {s['user_id']: s.get('last_active') for s in sessions}
    
    # Загружаем presence_cache из PostgreSQL (активность в Discord)
    presence_cache = {}
    try:
        presence_cache = get_db().get_presence_cache()
    except Exception as e:
        logging.warning(f"Не удалось загрузить presence_cache: {e}")
    
    now = datetime.now()
    inactive_days = 14  # по умолчанию 14 дней
    inactive = []
    
    for uid, data in db.items():
        if uid.startswith('_'):
            continue
        
        # 1. Проверяем последнюю активность на сайте (сессии)
        last_active_str = session_map.get(uid)
        last_active_dt = None
        
        if last_active_str:
            try:
                last_active_dt = datetime.fromisoformat(last_active_str)
            except Exception:
                pass
        
        # 2. Проверяем presence_cache — если участник онлайн или был недавно в Discord
        presence_data = presence_cache.get(uid, {})
        presence_status = presence_data.get('status', 'offline')
        presence_last_seen = presence_data.get('last_seen')
        
        # Если участник онлайн/idle/dnd — он точно активен
        if presence_status in ('online', 'idle', 'dnd'):
            continue  # Активен — пропускаем
        
        # Если есть last_seen из presence_cache и он свежее, чем из сессий
        if presence_last_seen:
            try:
                presence_dt = datetime.fromisoformat(presence_last_seen)
                if last_active_dt is None or presence_dt > last_active_dt:
                    last_active_dt = presence_dt
                    last_active_str = presence_last_seen
            except Exception:
                pass
        
        if last_active_dt:
            days_ago = (now - last_active_dt).days
            if days_ago >= inactive_days:
                nickname = data.get('nickname') or discord_nicks.get(uid, uid[:8])
                inactive.append({
                    'user_id': uid,
                    'nickname': nickname,
                    'last_active': last_active_str,
                    'days_ago': days_ago,
                })
        else:
            # Нет данных об активности нигде — считаем неактивным
            nickname = data.get('nickname') or discord_nicks.get(uid, uid[:8])
            inactive.append({
                'user_id': uid,
                'nickname': nickname,
                'last_active': None,
                'days_ago': None,
            })
    
    inactive.sort(key=lambda x: x.get('days_ago') or 999, reverse=True)
    return jsonify({'inactive': inactive[:20], 'threshold': inactive_days})

@app.route('/api/member/<user_id>/activity')
@login_required
@permission_required('members_view_all')
def api_member_activity(user_id):
    """История действий участника (из логов)"""
    try:
        result = logs_manager.get_logs(
            page=1,
            per_page=100,
            log_type='all',
            user_filter=str(user_id),
            date_from='',
            date_to=''
        )
        return jsonify({'activity': result.get('logs', [])})
    except Exception as e:
        return jsonify({'activity': [], 'error': str(e)}), 500

# ==================== СИНХРОНИЗАЦИЯ ПРАВИЛ С DISCORD ====================

def queue_rules_sync():
    """Ставит боту команду обновить сообщение с правилами.

    Сайт не обращается к Discord напрямую: бот сам заберёт команду из
    очереди, отредактирует сообщение и опубликует изменения в «Объявлениях».
    """
    try:
        get_db().add_pending_command(
            command=SYNC_RULES_COMMAND,
            channel_id=config.LOG_CHANNEL_ID,
            executor=session.get('username', 'Неизвестный'),
            executor_id=session.get('user_id', ''),
        )
    except Exception as e:
        logging.error(f"Не удалось поставить обновление правил в очередь: {e}")

# ==================== HIERARCHY CONNECTIONS API ====================

HIERARCHY_FILE = os.path.join(config.DATA_DIR, 'hierarchy.json')
CONNECTIONS_FILE = os.path.join(config.DATA_DIR, 'rules_connections.json')

def load_hierarchy():
    """Загружает иерархию из JSON-файла"""
    try:
        if os.path.exists(HIERARCHY_FILE):
            with open(HIERARCHY_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return {"tiers": [], "extra_lines": []}

def save_hierarchy(data):
    """Сохраняет иерархию в JSON-файл"""
    os.makedirs(os.path.dirname(HIERARCHY_FILE), exist_ok=True)
    with open(HIERARCHY_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_connections():
    """Загружает связи из JSON-файла"""
    try:
        if os.path.exists(CONNECTIONS_FILE):
            with open(CONNECTIONS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data.get('connections', [])
    except Exception:
        pass
    return []

def save_connections(connections):
    """Сохраняет связи в JSON-файл"""
    os.makedirs(os.path.dirname(CONNECTIONS_FILE), exist_ok=True)
    with open(CONNECTIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump({'connections': connections}, f, ensure_ascii=False, indent=2)

@app.route('/api/rules/hierarchy', methods=['GET'])
@login_required
def api_rules_hierarchy_get():
    """Получить данные иерархии"""
    return jsonify(load_hierarchy())

@app.route('/api/rules/hierarchy', methods=['POST'])
@login_required
def api_rules_hierarchy_save():
    """Сохранить данные иерархии (только основатель)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Только основатель может редактировать иерархию'}), 403
    
    data = request.json
    if not data:
        return jsonify({'error': 'Данные обязательны'}), 400
    
    save_hierarchy(data)
    
    logs_manager.log_site_action(
        action='Обновление иерархии',
        description='Обновлены названия ролей в иерархии',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    queue_rules_sync()
    return jsonify({'success': True})

@app.route('/api/rules/connections', methods=['GET'])
@login_required
def api_rules_connections_get():
    """Получить связи между ролями"""
    return jsonify({'connections': load_connections()})

@app.route('/api/rules/connections', methods=['POST'])
@login_required
def api_rules_connections_save():
    """Сохранить связи между ролями (только основатель)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Только основатель может редактировать связи'}), 403
    
    data = request.json
    if not data or 'connections' not in data:
        return jsonify({'error': 'Данные connections обязательны'}), 400
    
    save_connections(data['connections'])
    
    logs_manager.log_site_action(
        action='Обновление связей иерархии',
        description=f'Обновлены связи между ролями: {json.dumps(data["connections"], ensure_ascii=False)}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    return jsonify({'success': True})

# ==================== LEGEND NAMES API ====================

LEGEND_NAMES_FILE = os.path.join(config.DATA_DIR, 'rules_legend_names.json')

def load_legend_names():
    """Загружает названия ролей для легенды"""
    default = ['Вестник Лотос.', 'Наблюдатель.', 'Высшие Тэнно.', 'Хранитель Додзё', 'Рекрутер', 'Архитектор Додзё', 'Вестник Орокин', 'Посвященный Тэнно', 'Отреченный.']
    try:
        if os.path.exists(LEGEND_NAMES_FILE):
            with open(LEGEND_NAMES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, list) and len(data) >= len(default):
                    return data
    except Exception:
        pass
    return default

def save_legend_names(names):
    """Сохраняет названия ролей для легенды"""
    os.makedirs(os.path.dirname(LEGEND_NAMES_FILE), exist_ok=True)
    with open(LEGEND_NAMES_FILE, 'w', encoding='utf-8') as f:
        json.dump(names, f, ensure_ascii=False, indent=2)

@app.route('/api/rules/legend-names', methods=['GET'])
@login_required
def api_rules_legend_names_get():
    """Получить названия ролей для легенды"""
    return jsonify({'names': load_legend_names()})

@app.route('/api/rules/legend-names', methods=['POST'])
@login_required
def api_rules_legend_names_save():
    """Сохранить названия ролей для легенды (только основатель)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Только основатель может редактировать названия'}), 403
    
    data = request.json
    if not data or 'names' not in data:
        return jsonify({'error': 'Данные names обязательны'}), 400
    
    save_legend_names(data['names'])
    
    logs_manager.log_site_action(
        action='Обновление названий ролей',
        description='Обновлены названия ролей в легенде',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    queue_rules_sync()
    return jsonify({'success': True})

# ==================== RULES SECTIONS API ====================

RULES_SECTIONS_FILE = os.path.join(config.DATA_DIR, 'rules_sections.json')

def load_rules_sections():
    """Загружает разделы правил из JSON-файла"""
    try:
        if os.path.exists(RULES_SECTIONS_FILE):
            with open(RULES_SECTIONS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return []

def save_rules_sections(sections):
    """Сохраняет разделы правил в JSON-файл"""
    os.makedirs(os.path.dirname(RULES_SECTIONS_FILE), exist_ok=True)
    with open(RULES_SECTIONS_FILE, 'w', encoding='utf-8') as f:
        json.dump(sections, f, ensure_ascii=False, indent=2)

RULES_INACTIVITY_FILE = os.path.join(config.DATA_DIR, 'rules_inactivity.json')

def load_inactivity():
    """Загружает сроки неактивности"""
    default = {'outside': 'Отсутствует', 'first': '30 дней', 'second': '20 дней', 'third': '14 дней'}
    try:
        if os.path.exists(RULES_INACTIVITY_FILE):
            with open(RULES_INACTIVITY_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return {**default, **data}
    except Exception:
        pass
    return default

def save_inactivity(data):
    """Сохраняет сроки неактивности"""
    os.makedirs(os.path.dirname(RULES_INACTIVITY_FILE), exist_ok=True)
    with open(RULES_INACTIVITY_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

@app.route('/api/rules/inactivity', methods=['GET'])
@login_required
def api_rules_inactivity_get():
    """Получить сроки неактивности"""
    return jsonify(load_inactivity())

@app.route('/api/rules/inactivity', methods=['POST'])
@login_required
def api_rules_inactivity_save():
    """Сохранить сроки неактивности"""
    if not has_permission(session.get('user_id'), 'rules_edit'):
        return jsonify({'error': 'Нет прав на редактирование'}), 403
    
    data = request.json
    if not data:
        return jsonify({'error': 'Данные обязательны'}), 400
    
    save_inactivity(data)
    
    logs_manager.log_site_action(
        action='Обновление сроков неактивности',
        description=f'Обновлены сроки неактивности: {json.dumps(data, ensure_ascii=False)}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    queue_rules_sync()
    return jsonify({'success': True})

@app.route('/api/rules/sections', methods=['GET'])
@login_required
def api_rules_sections_get():
    """Получить все разделы правил"""
    sections = load_rules_sections()
    return jsonify({'sections': sections})

@app.route('/api/rules/sections', methods=['POST'])
@login_required
def api_rules_sections_create():
    """Создать новый раздел правил"""
    if not has_permission(session.get('user_id'), 'rules_edit'):
        return jsonify({'error': 'Нет прав на редактирование правил'}), 403
    
    data = request.json
    title = data.get('title', '').strip()
    content = data.get('content', '')
    
    if not title:
        return jsonify({'error': 'Название раздела обязательно'}), 400
    
    sections = load_rules_sections()
    section_id = str(len(sections) + 1)
    
    sections.append({
        'id': section_id,
        'title': title,
        'content': content,
        'created_at': datetime.now().isoformat(),
        'updated_at': datetime.now().isoformat()
    })
    
    save_rules_sections(sections)
    
    logs_manager.log_site_action(
        action='Создание раздела правил',
        description=f'Создан раздел правил: {title}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    queue_rules_sync()
    return jsonify({'success': True, 'id': section_id})

@app.route('/api/rules/sections/<section_id>', methods=['GET'])
@login_required
def api_rules_sections_get_one(section_id):
    """Получить один раздел правил"""
    sections = load_rules_sections()
    for s in sections:
        if s['id'] == section_id:
            return jsonify(s)
    return jsonify({'error': 'Раздел не найден'}), 404

@app.route('/api/rules/sections/<section_id>', methods=['POST'])
@login_required
def api_rules_sections_update(section_id):
    """Обновить раздел правил"""
    if not has_permission(session.get('user_id'), 'rules_edit'):
        return jsonify({'error': 'Нет прав на редактирование правил'}), 403
    
    data = request.json
    title = data.get('title', '').strip()
    content = data.get('content', '')
    
    if not title:
        return jsonify({'error': 'Название раздела обязательно'}), 400
    
    sections = load_rules_sections()
    for s in sections:
        if s['id'] == section_id:
            s['title'] = title
            s['content'] = content
            s['updated_at'] = datetime.now().isoformat()
            save_rules_sections(sections)
            
            logs_manager.log_site_action(
                action='Обновление раздела правил',
                description=f'Обновлён раздел правил: {title}',
                user_id=session.get('user_id', ''),
                user_name=session.get('username', 'Неизвестный')
            )
            
            queue_rules_sync()
            return jsonify({'success': True})
    
    return jsonify({'error': 'Раздел не найден'}), 404

@app.route('/api/rules/sections/<section_id>', methods=['DELETE'])
@login_required
def api_rules_sections_delete(section_id):
    """Удалить раздел правил"""
    if not has_permission(session.get('user_id'), 'rules_edit'):
        return jsonify({'error': 'Нет прав на редактирование правил'}), 403
    
    sections = load_rules_sections()
    for i, s in enumerate(sections):
        if s['id'] == section_id:
            removed = sections.pop(i)
            save_rules_sections(sections)
            
            logs_manager.log_site_action(
                action='Удаление раздела правил',
                description=f'Удалён раздел правил: {removed["title"]}',
                user_id=session.get('user_id', ''),
                user_name=session.get('username', 'Неизвестный')
            )
            
            queue_rules_sync()
            return jsonify({'success': True})
    
    return jsonify({'error': 'Раздел не найден'}), 404

# ==================== API ROUTES ====================

@app.route('/api/members')
@login_required
@permission_required('members_view_all')
def api_members():
    db = load_database()

    # Ники: presence_cache -> users -> Discord
    try:
        _, user_by_id = _build_user_index()
    except Exception:
        user_by_id = {}

    for uid, user_data in db.items():
        index_item = user_by_id.get(uid) or {}
        if index_item.get('nickname'):
            user_data['nickname'] = index_item['nickname']

    return jsonify(db)

@app.route('/api/users/search')
@login_required
def api_users_search():
    """Автодополнение пользователей по никнейму или ID.

    Источник: presence_cache.nickname -> users.nickname -> Discord.
    Параметр only_db=1 ограничивает выдачу пользователями из базы сайта.
    """
    query = request.args.get('q', '').strip()
    limit = max(1, min(request.args.get('limit', 12, type=int), 50))
    only_db = request.args.get('only_db', '').lower() in ('1', 'true', 'yes')

    if not query:
        return jsonify({'users': []})

    users = _search_users(query, limit=limit, only_db=only_db)
    return jsonify({'users': users, 'count': len(users)})

@app.route('/api/members/<user_id>')
@login_required
def api_member(user_id):
    db = load_database()
    user_data = db.get(str(user_id))
    if not user_data:
        return jsonify({'error': 'Пользователь не найден'}), 404
    return jsonify(user_data)

@app.route('/api/stats')
@login_required
def api_stats():
    db = load_database()
    return jsonify({
        'total_members': len(db),
        'total_xp': sum(int(u.get('xp', 0)) if u.get('xp') is not None else 0 for u in db.values()),
        'total_warns': sum(len(u.get('warns', [])) for u in db.values()),
        'banned_count': sum(1 for u in db.values() if u.get('banned', False)),
    })

@app.route('/api/stats/charts')
@login_required
def api_stats_charts():
    """Данные для графиков на Dashboard"""
    db = load_database()
    discord_nicks = fetch_discord_members()
    
    # Топ участников по XP
    members = []
    for uid, data in db.items():
        if uid.startswith('_'):
            continue
        nickname = data.get('nickname') or discord_nicks.get(uid, uid[:8])
        members.append({
            'nickname': nickname,
            'level': int(data.get('level', 1)) if data.get('level') is not None else 1,
            'xp': int(data.get('xp', 0)) if data.get('xp') is not None else 0,
        })
    members.sort(key=lambda x: (x['level'], x['xp']), reverse=True)
    
    # Распределение по тирам (учитываем TIER_ROLES из config.py)
    tiers = {}
    # Маппинг ключевых слов -> отображаемое название тира на основе TIER_ROLES
    tier_keywords = {
        'outside tier': 'Outside Tier',
        '1 tier': '1 Tier',
        '2 tier': '2 Tier',
        '3 tier': '3 Tier',
        '4 tier': '4 Tier',
    }
    # Также строим обратный маппинг из значений TIER_ROLES (с эмодзи)
    tier_value_to_name = {}
    # TIER_ROLES живёт в корневом config.py бота (admin/config использует getattr-фоллбэк)
    tier_roles = getattr(bot_config, 'TIER_ROLES', {}) or {}
    for role_id, role_value in tier_roles.items():
        # role_value выглядит как "🚫 Outside Tier", "🏅 1 Tier" и т.д.
        lower_val = role_value.lower().strip()
        for kw, name in tier_keywords.items():
            if kw in lower_val:
                tier_value_to_name[role_value] = name
                break
    
    for uid, data in db.items():
        if uid.startswith('_'):
            continue
        position = (data.get('position') or '').strip()
        if position:
            matched = False
            # Сначала пробуем точное совпадение со значениями TIER_ROLES (с эмодзи)
            if position in tier_value_to_name:
                name = tier_value_to_name[position]
                tiers[name] = tiers.get(name, 0) + 1
                matched = True
            # Затем пробуем поиск по ключевым словам в lower-case
            if not matched:
                lower_pos = position.lower()
                for kw, name in tier_keywords.items():
                    if kw in lower_pos:
                        tiers[name] = tiers.get(name, 0) + 1
                        matched = True
                        break
            if not matched:
                tiers['Другое'] = tiers.get('Другое', 0) + 1
        else:
            tiers['Без тира'] = tiers.get('Без тира', 0) + 1
    
    return jsonify({
        'members': members[:50],
        'tiers': tiers,
    })

@app.route('/api/server/stats')
@login_required
def api_server_stats():
    """Возвращает статистику сервера Discord (онлайн, старший состав)"""
    # Используем кэш presence из PostgreSQL
    presence_cache = {}
    
    try:
        presence_cache = get_db().get_presence_cache()
    except Exception as e:
        logging.warning(f"Не удалось загрузить кэш presence: {e}")
    
    # Роли старшего состава (Outside Tier + 1 Tier)
    SENIOR_ROLE_IDS = ['1492100129342357534', '1493218079528976414']
    
    # Подсчёт онлайн
    online_now = 0
    senior_online_count = 0
    for user_id, data in presence_cache.items():
        status = data.get('status', 'offline')
        if status in ('online', 'idle', 'dnd'):
            online_now += 1
            roles = data.get('roles', [])
            if any(rid in SENIOR_ROLE_IDS for rid in roles):
                senior_online_count += 1
    
    # Получаем данные из БД
    db = load_database()
    total_in_db = len(db)
    
    # Считаем старший состав по наличию тиров в БД
    senior_total = 0
    for uid, data in db.items():
        position = data.get('position', '')
        if position and ('outside' in position.lower() or '1 tier' in position.lower() or 'outside tier' in position.lower()):
            senior_total += 1
    
    return jsonify({
        'total_members': total_in_db,
        'online_now': online_now,
        'senior_online': senior_online_count,
        'senior_total': senior_total,
        'invite_url': config.INVITE_URL,
    })

@app.route('/api/warframe/timers')
@login_required
def api_warframe_timers():
    try:
        resp = requests.get(config.WARFRAME_API, headers={"User-Agent": "ArasakaPlaza/1.0"}, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            # Warframe API возвращает voidTrader (ед.ч.), не voidTraders
            baro = data.get('voidTrader') or {}
            if baro:
                baro['location_ru'] = translate_baro_location(baro.get('location'))
                inventory = baro.get('inventory') or []
                for item in inventory:
                    raw_name = item.get('item') or item.get('name') or ''
                    item['name_ru'] = translate_item(raw_name)
            # Названия ротации Дувири переводим сразу, чтобы не гонять
            # на сайт словарь из 15 тысяч предметов
            duviri = data.get('duviriCycle') or {}
            for group in duviri.get('choices') or []:
                group['choices_ru'] = [translate_item(name) for name in (group.get('choices') or [])]
            # Небольшие словари для подписей циклов
            data['i18n'] = {
                'cycles': CYCLE_TRANSLATIONS,
                'duviriStates': DUVIRI_STATE_TRANSLATIONS,
            }
            return jsonify(data)
    except Exception as e:
        pass
    return jsonify({'error': 'Не удалось получить данные Warframe'}), 500

@app.route('/api/warframe/baro')
@login_required
def api_baro():
    try:
        resp = requests.get(config.WARFRAME_API, headers={"User-Agent": "ArasakaPlaza/1.0"}, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            baro = data.get('voidTrader', {}) or {}
            if baro:
                baro['location_ru'] = translate_baro_location(baro.get('location'))
                for item in baro.get('inventory') or []:
                    raw_name = item.get('item') or item.get('name') or ''
                    item['name_ru'] = translate_item(raw_name)
            return jsonify(baro)
    except Exception:
        pass
    return jsonify({'error': 'Не удалось получить данные Баро'}), 500


# ==================== WEB PUSH (уведомления о Баро) ====================

@app.route('/api/push/config')
@login_required
def api_push_config():
    keys = baro_push.get_vapid_keys()
    return jsonify({
        'enabled': bool(baro_push.WEBPUSH_AVAILABLE and keys),
        'vapidPublicKey': (keys or {}).get('public', ''),
        'siteUrl': baro_push.SITE_URL,
    })


@app.route('/api/push/subscribe', methods=['POST'])
@login_required
def api_push_subscribe():
    body = request.get_json(silent=True) or {}
    subscription = body.get('subscription')
    minutes = body.get('minutes', 30)
    try:
        result = baro_push.upsert_subscription(
            subscription,
            minutes_before=minutes,
            user_id=session.get('user_id'),
            user_agent=request.headers.get('User-Agent', ''),
        )
        return jsonify({'ok': True, **result})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.exception('Ошибка сохранения push-подписки')
        return jsonify({'error': 'Не удалось сохранить подписку'}), 500


@app.route('/api/push/unsubscribe', methods=['POST'])
@login_required
def api_push_unsubscribe():
    body = request.get_json(silent=True) or {}
    endpoint = body.get('endpoint') or (body.get('subscription') or {}).get('endpoint')
    baro_push.delete_subscription(endpoint)
    return jsonify({'ok': True})


@app.route('/api/push/settings', methods=['POST'])
@login_required
def api_push_settings():
    body = request.get_json(silent=True) or {}
    endpoint = body.get('endpoint')
    if not endpoint:
        return jsonify({'error': 'Не указана подписка'}), 400
    minutes = baro_push.update_subscription_minutes(endpoint, body.get('minutes', 30))
    return jsonify({'ok': True, 'minutes': minutes})


@app.route('/api/push/test', methods=['POST'])
@login_required
def api_push_test():
    body = request.get_json(silent=True) or {}
    endpoint = body.get('endpoint')
    sub = baro_push.get_subscription(endpoint) if endpoint else None
    if not sub:
        return jsonify({'error': 'Подписка не найдена. Сначала включите уведомления.'}), 404
    try:
        baro_push.send_push(
            sub,
            'Проверка уведомлений Ordis',
            'Push-уведомления работают! О прибытии Баро Ки\'Тира сообщим заранее.',
            tag='baro-test',
            ttl=300,
        )
        return jsonify({'ok': True})
    except Exception as e:
        logger.warning('Тестовый push не отправлен: %s', e)
        return jsonify({'error': 'Не удалось отправить тестовое уведомление'}), 502

@app.route('/api/bot/status')
@login_required
def api_bot_status():
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get('https://discord.com/api/users/@me', headers=headers, timeout=5)
        if resp.status_code == 200:
            return jsonify({'online': True, 'user': resp.json()})
    except Exception:
        pass
    return jsonify({'online': False})

@app.route('/api/roles/update', methods=['POST'])
@login_required
@permission_required('roles_manage')
def api_roles_update():
    data = request.json or {}
    raw_user = data.get('user_id') or data.get('nickname')
    new_role = data.get('role')

    if not raw_user or new_role not in config.ROLE_NAMES:
        return jsonify({'error': 'Укажите пользователя и роль'}), 400

    user_id, resolve_error, resolved_user = resolve_user_ref(raw_user)
    if resolve_error:
        return jsonify({'error': resolve_error}), 400

    # Только founder может менять роли на founder/cofounder
    if session.get('role') != 'founder' and new_role in ('founder', 'cofounder'):
        return jsonify({'error': 'Недостаточно прав'}), 403
    
    # Сохраняем роль в БД (персистентно)
    try:
        db = Database()
        if new_role == 'user':
            db.remove_site_role(user_id)
        else:
            db.set_site_role(user_id, new_role)
    except Exception as e:
        logging.error(f"Не удалось сохранить роль в БД: {e}")
    
    # Также сохраняем в config.SITE_ROLES для текущей сессии
    config.SITE_ROLES[str(user_id)] = new_role
    
    # Логируем изменение роли на сайте
    logs_manager.log_site_action(
        action='Изменение роли пользователя',
        description=f'Пользователь {user_id} получил роль {new_role}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    return jsonify({'success': True})

@app.route('/api/roles/permissions', methods=['POST'])
@login_required
def api_roles_permissions():
    """Обновить права роли (только для founder)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Недостаточно прав'}), 403
    
    data = request.json
    role_name = data.get('role')
    permissions = data.get('permissions', {})
    
    if not role_name:
        return jsonify({'error': 'Укажите название роли'}), 400
    
    if role_name not in config.ROLE_PERMISSIONS:
        return jsonify({'error': 'Роль не найдена'}), 404
    
    # Обновляем права
    for perm, value in permissions.items():
        config.ROLE_PERMISSIONS[role_name][perm] = bool(value)
    
    return jsonify({'success': True})

@app.route('/api/permissions/check', methods=['POST'])
@login_required
def api_permissions_check():
    """Проверяет, есть ли у текущего пользователя указанное право"""
    data = request.json
    permission = data.get('permission', '')
    user_id = session.get('user_id')
    if not permission:
        return jsonify({'has_permission': False}), 400
    result = has_permission(user_id, permission)
    return jsonify({'has_permission': result})

@app.route('/api/roles/delete', methods=['POST'])
@login_required
def api_roles_delete():
    """Удалить роль (только для founder)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Только основатель может удалять роли'}), 403
    
    data = request.json
    role_name = data.get('role_name', '').strip().lower()
    
    if not role_name:
        return jsonify({'error': 'Укажите название роли'}), 400
    
    if role_name not in config.ROLE_PERMISSIONS:
        return jsonify({'error': 'Роль не найдена'}), 404
    
    # Нельзя удалить базовые роли и founder
    if role_name in ('user', 'founder', 'cofounder', 'admin', 'recruiter'):
        return jsonify({'error': 'Нельзя удалить базовую роль'}), 400
    
    # Удаляем роль
    del config.ROLE_PERMISSIONS[role_name]
    del config.ROLE_NAMES[role_name]
    
    # Сбрасываем пользователей с этой ролью на 'user'
    try:
        db = Database()
        site_roles = db.get_site_roles()
        for uid, role in list(site_roles.items()):
            if role == role_name:
                db.remove_site_role(uid)
    except Exception as e:
        logging.error(f"Не удалось сбросить роли пользователей: {e}")
    
    logs_manager.log_site_action(
        action='Удаление роли',
        description=f'Пользователь {session.get("username")} удалил роль {role_name}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    return jsonify({'success': True})

@app.route('/api/roles/create', methods=['POST'])
@login_required
def api_roles_create():
    """Создать новую роль (только для founder)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Недостаточно прав'}), 403
    
    data = request.json
    role_name = data.get('role_name', '').strip().lower()
    role_display = data.get('role_display', '').strip()
    permissions = data.get('permissions', {})
    
    if not role_name or not role_display:
        return jsonify({'error': 'Укажите название и отображаемое имя роли'}), 400
    
    if role_name in config.ROLE_PERMISSIONS:
        return jsonify({'error': 'Такая роль уже существует'}), 400
    
    # Создаём роль с правами
    config.ROLE_PERMISSIONS[role_name] = {
        'dashboard': permissions.get('dashboard', True),
        'members_view_own': permissions.get('members_view_own', True),
        'members_view_all': permissions.get('members_view_all', False),
        'members_edit': permissions.get('members_edit', False),
        'logs_view': permissions.get('logs_view', False),
        'commands_use': permissions.get('commands_use', False),
        'members_kick_ban': permissions.get('members_kick_ban', False),
        'timers_view': permissions.get('timers_view', True),
        'roles_manage': permissions.get('roles_manage', False),
        'settings_manage': permissions.get('settings_manage', False),
        'questionnaires_view': permissions.get('questionnaires_view', False),
        'rules_edit': permissions.get('rules_edit', False),
    }
    
    config.ROLE_NAMES[role_name] = role_display
    
    return jsonify({'success': True})

@app.route('/api/members/add', methods=['POST'])
@login_required
def api_member_add():
    """Ручное добавление пользователя по нику или Discord ID (только founder/cofounder)."""
    user_role = session.get('role', 'user')
    if user_role not in ('founder', 'cofounder'):
        return jsonify({'error': 'Недостаточно прав'}), 403

    data = request.json or {}
    raw_user = data.get('user_id') or data.get('nickname') or data.get('query')

    user_id, resolve_error, resolved_user = resolve_user_ref(raw_user)
    if resolve_error:
        return jsonify({'error': resolve_error}), 400
    if not user_id.isdigit():
        return jsonify({'error': 'Введите корректный никнейм или Discord ID'}), 400

    db = load_database()
    if user_id in db:
        return jsonify({'error': 'Пользователь уже есть в базе данных'}), 400

    # Пытаемся получить информацию из Discord
    nickname = (resolved_user or {}).get('nickname', '')
    if nickname == user_id:
        nickname = ''
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        resp = requests.get(
            f'https://discord.com/api/guilds/{config.GUILD_ID}/members/{user_id}',
            headers=headers,
            timeout=10
        )
        if resp.status_code == 200:
            member_data = resp.json()
            nickname = member_data.get('nick') or member_data.get('user', {}).get('username', '') or nickname
    except Exception as e:
        logging.warning(f"Не удалось получить данные участника {user_id} из Discord: {e}")
    
    # Создаём запись в БД
    new_user = {
        'nickname': nickname,
        'level': 1,
        'xp': 0,
        'position': '',
        'subdivision': '',
        'warns': [],
        'banned': False,
        'joined_at': datetime.now().strftime('%d.%m.%Y'),
    }

    db_instance = get_db()
    # get_user создаёт запись с дефолтами, если её ещё нет
    db_instance.get_user(user_id, joined_at=new_user['joined_at'])
    db_instance.update_user(user_id, **new_user)
    _invalidate_user_index()
    
    # Логируем
    logs_manager.log_site_action(
        action='Добавление участника',
        description=f'Добавлен участник {user_id} ({nickname}) вручную',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    return jsonify({'success': True, 'message': f'Участник {user_id} добавлен', 'nickname': nickname})

@app.route('/api/members/update', methods=['POST'])
@login_required
@permission_required('members_edit')
def api_member_update():
    data = request.json
    user_id = data.get('user_id')
    
    if not user_id:
        return jsonify({'error': 'Укажите ID пользователя'}), 400
    
    db = load_database()
    if str(user_id) not in db:
        return jsonify({'error': 'Пользователь не найден'}), 404
    
    allowed_fields = ['nickname', 'position', 'subdivision', 'level', 'xp']
    update_data = {k: v for k, v in data.items() if k in allowed_fields and k != 'user_id'}
    
    # Логируем изменения
    changed_fields = ', '.join([f'{k}={v}' for k, v in update_data.items() if db[str(user_id)].get(k) != v])
    if changed_fields:
        logs_manager.log_site_action(
            action='Редактирование участника',
            description=f'Изменены поля у {user_id}: {changed_fields}',
            user_id=session.get('user_id', ''),
            user_name=session.get('username', 'Неизвестный')
        )
    
    db[str(user_id)].update(update_data)
    save_database(db)
    
    # Синхронизация ника с Discord сервером
    nickname = update_data.get('nickname')
    if nickname:
        try:
            headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}', 'Content-Type': 'application/json'}
            discord_resp = requests.patch(
                f'https://discord.com/api/guilds/{config.GUILD_ID}/members/{user_id}',
                headers=headers,
                json={'nick': nickname[:32]},  # Максимум 32 символа для ника
                timeout=10
            )
            if discord_resp.status_code == 200 or discord_resp.status_code == 204:
                logging.info(f"Участник {user_id}: ник изменён на '{nickname}' через API")
            else:
                logging.warning(f"Не удалось изменить ник {user_id}: {discord_resp.status_code} - {discord_resp.text}")
        except Exception as e:
            logging.warning(f"Ошибка при смене ника через Discord API: {e}")
    
    return jsonify({'success': True})

@app.route('/api/execute', methods=['POST'])
@login_required
@permission_required('commands_use')
def api_execute_command():
    """Записывает команду для выполнения ботом"""
    data = request.json
    command = data.get('command', '').strip()
    channel_id = data.get('channel_id')
    
    if not command:
        return jsonify({'error': 'Укажите команду'}), 400
    
    # Добавляем подпись кто выполнил
    username = session.get('username', 'Неизвестный')
    
    # Логируем выполнение команды
    logs_manager.log_site_action(
        action='Выполнение команды',
        description=f'Команда: {command}',
        user_id=session.get('user_id', ''),
        user_name=username
    )
    
    # Записываем команду в очередь PostgreSQL — бот заберёт её сам
    try:
        get_db().add_pending_command(
            command=command,
            channel_id=channel_id or config.LOG_CHANNEL_ID,
            executor=username,
            executor_id=session.get('user_id', ''),
        )
    except Exception as e:
        logging.error(f"Не удалось записать команду в очередь: {e}")
        return jsonify({'error': 'Ошибка записи команды'}), 500
    
    return jsonify({'success': True, 'message': 'Команда отправлена боту на выполнение'})

def parse_discord_ids(raw_ids):
    """Парсит список Discord ID из строки или массива. Возвращает (ids, error)."""
    if isinstance(raw_ids, list):
        parts = raw_ids
    elif isinstance(raw_ids, str):
        parts = re.split(r'[\s,;]+', raw_ids.strip())
    else:
        return [], 'Некорректный список ID'

    ids = []
    seen = set()
    for part in parts:
        part = str(part).strip().strip('<@!>')
        if not part:
            continue
        if not part.isdigit() or len(part) > 20:
            return [], f'Некорректный Discord ID: {part}'
        if part in seen:
            continue
        seen.add(part)
        ids.append(part)
        if len(ids) > 100:
            return [], 'Можно указать не более 100 ID'

    if not ids:
        return [], 'Укажите хотя бы один Discord ID'
    return ids, None


def resolve_user_refs(raw_ids):
    """Разбирает список ID/упоминаний/никнеймов и возвращает (ids, error).

    Сначала пытается разобрать строку как список ID (старый формат).
    Если встречаются ники, каждый элемент резолвится через единый поиск.
    """
    if isinstance(raw_ids, list):
        parts = [str(part).strip() for part in raw_ids if str(part).strip()]
    else:
        text = str(raw_ids or '').strip()
        if not text:
            return [], 'Укажите хотя бы одного пользователя'
        # Старый формат: ID через пробел/запятую/точку с запятой.
        ids, error = parse_discord_ids(text)
        if error is None:
            return ids, None
        # Формат с никами: по одному в строке или через запятую.
        parts = [part.strip() for part in re.split(r'[\n,;]+', text) if part.strip()]

    if not parts:
        return [], 'Укажите хотя бы одного пользователя'

    ids = []
    seen = set()
    for part in parts:
        user_id, resolve_error, _ = resolve_user_ref(part)
        if resolve_error:
            return [], resolve_error
        if user_id in seen:
            continue
        seen.add(user_id)
        ids.append(user_id)
        if len(ids) > 100:
            return [], 'Можно указать не более 100 пользователей'

    if not ids:
        return [], 'Укажите хотя бы одного пользователя'
    return ids, None

@app.route('/api/moderation/discord', methods=['POST'])
@login_required
@permission_required('members_kick_ban')
def api_discord_moderation():
    """Ставит в очередь боту кик/бан участников Discord по списку ID."""
    data = request.json or {}
    action = str(data.get('action', '')).strip().lower()
    if action not in ('kick', 'ban'):
        return jsonify({'error': 'Действие должно быть kick или ban'}), 400

    ids, error = resolve_user_refs(data.get('user_ids'))
    if error:
        return jsonify({'error': error}), 400

    reason = str(data.get('reason', '')).replace('\r', ' ').replace('\n', ' ').strip()
    if not reason:
        return jsonify({'error': 'Укажите причину'}), 400
    reason = reason[:500]

    username = session.get('username', 'Неизвестный')
    command = f"webmod {action} {','.join(ids)} | {reason}"

    logs_manager.log_site_action(
        action=f'Discord {action}',
        description=f'ID: {", ".join(ids)} | Причина: {reason}',
        user_id=session.get('user_id', ''),
        user_name=username
    )

    try:
        get_db().add_pending_command(
            command=command,
            channel_id=config.LOG_CHANNEL_ID,
            executor=username,
            executor_id=session.get('user_id', ''),
        )
    except Exception as e:
        logging.error(f"Не удалось поставить кик/бан в очередь: {e}")
        return jsonify({'error': 'Ошибка записи команды'}), 500

    return jsonify({
        'success': True,
        'message': f'Команда на {action} отправлена боту: {len(ids)} чел.',
        'count': len(ids),
    })

@app.route('/api/logs')
@login_required
@permission_required('logs_view')
def api_logs():
    """Получает логи из локального logs.json с фильтрацией и пагинацией"""
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    log_type = request.args.get('type', 'all')
    user_filter = request.args.get('user_id', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()

    # Если в фильтре ник, а не ID — резолвим его, чтобы точнее отфильтровать логи.
    # Если ник неоднозначен/не найден, оставляем строку: logs_manager ищет по author_name.
    if user_filter and not user_filter.isdigit():
        resolved_id, _, _ = resolve_user_ref(user_filter)
        if resolved_id:
            user_filter = resolved_id

    try:
        # Получаем логи из локального хранилища
        result = logs_manager.get_logs(
            page=page,
            per_page=per_page,
            log_type=log_type,
            user_filter=user_filter,
            date_from=date_from,
            date_to=date_to
        )
        
        # Обогащаем данные для отображения
        discord_nicks = fetch_discord_members()
        discord_channels = fetch_discord_channels()
        
        for log_entry in result['logs']:
            # Если source = 'site', то у нас уже есть author_name
            # Если source = 'discord', можем попробовать заменить ID на ник
            if log_entry['source'] == 'discord':
                if log_entry['author_id'] and log_entry['author_id'] in discord_nicks:
                    log_entry['author_name'] = discord_nicks[log_entry['author_id']]
        
        return jsonify({
            'logs': result['logs'],
            'page': result['page'],
            'per_page': result['per_page'],
            'total': result['total'],
            'total_pages': result['total_pages'],
            'channel_name': 'Локальные логи',
        })
        
    except Exception as e:
        logging.error(f"Ошибка при получении логов: {e}")
        return jsonify({'error': str(e), 'logs': [], 'page': 1, 'total_pages': 0, 'total': 0}), 500

@app.route('/api/logs/action', methods=['POST'])
@login_required
def api_log_action():
    """Логирует действие на сайте"""
    data = request.json
    action = data.get('action', 'Действие')
    description = data.get('description', '')
    
    logs_manager.log_site_action(
        action=action,
        description=description,
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    return jsonify({'success': True})

@app.route('/api/questionnaires')
@login_required
def api_questionnaires():
    """Получает анкеты рекрутинга из database.json с пагинацией"""
    user_id = session.get('user_id')
    if not has_permission(user_id, 'questionnaires_view') and not has_permission(user_id, 'logs_view'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 10
    search = request.args.get('search', '').strip().lower()
    search_user_id = request.args.get('user_id', '').strip()

    db = load_database()
    try:
        _, user_by_id = _build_user_index()
    except Exception:
        user_by_id = {}

    questionnaires = []
    for uid, data in list(db.items()):
        # Пропускаем системные ключи (начинаются с _)
        if uid.startswith('_'):
            continue
        if search_user_id and uid != search_user_id:
            continue

        nickname = (user_by_id.get(uid) or {}).get('nickname') or data.get('nickname') or ''
        index_item = user_by_id.get(uid) or {}
        avatar = str(index_item.get('avatar') or data.get('avatar') or '0')
        level = _safe_int(index_item.get('level'), _safe_int(data.get('level'), 1)) or 1

        q = data.get('questionnaire')
        if q and isinstance(q, dict):
            # Копируем анкету, добавляем ник и ID
            q_copy = {}
            for k, v in q.items():
                q_copy[k] = str(v) if v is not None else ''
            q_copy['nickname'] = nickname or ''
            q_copy['user_id'] = uid
            q_copy['avatar'] = avatar
            q_copy['level'] = level
            questionnaires.append(q_copy)
        elif q and isinstance(q, str):
            # На случай если анкета — строка JSON
            try:
                q_parsed = json.loads(q)
                q_parsed['nickname'] = nickname or ''
                q_parsed['user_id'] = uid
                q_parsed['avatar'] = avatar
                q_parsed['level'] = level
                questionnaires.append(q_parsed)
            except Exception:
                pass

    # Поиск по нику/ID и полям анкеты — по всей выборке, а не только по странице
    if search:
        search_keys = get_search_keys()
        filtered = []
        for item in questionnaires:
            haystack = ' '.join(
                str(item.get(key, '')) for key in search_keys
            ).lower()
            if search in haystack:
                filtered.append(item)
        questionnaires = filtered

    # Сортируем по дате заполнения (новые сверху).
    # Нельзя сравнивать строки вида DD.MM.YYYY: тогда 29.11 окажется выше 05.12.
    def _filled_at_key(item):
        value = str(item.get('filled_at', '') or '').strip()
        for fmt in ('%d.%m.%Y %H:%M', '%d.%m.%Y %H:%M:%S', '%d.%m.%Y'):
            try:
                return datetime.strptime(value, fmt)
            except Exception:
                continue
        return datetime.min

    questionnaires.sort(key=_filled_at_key, reverse=True)
    latest_item = max(questionnaires, key=_filled_at_key, default=None)
    latest_filled_at = latest_item.get('filled_at', '') if latest_item else ''

    # Сколько анкет заполнено за последние 7 дней (для статистики на сайте)
    now = datetime.now()
    new_total = 0
    for item in questionnaires:
        try:
            filled = datetime.strptime(str(item.get('filled_at', ''))[:10], '%d.%m.%Y')
        except Exception:
            continue
        if 0 <= (now - filled).days < 7:
            new_total += 1

    total = len(questionnaires)
    total_pages = max(1, (total + per_page - 1) // per_page)
    start = (page - 1) * per_page
    end = start + per_page

    return jsonify({
        'questionnaires': questionnaires[start:end],
        'page': page,
        'per_page': per_page,
        'total': total,
        'total_pages': total_pages,
        'new_total': new_total,
        'latest_filled_at': latest_filled_at,
        'fields': [
            {
                'key': q['key'],
                'label': q['label'],
                'icon': q['icon'],
                'category': q.get('category', 'clan'),
                'type': q.get('type', 'text'),
                'display': q.get('display', 'text'),
                'primary': bool(q.get('primary')),
            }
            for q in get_questions()
        ],
        'categories': QUESTIONNAIRE_CATEGORIES,
    })


@app.route('/api/questionnaire/config', methods=['GET'])
@login_required
def api_questionnaire_config_get():
    """Текущая конфигурация анкеты для конструктора."""
    if not has_permission(session.get('user_id'), 'questionnaire_edit'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    return jsonify({
        'questions': get_questions(force=True),
        'categories': QUESTIONNAIRE_CATEGORIES,
    })


@app.route('/api/questionnaire/config', methods=['POST'])
@login_required
def api_questionnaire_config_save():
    """Сохраняет вопросы анкеты, отредактированные на сайте."""
    if not has_permission(session.get('user_id'), 'questionnaire_edit'):
        return jsonify({'error': 'Доступ запрещён'}), 403

    data = request.get_json(silent=True) or {}
    questions = data.get('questions')
    try:
        saved = save_questions(questions, updated_by=session.get('username', 'Неизвестный'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logging.error(f"Не удалось сохранить вопросы анкеты: {e}")
        return jsonify({'error': 'Не удалось сохранить вопросы. Попробуйте ещё раз.'}), 500

    logs_manager.log_site_action(
        action='Изменение анкеты рекрута',
        description=f'Вопросов в анкете: {len(saved)}',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    return jsonify({'success': True, 'questions': saved})

@app.route('/api/leaderboard')
@login_required
def api_leaderboard():
    """Возвращает таблицу лидеров для отображения на сайте"""
    db = load_database()
    try:
        _, user_by_id = _build_user_index()
    except Exception:
        user_by_id = {}

    users = []
    for uid, data in db.items():
        info = user_by_id.get(uid) or {}
        nickname = info.get('nickname') or data.get('nickname') or 'Неизвестно'
        avatar = info.get('avatar') or data.get('avatar') or '0'
        users.append({
            'id': uid,
            'nickname': nickname,
            'avatar': avatar,
            'level': int(data.get('level', 1)) if data.get('level') is not None else 1,
            'xp': int(data.get('xp', 0)) if data.get('xp') is not None else 0,
            'position': data.get('position', ''),
            'subdivision': data.get('subdivision', ''),
        })
    
    # Сортируем по уровню (по убыванию), затем по опыту
    users.sort(key=lambda x: (x['level'], x['xp']), reverse=True)
    
    return jsonify(users[:100])  # Топ-100

# ==================== ANNOUNCEMENTS API ====================

@app.route('/api/announcements')
@login_required
def api_announcements_get():
    """Загружает объявления из канала объявлений Discord"""
    try:
        headers = {'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}'}
        channel_id = config.ANNOUNCEMENT_CHANNEL_ID
        
        # Получаем последние 50 сообщений из канала
        resp = requests.get(
            f'https://discord.com/api/channels/{channel_id}/messages',
            headers=headers,
            params={'limit': 50},
            timeout=10
        )
        
        if resp.status_code != 200:
            return jsonify({'error': 'Не удалось загрузить объявления', 'announcements': []}), 500
        
        messages = resp.json()
        # Получаем pinned messages
        pinned_resp = requests.get(
            f'https://discord.com/api/channels/{channel_id}/pins',
            headers=headers,
            timeout=10
        )
        pinned_ids = set()
        if pinned_resp.status_code == 200:
            for pm in pinned_resp.json():
                pinned_ids.add(pm['id'])
        
        announcements = []
        for msg in messages:
            author = msg.get('author', {})
            content = msg.get('content', '')
            # Пропускаем пустые и embed-only сообщения
            if not content.strip() and not msg.get('embeds'):
                continue
            
            # Извлекаем заголовок (первая строка с **жирным** или до первого переноса)
            title = ''
            text = content
            msg_embeds = msg.get('embeds') or []
            if not content.strip() and msg_embeds:
                # Сообщение только с embed (например, анонс изменений правил)
                first = msg_embeds[0]
                title = (first.get('title') or '').strip()
                text = (first.get('description') or '').strip()
                extra = []
                for field in first.get('fields') or []:
                    fname = (field.get('name') or '').strip()
                    fvalue = (field.get('value') or '').strip()
                    if fname and fvalue:
                        extra.append(f"**{fname}**: {fvalue}")
                    elif fvalue:
                        extra.append(fvalue)
                if extra:
                    text = (text + '\n\n' if text else '') + '\n'.join(extra)
            else:
                lines = content.strip().split('\n', 1)
                if lines and lines[0].startswith('**') and lines[0].endswith('**'):
                    title = lines[0].strip('*')
                    text = lines[1] if len(lines) > 1 else ''
                elif lines and '**' in lines[0]:
                    # Первая строка может содержать заголовок без маркдауна
                    title = lines[0].strip()
                    text = lines[1] if len(lines) > 1 else ''
            
            announcements.append({
                'id': msg['id'],
                'message_id': msg['id'],
                'title': title,
                'content': text or content,
                'author_id': author.get('id', ''),
                'author_name': author.get('username', 'Неизвестный'),
                'author_avatar': author.get('avatar', ''),
                'timestamp': msg.get('timestamp', ''),
                'pinned': msg['id'] in pinned_ids,
                'has_embeds': len(msg.get('embeds', [])) > 0,
                'embeds': [{'title': e.get('title', ''), 'description': e.get('description', '')} for e in msg.get('embeds', [])[:3]],
            })
        
        return jsonify({'announcements': announcements})
    except Exception as e:
        logging.error(f"[Announcements] Ошибка: {e}")
        return jsonify({'error': str(e), 'announcements': []}), 500

@app.route('/api/announcements/post', methods=['POST'])
@login_required
def api_announcements_post():
    """Публикует объявление в канал объявлений"""
    # Проверяем права: admin+
    user_role = session.get('role', 'user')
    if user_role not in ('admin', 'cofounder', 'founder'):
        return jsonify({'error': 'Только администрация может публиковать объявления'}), 403
    
    data = request.json
    title = data.get('title', '').strip()
    content = data.get('content', '').strip()
    pin = data.get('pin', True)
    
    if not content:
        return jsonify({'error': 'Введите текст объявления'}), 400
    
    # Формируем сообщение для Discord
    message = ''
    if title:
        message += f'**{title}**\n\n'
    message += content

    # Добавляем подпись
    username = session.get('username', 'Неизвестный')
    message += f'\n\n— {username}'

    # Discord не примет сообщение длиннее 2000 символов.
    if len(message) > 2000:
        return jsonify({
            'error': f'Слишком длинное объявление: {len(message)}/2000 символов. Сократите текст.'
        }), 400

    try:
        headers = {
            'Authorization': f'Bot {config.DISCORD_BOT_TOKEN}',
            'Content-Type': 'application/json',
        }
        channel_id = config.ANNOUNCEMENT_CHANNEL_ID
        
        resp = requests.post(
            f'https://discord.com/api/channels/{channel_id}/messages',
            headers=headers,
            json={'content': message},
            timeout=10
        )
        
        if resp.status_code != 200:
            error_data = resp.json()
            return jsonify({'error': f'Ошибка Discord API: {error_data.get("message", resp.text)}'}), 500
        
        msg_data = resp.json()
        message_id = msg_data.get('id')
        
        # Если нужно закрепить
        if pin and message_id:
            try:
                requests.put(
                    f'https://discord.com/api/channels/{channel_id}/pins/{message_id}',
                    headers=headers,
                    timeout=5
                )
            except Exception as e:
                logging.warning(f"[Announcements] Не удалось закрепить: {e}")
        
        # Логируем
        logs_manager.log_site_action(
            action='Публикация объявления',
            description=f'Пользователь {username} опубликовал объявление' + (f' "{title[:50]}"' if title else ''),
            user_id=session.get('user_id', ''),
            user_name=username
        )
        
        return jsonify({'success': True, 'message_id': message_id})
    except Exception as e:
        logging.error(f"[Announcements] Ошибка публикации: {e}")
        return jsonify({'error': str(e)}), 500

# ==================== GLOBAL SEARCH API ====================

@app.route('/api/search')
@login_required
def api_search():
    """Глобальный поиск по участникам, логам и анкетам"""
    query = request.args.get('q', '').strip().lower()
    if len(query) < 2:
        return jsonify({'results': []})
    
    results = []
    
    # Поиск по участникам (presence_cache -> users -> Discord)
    try:
        for item in _search_users(query, limit=10, only_db=True):
            uid = item['id']
            results.append({
                'type': 'member',
                'title': item.get('nickname') or uid,
                'subtitle': f'Уровень {item.get("level", 1)} • {uid}',
                'url': f'/member/{uid}'
            })
    except Exception:
        pass
    
    # Поиск по логам
    try:
        logs_result = logs_manager.get_logs(page=1, per_page=100)
        for log in logs_result.get('logs', []):
            desc = log.get('description', '').lower()
            author = log.get('author_name', '').lower()
            action = log.get('action', '').lower()
            if query in desc or query in author or query in action:
                results.append({
                    'type': 'log',
                    'title': log.get('action', 'Действие'),
                    'subtitle': log.get('description', '')[:80],
                    'url': '/logs'
                })
    except Exception:
        pass
    
    # Ограничиваем результаты
    return jsonify({'results': results[:15]})

# ==================== ANTILEAK PAGE ====================

@app.route('/antileak')
@login_required
@permission_required('antileak_view')
def antileak_page():
    return render_template('antileak.html', role=session.get('role', 'user'))

@app.route('/api/antileak/alerts')
@login_required
@permission_required('antileak_view')
def api_antileak_alerts():
    """Получить все алерты антилива"""
    try:
        alerts = get_db().get_antileak_alerts()
        
        # Обогащаем данные — подтягиваем ники из Discord
        discord_nicks = fetch_discord_members()
        for alert in alerts:
            uid = alert.get('user_id', '')
            if uid in discord_nicks:
                alert['username'] = discord_nicks[uid]
        
        return jsonify({'alerts': alerts})
    except Exception as e:
        logging.error(f"Ошибка загрузки алертов антилива: {e}")
        return jsonify({'alerts': [], 'error': str(e)}), 500

@app.route('/api/antileak/resolve', methods=['POST'])
@login_required
@permission_required('antileak_view')
def api_antileak_resolve():
    """Подтвердить или отклонить алерт антилива.

    Решение пишется в очередь antileak_actions — бот подбирает его сам
    (сайт НЕ дёргает Discord REST напрямую).
    """
    data = request.json
    alert_id = data.get('alert_id')
    action = data.get('action')  # 'confirm' или 'reject'

    if not alert_id or action not in ('confirm', 'reject'):
        return jsonify({'error': 'Неверные параметры'}), 400

    db = get_db()
    try:
        target_alert = db.get_antileak_alert(alert_id)

        if not target_alert:
            return jsonify({'error': 'Алерт не найден'}), 404

        if target_alert['status'] != 'pending':
            return jsonify({'error': 'Алерт уже обработан'}), 400

        # Обновляем статус в PostgreSQL
        target_alert = db.resolve_antileak_alert(
            alert_id,
            'confirmed' if action == 'confirm' else 'rejected',
            session.get('username', 'Неизвестный'),
        )

        # Ставим решение в очередь — бот исполнит его сам
        db.add_antileak_action(
            action,
            payload={'alert_id': alert_id, 'alert': target_alert},
            created_by=session.get('username', 'Неизвестный'),
            alert_id=alert_id,
        )
        logging.info(f"[AntiLeak] Решение '{action}' по алерту #{alert_id} "
                     f"поставлено в очередь (автор: {session.get('username')})")

        # Логируем
        logs_manager.log_site_action(
            action='🛡️ Антилив — Решение',
            description=(
                f'Основатель {session.get("username")} '
                f'{"подтвердил" if action == "confirm" else "отклонил"} '
                f'алерт #{alert_id} (пользователь {target_alert.get("username")})'
            ),
            user_id=session.get('user_id', ''),
            user_name=session.get('username', 'Неизвестный')
        )

        return jsonify({
            'success': True,
            'status': target_alert['status'],
            'message': 'Алерт подтверждён' if action == 'confirm'
                       else 'Алерт отклонён, бот восстановит роли'
        })

    except Exception as e:
        logging.error(f"Ошибка resolve антилив: {e}")
        return jsonify({'error': str(e)}), 500

# ==================== BOT ERRORS PAGE ====================

@app.route('/bot-errors')
@login_required
def bot_errors_page():
    """Страница логов ошибок бота (только для основателя)"""
    if session.get('role') != 'founder':
        abort(403)
    return render_template('bot_errors.html', role=session.get('role', 'user'))

@app.route('/api/bot-errors')
@login_required
def api_bot_errors():
    """Получить логи ошибок бота (только для основателя)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Доступ запрещён'}), 403
    
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    error_type = request.args.get('type', 'all')
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    
    try:
        result = bot_errors_manager.get_errors(
            page=page,
            per_page=per_page,
            error_type=error_type,
            date_from=date_from,
            date_to=date_to
        )
        return jsonify(result)
    except Exception as e:
        logging.error(f"Ошибка при получении ошибок бота: {e}")
        return jsonify({'error': str(e), 'errors': [], 'page': 1, 'total_pages': 0, 'total': 0}), 500

@app.route('/api/bot-errors/stats')
@login_required
def api_bot_errors_stats():
    """Статистика по ошибкам бота (только для основателя)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Доступ запрещён'}), 403
    return jsonify(bot_errors_manager.get_stats())

@app.route('/api/bot-errors/clear', methods=['POST'])
@login_required
def api_bot_errors_clear():
    """Очистить все логи ошибок бота (только для основателя)"""
    if session.get('role') != 'founder':
        return jsonify({'error': 'Доступ запрещён'}), 403
    
    bot_errors_manager.clear_errors()
    
    logs_manager.log_site_action(
        action='Очистка логов ошибок бота',
        description='Основатель очистил все логи ошибок бота',
        user_id=session.get('user_id', ''),
        user_name=session.get('username', 'Неизвестный')
    )
    
    return jsonify({'success': True, 'message': 'Логи ошибок бота очищены'})

# ==================== ERROR HANDLERS ====================

@app.errorhandler(403)
def forbidden(e):
    return render_template('error.html', code=403, message='Доступ запрещён'), 403

@app.errorhandler(404)
def not_found(e):
    return render_template('error.html', code=404, message='Страница не найдена'), 404

@app.errorhandler(500)
def internal_error(e):
    logging.error(f"Internal Server Error: {e}")
    return render_template('error.html', code=500, message='Внутренняя ошибка сервера'), 500

# ==================== MAIN ====================

if __name__ == '__main__':
    # debug=False — без reloader (reloader держит два копии процесса = двойная память)
    app.run(debug=False, host='0.0.0.0', port=3000)