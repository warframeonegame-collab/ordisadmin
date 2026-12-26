"""Web Push (VAPID) для уведомлений о прибытии Баро Ки'Тира.

Работает даже при закрытой вкладке/приложении: браузер оформляет подписку
через Service Worker, сервер хранит подписки в PostgreSQL (или JSON-файле,
если PG_DSN не задан) и в фоне отправляет push в нужное время.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from config import DATA_DIR, PG_DSN
from utils.warframe_i18n import translate_baro_location

logger = logging.getLogger(__name__)

try:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid
    from py_vapid.utils import b64urlencode
    from pywebpush import WebPushException, webpush
    WEBPUSH_AVAILABLE = True
except ImportError as exc:
    logger.warning("Web Push недоступен (установите pywebpush): %s", exc)
    WEBPUSH_AVAILABLE = False

SITE_URL = os.getenv("SITE_URL", "https://ordis.bothost.tech").rstrip("/")
WARFRAME_API = os.getenv("WARFRAME_API", "https://api.warframestat.us/pc/")
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "mailto:ordis@ordis.bothost.tech")
STATE_FILE = os.path.join(DATA_DIR, "push_state.json")

_LOCK = threading.RLock()
_DISPATCH_LOCK = threading.Lock()
_vapid_cache = None
_pg_ready = False
_last_dispatch_ts = 0.0
_scheduler_started = False


# ---------------------------------------------------------------------- #
# Хранилище (PostgreSQL с резервным JSON-файлом)
# ---------------------------------------------------------------------- #

def _pg_conn():
    if not PG_DSN:
        return None
    try:
        import psycopg2
        conn = psycopg2.connect(PG_DSN)
        conn.autocommit = True
        return conn
    except Exception as e:
        logger.error("Web Push: не удалось подключиться к PostgreSQL: %s", e)
        return None


def _ensure_tables():
    global _pg_ready
    with _LOCK:
        if _pg_ready:
            return
        conn = _pg_conn()
        if conn is None:
            _pg_ready = False
            return
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS push_subscriptions (
                        id SERIAL PRIMARY KEY,
                        endpoint TEXT NOT NULL UNIQUE,
                        p256dh TEXT NOT NULL,
                        auth TEXT NOT NULL,
                        minutes_before INTEGER NOT NULL DEFAULT 30,
                        user_id TEXT,
                        user_agent TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS push_sent (
                        subscription_id INTEGER NOT NULL
                            REFERENCES push_subscriptions(id) ON DELETE CASCADE,
                        event_key TEXT NOT NULL,
                        sent_at TIMESTAMPTZ DEFAULT NOW(),
                        PRIMARY KEY (subscription_id, event_key)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS push_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
            _pg_ready = True
            logger.info("✅ Web Push: таблицы PostgreSQL готовы")
        except Exception as e:
            logger.error("Web Push: ошибка создания таблиц: %s", e)
            _pg_ready = False
        finally:
            conn.close()


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            "vapid": data.get("vapid"),
            "subscriptions": data.get("subscriptions") or {},
            "sent": data.get("sent") or {},
        }
    except Exception:
        return {"vapid": None, "subscriptions": {}, "sent": {}}


def _save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def _clamp_minutes(value):
    try:
        return max(1, min(1440, int(value)))
    except (TypeError, ValueError):
        return 30


# ---------------------------------------------------------------------- #
# VAPID-ключи
# ---------------------------------------------------------------------- #

def _generate_vapid_keys():
    if not WEBPUSH_AVAILABLE:
        return None
    v = Vapid()
    v.generate_keys()
    raw_private = v.private_key.private_numbers().private_value.to_bytes(32, "big")
    private_str = b64urlencode(raw_private).rstrip("=")
    public_bytes = v.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    public_str = b64urlencode(public_bytes).rstrip("=")
    return {"private": private_str, "public": public_str}


def get_vapid_keys():
    """Возвращает VAPID-ключи (создаются один раз и сохраняются между перезапусками)."""
    global _vapid_cache
    with _LOCK:
        if _vapid_cache:
            return _vapid_cache
        env_private = os.getenv("VAPID_PRIVATE_KEY", "").strip()
        env_public = os.getenv("VAPID_PUBLIC_KEY", "").strip()
        if env_private and env_public:
            _vapid_cache = {"private": env_private, "public": env_public}
            return _vapid_cache

        _ensure_tables()
        if _pg_ready:
            conn = _pg_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT value FROM push_settings WHERE key = 'vapid'")
                    row = cur.fetchone()
                    keys = json.loads(row[0]) if row else None
                    if not keys or not keys.get("private"):
                        keys = _generate_vapid_keys()
                        if keys:
                            cur.execute(
                                "INSERT INTO push_settings (key, value) VALUES ('vapid', %s) "
                                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                                (json.dumps(keys),),
                            )
            finally:
                conn.close()
        else:
            state = _load_state()
            keys = state.get("vapid")
            if not keys or not keys.get("private"):
                keys = _generate_vapid_keys()
                if keys:
                    state["vapid"] = keys
                    _save_state(state)
        _vapid_cache = keys
        return keys


# ---------------------------------------------------------------------- #
# Подписки
# ---------------------------------------------------------------------- #

def _valid_endpoint(endpoint):
    if not isinstance(endpoint, str):
        return False
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("https", "http"):
        return False
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
        return False
    return bool(parsed.netloc)


def upsert_subscription(subscription, minutes_before=30, user_id=None, user_agent=None):
    """Сохраняет/обновляет подписку браузера."""
    _ensure_tables()
    endpoint = (subscription or {}).get("endpoint")
    keys = (subscription or {}).get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not _valid_endpoint(endpoint) or not p256dh or not auth:
        raise ValueError("Некорректная подписка браузера")
    minutes = _clamp_minutes(minutes_before)
    user_id = str(user_id) if user_id is not None else None
    user_agent = (user_agent or "")[:255]

    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO push_subscriptions
                        (endpoint, p256dh, auth, minutes_before, user_id, user_agent, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (endpoint) DO UPDATE SET
                        p256dh = EXCLUDED.p256dh,
                        auth = EXCLUDED.auth,
                        minutes_before = EXCLUDED.minutes_before,
                        user_id = EXCLUDED.user_id,
                        user_agent = EXCLUDED.user_agent,
                        updated_at = NOW()
                """, (endpoint, p256dh, auth, minutes, user_id, user_agent))
        finally:
            conn.close()
    else:
        state = _load_state()
        state["subscriptions"][endpoint] = {
            "endpoint": endpoint, "p256dh": p256dh, "auth": auth,
            "minutes_before": minutes, "user_id": user_id,
            "user_agent": user_agent,
        }
        _save_state(state)
    return {"endpoint": endpoint, "minutes_before": minutes}


def delete_subscription(endpoint):
    """Удаляет подписку (при отключении уведомлений или 404/410 от push-сервиса)."""
    if not endpoint:
        return
    _ensure_tables()
    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (endpoint,))
        finally:
            conn.close()
    else:
        state = _load_state()
        state["subscriptions"].pop(endpoint, None)
        for key in [k for k in state["sent"] if k.startswith(endpoint + "|")]:
            state["sent"].pop(key, None)
        _save_state(state)


def update_subscription_minutes(endpoint, minutes_before):
    _ensure_tables()
    minutes = _clamp_minutes(minutes_before)
    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE push_subscriptions SET minutes_before = %s, updated_at = NOW() "
                    "WHERE endpoint = %s",
                    (minutes, endpoint),
                )
        finally:
            conn.close()
    else:
        state = _load_state()
        sub = state["subscriptions"].get(endpoint)
        if sub:
            sub["minutes_before"] = minutes
            _save_state(state)
    return minutes


def get_subscriptions():
    _ensure_tables()
    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, endpoint, p256dh, auth, minutes_before "
                    "FROM push_subscriptions ORDER BY id ASC"
                )
                return [
                    {"id": r[0], "endpoint": r[1], "p256dh": r[2], "auth": r[3],
                     "minutes_before": r[4]}
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()
    state = _load_state()
    return [
        dict(v, id=v["endpoint"])
        for v in state["subscriptions"].values()
    ]


def get_subscription(endpoint):
    for sub in get_subscriptions():
        if sub["endpoint"] == endpoint:
            return sub
    return None


# ---------------------------------------------------------------------- #
# Отправка push
# ---------------------------------------------------------------------- #

def send_push(sub, title, body, tag="baro", ttl=3600, url=None):
    """Отправляет один Web Push; при 404/410 удаляет «мёртвую» подписку."""
    if not WEBPUSH_AVAILABLE:
        raise RuntimeError("pywebpush не установлен")
    keys = get_vapid_keys()
    if not keys:
        raise RuntimeError("VAPID-ключи недоступны")
    payload = json.dumps({
        "title": title,
        "body": body,
        "tag": tag,
        "url": url or f"{SITE_URL}/timers",
    }, ensure_ascii=False)
    try:
        webpush(
            subscription_info={
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            },
            data=payload,
            vapid_private_key=keys["private"],
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=ttl,
            timeout=10,
        )
        return True
    except WebPushException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status in (404, 410):
            logger.info("Web Push: подписка истекла (%s), удаляем", status)
            delete_subscription(sub["endpoint"])
            return False
        raise


def _reserve_event(sub, event_key):
    """Возвращает True, если событие ещё не отправлялось (защита от дублей)."""
    _ensure_tables()
    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO push_sent (subscription_id, event_key) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING event_key",
                    (sub["id"], event_key),
                )
                return cur.fetchone() is not None
        finally:
            conn.close()
    state = _load_state()
    key = f"{sub['endpoint']}|{event_key}"
    if key in state["sent"]:
        return False
    state["sent"][key] = datetime.now(timezone.utc).isoformat()
    # чистим старые отметки старше 7 дней
    cutoff = time.time() - 7 * 86400
    for old_key, ts in list(state["sent"].items()):
        try:
            if datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() < cutoff:
                state["sent"].pop(old_key, None)
        except Exception:
            state["sent"].pop(old_key, None)
    _save_state(state)
    return True


def _release_event(sub, event_key):
    """Снимает отметку, если отправка не удалась — можно повторить позже."""
    _ensure_tables()
    if _pg_ready:
        conn = _pg_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM push_sent WHERE subscription_id = %s AND event_key = %s",
                    (sub["id"], event_key),
                )
        finally:
            conn.close()
    else:
        state = _load_state()
        state["sent"].pop(f"{sub['endpoint']}|{event_key}", None)
        _save_state(state)


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def fetch_baro():
    try:
        resp = requests.get(
            WARFRAME_API, headers={"User-Agent": "ArasakaPlaza/1.0"}, timeout=10
        )
        if resp.status_code == 200:
            return resp.json().get("voidTrader") or {}
    except Exception as e:
        logger.warning("Web Push: не удалось получить данные Баро: %s", e)
    return {}


def dispatch_baro_notifications(force=False):
    """Проверяет время прибытия Баро и отправляет push всем подписанным браузерам."""
    global _last_dispatch_ts
    if not WEBPUSH_AVAILABLE:
        return 0
    with _DISPATCH_LOCK:
        now_ts = time.time()
        if not force and now_ts - _last_dispatch_ts < 45:
            return 0
        _last_dispatch_ts = now_ts

    subs = get_subscriptions()
    if not subs:
        return 0
    baro = fetch_baro()
    activation = _parse_iso(baro.get("activation"))
    expiry = _parse_iso(baro.get("expiry"))
    if not activation or not expiry:
        return 0

    now = datetime.now(timezone.utc)
    act_iso = activation.isoformat()
    location = translate_baro_location(baro.get("location")) or "неизвестной локации"
    timers_url = f"{SITE_URL}/timers"
    sent = 0

    for sub in subs:
        minutes = _clamp_minutes(sub.get("minutes_before"))
        before_start = activation.timestamp() - minutes * 60
        events = [
            (
                f"before:{act_iso}:{minutes}",
                before_start <= now.timestamp() < activation.timestamp(),
                "Баро Ки'Тир скоро прибудет",
                f"Прибытие через {max(1, int((activation - now).total_seconds() // 60))} мин. "
                f"Локация: {location}.",
                max(600, minutes * 60),
            ),
            (
                f"arrival:{act_iso}",
                activation <= now < expiry,
                "Баро Ки'Тир прибыл!",
                f"Торговец уже на месте: {location}. Список товаров на сайте.",
                7200,
            ),
        ]
        for event_key, in_window, title, body, ttl in events:
            if not in_window or not _reserve_event(sub, event_key):
                continue
            try:
                send_push(sub, title, body, tag=f"baro-{event_key}", ttl=ttl, url=timers_url)
                sent += 1
                logger.info("Web Push отправлен: %s (%s)", title, sub["endpoint"][:60])
            except Exception as e:
                _release_event(sub, event_key)
                logger.warning("Web Push: ошибка отправки: %s", e)

    # Чистим старые отметки в PostgreSQL
    if _pg_ready:
        try:
            conn = _pg_conn()
            with conn.cursor() as cur:
                cur.execute("DELETE FROM push_sent WHERE sent_at < NOW() - INTERVAL '7 days'")
            conn.close()
        except Exception:
            pass
    return sent


def start_push_scheduler(interval=60):
    """Запускает фоновый поток проверки расписания (один раз на процесс)."""
    global _scheduler_started
    if _scheduler_started or os.getenv("PUSH_SCHEDULER_ENABLED", "1") == "0":
        return
    if not WEBPUSH_AVAILABLE:
        logger.warning("Web Push: планировщик не запущен — нет pywebpush")
        return
    _scheduler_started = True

    def _loop():
        time.sleep(3)
        while True:
            try:
                dispatch_baro_notifications()
            except Exception:
                logger.exception("Web Push: ошибка в планировщике")
            time.sleep(interval)

    threading.Thread(target=_loop, name="baro-push-scheduler", daemon=True).start()
    logger.info("✅ Web Push: планировщик уведомлений Баро запущен")
