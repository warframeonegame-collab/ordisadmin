"""Автоочистка PostgreSQL от пользователей, которых уже нет на Discord-сервере.

Бот и так удаляет профиль и кэш при событии on_member_remove, но если бот был
офлайн (или событие потерялось), в БД остаются «призраки». Этот cog периодически
сверяет таблицы с реальным списком участников гильдии.
"""

import asyncio
import logging

from discord.ext import commands, tasks

import config
from utils.database import Database

logger = logging.getLogger(__name__)


class DBCleanup(commands.Cog):
    """Сверяет users/presence_cache с реальным составом гильдии."""

    STARTUP_DELAY = 10 * 60          # 10 минут после готовности бота
    INTERVAL_HOURS = 24
    MIN_EXPECTED_RATIO = 0.5         # защита от неполного списка участников

    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        self.auto_cleanup.start()

    def cog_unload(self):
        self.auto_cleanup.cancel()

    async def _get_guild(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild is not None:
            return guild
        try:
            return await self.bot.fetch_guild(config.GUILD_ID)
        except Exception as e:
            logger.warning(f"[DBCleanup] Не удалось получить гильдию {config.GUILD_ID}: {e}")
            return None

    async def _fetch_member_ids(self, guild):
        ids = set()
        try:
            async for member in guild.fetch_members(limit=None):
                ids.add(str(member.id))
        except Exception as e:
            logger.warning(f"[DBCleanup] Не удалось получить участников гильдии: {e}")
            return None
        return ids

    def _threshold_failed(self, valid_count, expected):
        """True, если список участников выглядит подозрительно неполным."""
        if valid_count <= 0:
            return True
        if expected and valid_count < max(10, int(expected * self.MIN_EXPECTED_RATIO)):
            return True
        return False

    async def run_cleanup(self, force=False, dry_run=False):
        """Возвращает {table: count} или None, если очистка отменена."""
        guild = await self._get_guild()
        if guild is None:
            return None

        member_ids = await self._fetch_member_ids(guild)
        if not member_ids:
            logger.warning("[DBCleanup] Discord вернул пустой список участников — очистка отменена")
            return None

        expected = guild.member_count or 0
        if not force and self._threshold_failed(len(member_ids), expected):
            logger.warning(
                f"[DBCleanup] Получено {len(member_ids)} участников, ожидается ~{expected}. "
                "Список выглядит неполным — очистка пропущена"
            )
            return None

        counts = self.db.purge_absent_members(member_ids, dry_run=dry_run)
        return counts or {}

    @tasks.loop(hours=INTERVAL_HOURS)
    async def auto_cleanup(self):
        counts = await self.run_cleanup()
        if counts is None:
            return
        total = sum(counts.values())
        if total:
            logger.info(
                "[DBCleanup] Автоочистка удалила записи: "
                + ", ".join(f"{table}={count}" for table, count in counts.items())
            )
        else:
            logger.info("[DBCleanup] Автоочистка: лишних пользователей не найдено")

    @auto_cleanup.before_loop
    async def before_auto_cleanup(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(self.STARTUP_DELAY)

    @commands.command(name='dbcleanup')
    @commands.is_owner()
    async def dbcleanup(self, ctx, action: str = 'preview'):
        """Ручная очистка БД: preview (кандидаты), confirm, force."""
        action = (action or 'preview').lower()
        if action not in ('preview', 'confirm', 'force'):
            await ctx.send('Использование: `.dbcleanup preview | confirm | force`')
            return

        if action == 'preview':
            counts = await self.run_cleanup(force=True, dry_run=True)
            if counts is None:
                await ctx.send('❌ Не удалось получить список участников. Подробности в логе.')
                return
            await ctx.send(
                "🔍 Кандидаты на удаление:\n"
                f"• профили (`users`): **{counts.get('users', 0)}**\n"
                f"• кэш (`presence_cache`): **{counts.get('presence_cache', 0)}**\n"
                f"• роли сайта (`site_roles`): **{counts.get('site_roles', 0)}**\n"
                f"• сессии (`sessions`): **{counts.get('sessions', 0)}**\n"
                "Для удаления: `.dbcleanup confirm`"
            )
            return

        counts = await self.run_cleanup(force=(action == 'force'))
        if counts is None:
            await ctx.send(
                '❌ Очистка не выполнена: список участников неполный или недоступен. '
                'Можно повторить с `.dbcleanup force`.'
            )
            return

        total = sum(counts.values())
        await ctx.send(
            f"🧹 Очистка выполнена. Удалено записей: **{total}**\n"
            f"• профили: {counts.get('users', 0)}\n"
            f"• кэш: {counts.get('presence_cache', 0)}\n"
            f"• роли сайта: {counts.get('site_roles', 0)}\n"
            f"• сессии: {counts.get('sessions', 0)}"
        )


async def setup(bot):
    await bot.add_cog(DBCleanup(bot))
