"""Сообщение с правилами клана в канале «Правила».

Бот держит одно (или несколько, если текст не влезает в лимиты Discord)
сообщение с разделами правил, иерархией и сроками неактивности.
При сохранении правил на сайте админка ставит в очередь команду
``SYNC_RULES_COMMAND``; бот забирает её, обновляет сообщение и публикует
в канал «Объявления» список изменений.
"""

import asyncio
import difflib
import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands

import config
from utils.rules_store import (
    RULES_INFO_MARKER,
    html_to_markdown,
    hierarchy_text,
    inactivity_text,
    legend_text,
    load_rules_data,
    split_text,
)

logger = logging.getLogger(__name__)

# Лимиты Discord (берём с запасом)
EMBED_DESC_LIMIT = 3900
MESSAGE_CHAR_BUDGET = 5400
MAX_EMBEDS_PER_MESSAGE = 10

# Сколько строк изменений показывать в анонсе
MAX_DIFF_LINES = 22
MAX_DIFF_LINE_LEN = 170


def _embed_length(embed):
    total = len(embed.title or '') + len(embed.description or '')
    for field in embed.fields:
        total += len(field.name or '') + len(field.value or '')
    return total


def _extract_text(embeds):
    """Текст embed'ов без footer — стабильный слепок для сравнения."""
    parts = []
    for embed in embeds:
        if embed.title:
            parts.append(embed.title)
        if embed.description:
            parts.append(embed.description)
        for field in embed.fields:
            if field.name:
                parts.append(field.name)
            if field.value:
                parts.append(field.value)
    return '\n'.join(parts)


class RulesPanel(commands.Cog):
    """Публикация и обновление сообщения с правилами клана."""

    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()

    # ==================== СОБЫТИЯ ====================

    @commands.Cog.listener()
    async def on_ready(self):
        # При первом запуске (или если на сообщении нет кнопки согласия)
        # чистим канал и публикуем правила с кнопкой верификации.
        try:
            async with self._lock:
                await self._ensure_initial()
        except Exception as e:
            logger.error(f"[RulesPanel] Ошибка первичной публикации правил: {e}")

    async def _ensure_initial(self):
        channel = self.bot.get_channel(config.RULES_CHANNEL_ID)
        if channel is None:
            logger.warning("[RulesPanel] Канал правил не найден")
            return

        data = load_rules_data()
        if not data['sections'] and not (data['hierarchy'] or {}).get('tiers'):
            logger.info("[RulesPanel] Правила пусты — сообщение не публикуем")
            return

        view = self._get_consent_view()
        existing = await self._find_existing(channel)
        if existing and view is not None and self._has_consent_button(existing[-1], view):
            logger.debug("[RulesPanel] Сообщение с правилами и кнопкой уже существует")
            return

        # Кнопки нет — значит это старая версия сообщения (или его нет вовсе).
        # Чистим канал (вместе с отдельной панелью согласия) и публикуем заново.
        logger.info("[RulesPanel] Очищаю канал правил и публикую сообщение с кнопкой")
        await self._purge_channel(channel)
        await self._sync(executor=None, announce=False, create_only=False)

    # ==================== КНОПКА СОГЛАСИЯ ====================

    def _get_consent_view(self):
        """Постоянная кнопка «Я ознакомился с правилами» из кога верификации."""
        cog = self.bot.get_cog('Verification')
        return getattr(cog, '_rules_view', None) if cog else None

    @staticmethod
    def _message_custom_ids(message):
        ids = set()
        for row in getattr(message, 'components', None) or []:
            for child in getattr(row, 'children', None) or []:
                custom_id = getattr(child, 'custom_id', None)
                if custom_id:
                    ids.add(custom_id)
        return ids

    def _has_consent_button(self, message, view):
        if message is None or view is None:
            return False
        expected = {getattr(child, 'custom_id', None) for child in view.children}
        expected.discard(None)
        return bool(expected) and expected.issubset(self._message_custom_ids(message))

    async def _purge_channel(self, channel):
        """Удаляет все сообщения в канале правил."""
        try:
            deleted = await channel.purge(limit=None)
            logger.info(f"[RulesPanel] Очищено сообщений в канале правил: {len(deleted)}")
        except discord.HTTPException as e:
            logger.error(f"[RulesPanel] Не удалось очистить канал правил: {e}")

    # ==================== ВНЕШНИЙ ВЫЗОВ ====================

    async def sync_from_web(self, executor=None):
        """Обновляет сообщение с правилами и анонсирует изменения."""
        async with self._lock:
            await self._sync(executor=executor, announce=True, create_only=False)

    # ==================== ОСНОВНАЯ ЛОГИКА ====================

    async def _sync(self, executor, announce, create_only):
        channel = self.bot.get_channel(config.RULES_CHANNEL_ID)
        if channel is None:
            logger.warning("[RulesPanel] Канал правил не найден")
            return

        data = load_rules_data()
        if not data['sections'] and not (data['hierarchy'] or {}).get('tiers'):
            logger.info("[RulesPanel] Правила пусты — сообщение не публикуем")
            return

        batches = self._build_batches(data)
        existing = await self._find_existing(channel)

        if existing and create_only:
            logger.debug("[RulesPanel] Сообщение с правилами уже существует")
            return

        old_text = '\n'.join(_extract_text(msg.embeds) for msg in existing)
        new_text = '\n'.join(_extract_text(batch) for batch in batches)

        if existing and old_text == new_text:
            logger.debug("[RulesPanel] Сообщение с правилами актуально")
            return

        saved = await self._apply_batches(channel, batches, existing)
        if existing:
            logger.info("[RulesPanel] Сообщение с правилами обновлено")
        else:
            logger.info("[RulesPanel] Сообщение с правилами опубликовано")

        if not announce:
            return

        if existing and old_text:
            changes = self._diff_changes(old_text, new_text)
            await self._announce_changes(changes, executor, saved)
        else:
            await self._announce_publish(saved)

    def _build_batches(self, data):
        """Собирает embed'ы и раскладывает их по сообщениям с учётом лимитов."""
        embeds = []

        header = discord.Embed(
            title="📜 Правила клана «Arasaka Plaza»",
            description=(
                "Актуальная версия правил клана.\n"
                "Пожалуйста, внимательно ознакомьтесь с каждым разделом."
            ),
            color=discord.Color.from_rgb(220, 53, 69),
        )
        embeds.append(header)

        for section in data['sections']:
            title = str(section.get('title') or 'Без названия').strip()[:240]
            body = html_to_markdown(section.get('content') or '')
            chunks = split_text(body or '_Раздел пока пуст_', EMBED_DESC_LIMIT)
            for index, chunk in enumerate(chunks, 1):
                embed_title = f"📕 {title}"
                if len(chunks) > 1:
                    embed_title += f" ({index}/{len(chunks)})"
                embeds.append(discord.Embed(
                    title=embed_title[:256],
                    description=chunk[:EMBED_DESC_LIMIT],
                    color=discord.Color.from_rgb(155, 35, 53),
                ))

        hierarchy = hierarchy_text(data)
        if hierarchy:
            embeds.append(discord.Embed(
                title="🏛️ Иерархия клана",
                description=hierarchy[:EMBED_DESC_LIMIT],
                color=discord.Color.from_rgb(52, 152, 219),
            ))

        legend = legend_text(data)
        if legend:
            embeds.append(discord.Embed(
                title="🏷️ Названия ролей",
                description=legend[:EMBED_DESC_LIMIT],
                color=discord.Color.from_rgb(241, 196, 15),
            ))

        inactivity = inactivity_text(data)
        if inactivity:
            embeds.append(discord.Embed(
                title="⏳ Сроки неактивности",
                description=(
                    inactivity[:EMBED_DESC_LIMIT]
                    + "\n\n_Отсутствие активности более указанного времени "
                      "согласовывается со старшим составом._"
                ),
                color=discord.Color.from_rgb(46, 204, 113),
            ))

        # Раскладываем по сообщениям
        batches = []
        current = []
        current_len = 0
        for embed in embeds:
            length = _embed_length(embed)
            if current and (
                current_len + length > MESSAGE_CHAR_BUDGET
                or len(current) >= MAX_EMBEDS_PER_MESSAGE
            ):
                batches.append(current)
                current = []
                current_len = 0
            current.append(embed)
            current_len += length
        if current:
            batches.append(current)

        # Проставляем footer с маркером и номером части
        stamp = datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')
        total = len(batches)
        for index, batch in enumerate(batches, 1):
            batch[-1].set_footer(
                text=f"{RULES_INFO_MARKER} • часть {index}/{total} • обновлено {stamp}"
            )

        return batches

    async def _find_existing(self, channel):
        """Ищет закреплённые сообщения бота с маркером правил по частям."""
        found = []
        try:
            pins = await channel.pins()
        except discord.HTTPException as e:
            logger.debug(f"[RulesPanel] Не удалось получить закреплённые сообщения: {e}")
            pins = []

        for message in pins:
            if message.author.id != self.bot.user.id:
                continue
            for embed in message.embeds:
                footer = (embed.footer.text or '') if embed.footer else ''
                if not footer.startswith(RULES_INFO_MARKER):
                    continue
                part = 1
                try:
                    after = footer.split('часть', 1)[1].strip()
                    part = int(after.split('/', 1)[0].strip())
                except Exception:
                    pass
                found.append((part, message))
                break

        found.sort(key=lambda item: item[0])
        return [message for _, message in found]

    async def _apply_batches(self, channel, batches, existing):
        """Редактирует существующие сообщения, создаёт недостающие, удаляет лишние.

        Кнопка согласия добавляется к последнему сообщению — она оказывается
        прямо под текстом правил.
        """
        view = self._get_consent_view()
        total = len(batches)
        saved = None
        for index, batch in enumerate(batches):
            is_last = index == total - 1
            kwargs = {'embeds': batch}
            if is_last:
                if view is not None:
                    kwargs['view'] = view
            else:
                # На всех сообщениях кроме последнего кнопок быть не должно
                kwargs['view'] = None

            if index < len(existing):
                message = existing[index]
                try:
                    await message.edit(**kwargs)
                except discord.HTTPException as e:
                    logger.error(f"[RulesPanel] Не удалось обновить сообщение: {e}")
                    continue
            else:
                try:
                    message = await channel.send(**kwargs)
                except discord.HTTPException as e:
                    logger.error(f"[RulesPanel] Не удалось отправить сообщение: {e}")
                    continue
                try:
                    await message.pin()
                except discord.HTTPException:
                    logger.debug("[RulesPanel] Не удалось закрепить сообщение с правилами")
            if saved is None:
                saved = message

        for extra in existing[len(batches):]:
            try:
                await extra.delete()
            except discord.HTTPException:
                pass

        return saved

    def _diff_changes(self, old_text, new_text):
        changes = []
        for line in difflib.unified_diff(
            old_text.splitlines(), new_text.splitlines(), lineterm='', n=0
        ):
            if line.startswith(('+++', '---', '@@')):
                continue
            if line[:1] in ('+', '-') and line[1:].strip():
                changes.append(line)
        return changes

    async def _announce_changes(self, changes, executor, saved_message):
        if not changes:
            return

        channel = self.bot.get_channel(config.ANNOUNCEMENT_CHANNEL_ID)
        if channel is None:
            logger.warning("[RulesPanel] Канал объявлений не найден")
            return

        lines = []
        for change in changes[:MAX_DIFF_LINES]:
            sign = '➕' if change[0] == '+' else '➖'
            text = change[1:].strip()
            if len(text) > MAX_DIFF_LINE_LEN:
                text = text[:MAX_DIFF_LINE_LEN - 1] + '…'
            lines.append(f"{sign} {text}")
        if len(changes) > MAX_DIFF_LINES:
            lines.append(f"…и ещё {len(changes) - MAX_DIFF_LINES} строк(и)")

        description = '\n'.join(lines) or 'Правила обновлены.'
        if len(description) > 3900:
            description = description[:3897] + '…'

        embed = discord.Embed(
            title="📝 Правила клана обновлены",
            description=description,
            color=discord.Color.from_rgb(231, 76, 60),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Изменил",
            value=executor or 'Администрация',
            inline=True,
        )
        embed.add_field(
            name="Канал",
            value=f"<#{config.RULES_CHANNEL_ID}>",
            inline=True,
        )
        if saved_message is not None and saved_message.guild is not None:
            url = (
                f"https://discord.com/channels/{saved_message.guild.id}/"
                f"{saved_message.channel.id}/{saved_message.id}"
            )
            embed.add_field(name="Сообщение", value=f"[Перейти к правилам]({url})", inline=False)
        embed.set_footer(text="Arasaka Plaza • Автоматическое уведомление")

        try:
            await channel.send(embed=embed)
            logger.info("[RulesPanel] Анонс изменений правил отправлен")
        except discord.HTTPException as e:
            logger.error(f"[RulesPanel] Не удалось отправить анонс: {e}")

    async def _announce_publish(self, saved_message):
        channel = self.bot.get_channel(config.ANNOUNCEMENT_CHANNEL_ID)
        if channel is None:
            return
        embed = discord.Embed(
            title="📜 Правила клана опубликованы",
            description=f"Сообщение с правилами создано в канале <#{config.RULES_CHANNEL_ID}>.",
            color=discord.Color.from_rgb(46, 204, 113),
            timestamp=datetime.now(timezone.utc),
        )
        if saved_message is not None and saved_message.guild is not None:
            url = (
                f"https://discord.com/channels/{saved_message.guild.id}/"
                f"{saved_message.channel.id}/{saved_message.id}"
            )
            embed.add_field(name="Сообщение", value=f"[Перейти к правилам]({url})", inline=False)
        embed.set_footer(text="Arasaka Plaza • Автоматическое уведомление")
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.error(f"[RulesPanel] Не удалось отправить объявление: {e}")


async def setup(bot):
    await bot.add_cog(RulesPanel(bot))
