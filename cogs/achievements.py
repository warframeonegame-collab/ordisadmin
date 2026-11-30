import discord
from discord.ext import commands, tasks
import logging
from datetime import datetime, timedelta
import config
from utils.database import Database

logger = logging.getLogger(__name__)

# Порядковый список достижений (ключ → описание). Роли за уровни + специальные.
ACHIEVEMENTS = [
    ("voice1",   "🎙️", "Первый эфир",                   "Проведите 1 час в голосовых каналах"),
    ("voice10",  "🎧", "Комм-офицер I",                 "Проведите 10 часов в голосовых каналах"),
    ("voice25",  "📻", "На связи",                      "Проведите 25 часов в голосовых каналах"),
    ("voice50",  "📡", "Комм-офицер II",                "Проведите 50 часов в голосовых каналах"),
    ("voice100", "🛰️", "Голос клана",                   "Проведите 100 часов в голосовых каналах"),

    ("first_questionnaire", "📋", "Новобранец клана",   "Заполните анкету рекрута после верификации"),
    ("subdivision",         "🧭", "В строю",            "Вступите в подразделение клана"),
    ("officer",             "🎖️", "Старший состав",     "Занимайте позицию 1 Tier"),

    ("veteran_90",  "🗓️", "Ветеран",                   "Пробудьте в клане 90 дней"),
    ("veteran_365", "🏛️", "Древний",                   "Пробудьте в клане 365 дней"),
    ("clean_record", "🕊️", "Безупречный",              "30 дней в клане без новых варнов"),

    # Роли за уровни (создаются и выдаются в profile.py)
    ("role_5",      "🥉", "Роль «Уровень 5+»",   "Получите авто-роль за 5 уровень"),
    ("role_10",     "🥈", "Роль «Уровень 10+»",  "Получите авто-роль за 10 уровень"),
    ("role_15",     "🥇", "Роль «Уровень 15+»",  "Получите авто-роль за 15 уровень"),
    ("role_20",     "🎖️", "Роль «Уровень 20+»", "Получите авто-роль за 20 уровень"),
    ("role_25",     "🏅", "Роль «Уровень 25+»",  "Получите авто-роль за 25 уровень"),
    ("role_30",     "🌟", "Роль «Уровень 30+»",  "Получите авто-роль за 30 уровень"),
    ("role_40",     "💠", "Роль «Уровень 40+»",  "Получите авто-роль за 40 уровень"),
    ("role_50",     "💎", "Роль «Уровень 50+»",  "Получите авто-роль за 50 уровень"),
    ("role_75",     "👑", "Роль «Уровень 75+»",  "Получите авто-роль за 75 уровень"),
    ("role_100",    "🏆", "Роль «Уровень 100+»", "Получите авто-роль за 100 уровень"),
]

ACHIEVEMENT_KEYS = [k for k, *_ in ACHIEVEMENTS]
ACHIEVEMENT_BY_KEY = {key: (emoji, name, desc) for key, emoji, name, desc in ACHIEVEMENTS}


def _to_int(value, default=0):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _parse_date(value):
    """Даты в БД бывают 'dd.mm.YYYY', 'YYYY-MM-DD' и ISO — приводим ко всем сразу."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    candidates = (text, text[:19], text[:10])
    formats = (
        '%d.%m.%Y %H:%M', '%d.%m.%Y',
        '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d',
    )
    for candidate in candidates:
        for fmt in formats:
            try:
                return datetime.strptime(candidate, fmt)
            except ValueError:
                continue
    return None


def _days_in_clan(user):
    days = _parse_date(user.get('joined_at'))
    if days is None:
        return None
    return max(0, (datetime.now() - days).days)


def _has_recent_warn(user, days=30):
    """Неизвестную дату варна считаем свежей — так достижение не выдастся ошибочно."""
    cutoff = datetime.now() - timedelta(days=days)
    for warn in (user.get('warns') or []):
        if not isinstance(warn, dict):
            continue
        warn_date = _parse_date(warn.get('date'))
        if warn_date is None or warn_date >= cutoff:
            return True
    return False


def _condition_met(key, user, member=None):
    """Проверка одного условия только по уже хранимым данным."""
    achievements = user.get('achievements') or {}
    minutes = _to_int(achievements.get('voice_minutes'))
    voice_thresholds = {
        'voice1': 60, 'voice10': 600, 'voice25': 1500,
        'voice50': 3000, 'voice100': 6000,
    }
    if key in voice_thresholds:
        return minutes >= voice_thresholds[key]

    if key == 'first_questionnaire':
        return bool(user.get('questionnaire'))
    if key == 'subdivision':
        return bool(str(user.get('subdivision') or '').strip())
    if key == 'officer':
        position = str(user.get('position') or '').lower()
        return '1 tier' in position

    if key.startswith('veteran_'):
        try:
            need_days = int(key.split('_', 1)[1])
        except (IndexError, ValueError):
            return False
        days = _days_in_clan(user)
        return days is not None and days >= need_days
    if key == 'clean_record':
        days = _days_in_clan(user)
        return days is not None and days >= 30 and not _has_recent_warn(user, 30)

    if key.startswith('role_'):
        # Признак роли проверяем только когда доступен участник Discord.
        if member is None:
            return False
        try:
            threshold = int(key.split('_', 1)[1])
        except (IndexError, ValueError):
            return False
        role_name = (config.LEVEL_ROLE_REWARDS or {}).get(threshold)
        return bool(role_name) and any(
            r.name == role_name for r in (getattr(member, 'roles', None) or [])
        )
    return False


def evaluate_achievements(user, member=None):
    """Возвращает ключи достижений, чьи условия выполнены, но флаги ещё не выставлены."""
    owned = user.get('achievements') or {}
    if not isinstance(owned, dict):
        owned = {}
    return [
        key for key in ACHIEVEMENT_KEYS
        if not owned.get(key) and _condition_met(key, user, member)
    ]


class Achievements(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        if not self.achievement_sync_loop.is_running():
            self.achievement_sync_loop.start()

    def cog_unload(self):
        self.achievement_sync_loop.cancel()

    @tasks.loop(minutes=15)
    async def achievement_sync_loop(self):
        """Ретро-проверка: находит выполненные условия без выданного флага."""
        try:
            users = self.db.get_all_users()
        except Exception as e:
            logger.error(f"[Achievements] Не удалось прочитать пользователей: {e}")
            return
        granted = 0
        for user_id, user in (users or {}).items():
            try:
                granted += len(await self.sync_achievements(user_id, user=user, notify=False))
            except Exception as e:
                logger.debug(f"[Achievements] Ошибка проверки {user_id}: {e}")
        if granted:
            logger.info(f"[Achievements] Ретро-проверка выдала {granted} достижений")

    @achievement_sync_loop.before_loop
    async def before_achievement_sync(self):
        await self.bot.wait_until_ready()

    async def sync_achievements(self, user_id, member=None, notify=False, user=None):
        """Выдаёт пропущенные достижения. Существующие флаги не сбрасывает."""
        user = user if user is not None else self.db.get_user(user_id)
        if not user:
            return []
        keys = evaluate_achievements(user, member)
        if not keys:
            return []

        achievements = dict(user.get('achievements') or {})
        for key in keys:
            achievements[key] = True
        try:
            self.db.update_user(user_id, achievements=achievements)
        except Exception as e:
            logger.error(f"[Achievements] Не удалось сохранить достижения {user_id}: {e}")
            return []

        for key in keys:
            _, name, _ = ACHIEVEMENT_BY_KEY[key]
            logger.info(f"[Achievements] Выдано «{name}» ({key}) пользователю {user_id}")
        if notify:
            await self._notify_new(user_id, keys, member)
        return keys

    async def _notify_new(self, user_id, keys, member=None):
        """ЛС с новыми достижениями (только для реальных событий, не для ретро-проверки)."""
        target = member or self.bot.get_user(int(user_id))
        if target is None:
            try:
                target = await self.bot.fetch_user(int(user_id))
            except Exception:
                return
        if getattr(target, 'bot', False):
            return
        lines = []
        for key in keys:
            emoji, name, desc = ACHIEVEMENT_BY_KEY[key]
            lines.append(f"{emoji} **{name}** — {desc}")
        embed = discord.Embed(
            title="🏆 Новые достижения",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        try:
            await target.send(embed=embed)
        except Exception:
            pass

    async def get_achievements_embed(self, member: discord.Member, author: discord.Member) -> discord.Embed:
        """Создаёт embed с достижениями для указанного пользователя."""
        # Пока профайл открыт — догоняем пропущенные достижения без спама в ЛС.
        await self.sync_achievements(member.id, member=member, notify=False)
        user_data = self.db.get_user(member.id)
        achievements = user_data.get('achievements', {}) if user_data else {}

        desc_lines = []
        for key, emoji, name, desc in ACHIEVEMENTS:
            unlocked = achievements.get(key, False)
            if unlocked:
                desc_lines.append(f"{emoji} ~~{name}~~ ✅ — {desc}")
            else:
                desc_lines.append(f"{emoji} **{name}** ❌ — {desc}")

        emb = discord.Embed(
            title=f"🏆 Достижения {member.display_name}",
            description="\n\n".join(desc_lines) if desc_lines else "Пока нет достижений.",
            color=discord.Color.gold()
        )
        emb.set_thumbnail(url=member.display_avatar.url)
        emb.set_footer(text=f"Запрошено {author.display_name}", icon_url=author.display_avatar.url)
        return emb


async def setup(bot):
    await bot.add_cog(Achievements(bot))
