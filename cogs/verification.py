# cogs/verification.py

import discord
import discord.app_commands as app_commands
from discord.ext import commands
import re
import asyncio
import logging
from datetime import datetime, timezone
from config import (VERIFICATION_CHANNEL_ID, WELCOME_CHANNEL_ID, GUEST_ROLE_ID,
                    MEMBER_ROLE_ID, NICKNAME_MAX_LENGTH, RECRUITMENT_CHANNEL_ID,
                    RULES_CHANNEL_ID, GUILD_ID)
import config
from utils.database import Database
from utils.questionnaire import (RECRUITMENT_QUESTIONS, QUESTION_BY_KEY,
                                 QUESTIONNAIRE_CATEGORIES)

logger = logging.getLogger(__name__)

# Маркеры в футере панелей — по ним находим закреплённые сообщения при перезапуске
PANEL_FOOTER_MARKER = "Arasaka Plaza • Система верификации"
RULES_PANEL_FOOTER_MARKER = "Arasaka Plaza • Ознакомление с правилами"

NICKNAME_ALLOWED = r'^[a-zA-Z0-9_\-\.\[\] ]+$'

# Цвета категорий анкеты (Discord embed)
QUESTION_CATEGORY_COLORS = {
    'about': discord.Color.blurple(),
    'game': discord.Color.teal(),
    'clan': discord.Color.purple(),
}


def _progress_bar(index, total, width=10):
    """Текстовый прогресс-бар для embed."""
    total = max(1, total)
    filled = max(1, min(width, round((index + 1) / total * width)))
    return '▰' * filled + '▱' * (width - filled)


def _truncate(text, limit=1024):
    """Обрезает текст под ограничение поля Discord embed."""
    value = str(text if text not in (None, '') else 'Не указано')
    if len(value) <= limit:
        return value
    return value[:limit - 1] + '…'


def _category_title(category):
    meta = QUESTIONNAIRE_CATEGORIES.get(category) or {}
    icon = meta.get('icon', '📋')
    title = meta.get('title', 'Анкета')
    return f"{icon} {title}"


def _build_welcome_embed(member):
    """Красивое приветствие перед началом анкеты."""
    counts = {}
    for question in RECRUITMENT_QUESTIONS:
        counts[question['category']] = counts.get(question['category'], 0) + 1

    lines = []
    for key, meta in QUESTIONNAIRE_CATEGORIES.items():
        count = counts.get(key, 0)
        if count:
            lines.append(f"{meta['icon']} **{meta['title']}** — {count} вопр.")

    embed = discord.Embed(
        title="📋 Анкета рекрута Arasaka Plaza",
        description=(
            f"Привет, **{member.display_name}**! 🎉\n\n"
            "Добро пожаловать в клан. Заполни, пожалуйста, анкету — "
            "она поможет нам познакомиться и подобрать тебе занятие по душе.\n\n"
            f"**Всего вопросов:** {len(RECRUITMENT_QUESTIONS)}\n"
            + '\n'.join(lines)
            + "\n\n💡 Где есть кнопки — просто выбери вариант. "
            "В остальных вопросах напиши ответ следующим сообщением.\n"
            "Пропустить вопрос можно кнопкой «Пропустить» или ответом «-»."
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Ответы увидит только администрация клана")
    return embed


def _build_question_embed(index):
    """Embed текущего вопроса с прогресс-баром и категорией."""
    question = RECRUITMENT_QUESTIONS[index]
    total = len(RECRUITMENT_QUESTIONS)
    category = question.get('category', 'clan')
    color = QUESTION_CATEGORY_COLORS.get(category, discord.Color.gold())

    embed = discord.Embed(
        title=f"{question['icon']} Вопрос {index + 1} из {total}",
        description=(
            f"`{_progress_bar(index, total)}`  **{index + 1}/{total}**\n\n"
            f"{_category_title(category)}\n\n"
            f"{question['question']}"
        ),
        color=color
    )

    if question.get('type') in ('choice', 'multi'):
        hint = 'Выбери вариант ниже'
    else:
        hint = 'Напиши ответ следующим сообщением'
    if question.get('optional'):
        hint += ' • вопрос необязательный'
    embed.set_footer(text=hint)
    return embed


def _build_answered_embed(index, value):
    """Короткое подтверждение выбранного ответа."""
    question = RECRUITMENT_QUESTIONS[index]
    embed = discord.Embed(
        title="✅ Ответ сохранён",
        description=(
            f"{question['icon']} **{question['label']}**\n"
            f"{_truncate(value, 1024)}"
        ),
        color=discord.Color.green()
    )
    return embed


class _ChoiceButton(discord.ui.Button):
    def __init__(self, view, option):
        super().__init__(
            label=str(option['label'])[:80],
            emoji=option.get('emoji'),
            style=discord.ButtonStyle.primary,
        )
        self.parent_view = view
        self.value = option['value']

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_choice(interaction, self.value)


class _OtherButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(label='Другой вариант', emoji='✏️',
                         style=discord.ButtonStyle.secondary)
        self.parent_view = view

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_other(interaction)


class _SkipButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(label='Пропустить', emoji='⏭️',
                         style=discord.ButtonStyle.secondary)
        self.parent_view = view

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_skip(interaction)


class QuestionChoiceView(discord.ui.View):
    """Кнопки для вопроса с одним вариантом ответа."""

    def __init__(self, cog, member, index, dm_channel):
        super().__init__(timeout=900)
        self.cog = cog
        self.member = member
        self.index = index
        self.dm_channel = dm_channel

        question = RECRUITMENT_QUESTIONS[index]
        for option in question.get('options', []):
            self.add_item(_ChoiceButton(self, option))
        self.add_item(_OtherButton(self))
        if question.get('optional'):
            self.add_item(_SkipButton(self))

    async def _check_author(self, interaction):
        if interaction.user.id != self.member.id:
            await interaction.response.send_message(
                'Эта анкета принадлежит другому пользователю.', ephemeral=True
            )
            return False
        # Кнопки старого вопроса могли остаться активными, если ответ пришёл текстом.
        if self.cog._questionnaire_state.get(self.member.id) != self.index:
            await interaction.response.send_message(
                'Этот вопрос уже пройден.', ephemeral=True
            )
            return False
        return True

    async def handle_choice(self, interaction, value):
        if not await self._check_author(interaction):
            return
        self.cog._save_answer(self.member.id, self.index, value)
        await interaction.response.edit_message(
            embed=_build_answered_embed(self.index, value), view=None
        )
        await self.cog._advance_question(self.member, self.dm_channel)

    async def handle_other(self, interaction):
        if not await self._check_author(interaction):
            return
        await interaction.response.edit_message(
            embed=discord.Embed(
                title='✏️ Свой вариант',
                description='Напиши свой ответ следующим сообщением.',
                color=discord.Color.gold()
            ),
            view=None
        )

    async def handle_skip(self, interaction):
        if not await self._check_author(interaction):
            return
        self.cog._save_answer(self.member.id, self.index, 'Не указано')
        await interaction.response.edit_message(
            embed=_build_answered_embed(self.index, 'Не указано'), view=None
        )
        await self.cog._advance_question(self.member, self.dm_channel)


class _MultiSelect(discord.ui.Select):
    def __init__(self, view, question):
        options = [
            discord.SelectOption(
                label=str(option['label'])[:100],
                value=str(option['value']),
                emoji=option.get('emoji'),
            )
            for option in question.get('options', [])
        ]
        super().__init__(
            placeholder='Выбери один или несколько вариантов',
            min_values=1,
            max_values=max(1, len(options)),
            options=options,
        )
        self.parent_view = view

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_select(interaction, self.values)


class _MultiDoneButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(label='Готово', emoji='✅',
                         style=discord.ButtonStyle.success)
        self.parent_view = view

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_done(interaction)


class _MultiSkipButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(label='Пропустить', emoji='⏭️',
                         style=discord.ButtonStyle.secondary)
        self.parent_view = view

    async def callback(self, interaction: discord.Interaction):
        await self.parent_view.handle_skip(interaction)


class QuestionMultiView(discord.ui.View):
    """Множественный выбор для вопроса «Любимые активности»."""

    def __init__(self, cog, member, index, dm_channel):
        super().__init__(timeout=900)
        self.cog = cog
        self.member = member
        self.index = index
        self.dm_channel = dm_channel
        self.selected = []

        question = RECRUITMENT_QUESTIONS[index]
        self.add_item(_MultiSelect(self, question))
        self.add_item(_MultiDoneButton(self))
        self.add_item(_MultiSkipButton(self))

    async def _check_author(self, interaction):
        if interaction.user.id != self.member.id:
            await interaction.response.send_message(
                'Эта анкета принадлежит другому пользователю.', ephemeral=True
            )
            return False
        # Кнопки старого вопроса могли остаться активными, если ответ пришёл текстом.
        if self.cog._questionnaire_state.get(self.member.id) != self.index:
            await interaction.response.send_message(
                'Этот вопрос уже пройден.', ephemeral=True
            )
            return False
        return True

    async def handle_select(self, interaction, values):
        if not await self._check_author(interaction):
            return
        self.selected = list(values)
        question = RECRUITMENT_QUESTIONS[self.index]
        labels = [
            option['label'] for option in question.get('options', [])
            if option['value'] in self.selected
        ]
        await interaction.response.edit_message(
            embed=discord.Embed(
                title='⚔️ Любимые активности',
                description=(
                    '**Выбрано:**\n' + '\n'.join(f'• {label}' for label in labels) +
                    '\n\nНажми **Готово**, когда закончишь, или выбери ещё.'
                ),
                color=discord.Color.teal()
            ),
            view=self
        )

    async def handle_done(self, interaction):
        if not await self._check_author(interaction):
            return
        if not self.selected:
            await interaction.response.send_message(
                'Выбери хотя бы один вариант или нажми «Пропустить».',
                ephemeral=True
            )
            return
        question = RECRUITMENT_QUESTIONS[self.index]
        labels = [
            option['label'] for option in question.get('options', [])
            if option['value'] in self.selected
        ]
        value = ', '.join(labels)
        self.cog._save_answer(self.member.id, self.index, value)
        await interaction.response.edit_message(
            embed=_build_answered_embed(self.index, value), view=None
        )
        await self.cog._advance_question(self.member, self.dm_channel)

    async def handle_skip(self, interaction):
        if not await self._check_author(interaction):
            return
        self.cog._save_answer(self.member.id, self.index, 'Не указано')
        await interaction.response.edit_message(
            embed=_build_answered_embed(self.index, 'Не указано'), view=None
        )
        await self.cog._advance_question(self.member, self.dm_channel)


class VerificationPanelView(discord.ui.View):
    """Постоянная панель верификации (кнопка не протухает благодаря custom_id)."""

    def __init__(self, cog: "Verification"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Верифицироваться", emoji="✅",
                       style=discord.ButtonStyle.success, custom_id="ordis:verification")
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._handle_verify_button(interaction)


class RulesConsentView(discord.ui.View):
    """Постоянная кнопка согласия с правилами (обязательный шаг верификации)."""

    def __init__(self, cog: "Verification"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Я ознакомился с правилами", emoji="✅",
                       style=discord.ButtonStyle.success, custom_id="ordis:rules_accept")
    async def accept_rules(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._handle_rules_accept(interaction)


def _build_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="✅ Верификация в клан",
        description=(
            "Добро пожаловать в **Arasaka Plaza**!\n\n"
            "Нажмите кнопку ниже — бот напишет вам в **ЛС** и попросит указать "
            "ваш игровой ник.\n\n"
            "**Порядок верификации:**\n"
            "1. Указать игровой ник в ЛС.\n"
            "2. Заполнить анкету рекрута.\n"
            "3. Прочитать правила и нажать ✅ «Я ознакомился с правилами».\n\n"
            "Роль **«Участник клана»** выдаётся только после согласия с правилами.\n\n"
            "**Требования к нику:**\n"
            f"• Максимум **{NICKNAME_MAX_LENGTH}** символов\n"
            "• Только латинские буквы, цифры, `_`, `-`, `.`, `[`, `]` и пробел\n"
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text=PANEL_FOOTER_MARKER)
    return embed


def _build_rules_consent_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📜 Ознакомление с правилами",
        description=(
            "Это **обязательный шаг** после заполнения анкеты.\n\n"
            "Пожалуйста, внимательно прочитайте правила клана в этом канале. "
            "Когда закончите, нажмите кнопку ниже — после этого бот выдаст "
            "роль **«Участник клана»**.\n\n"
            "_Если вы ещё не указали игровой ник или не заполнили анкету, "
            "сначала завершите верификацию в канале верификации._"
        ),
        color=discord.Color.green()
    )
    embed.set_footer(text=RULES_PANEL_FOOTER_MARKER)
    return embed


class Verification(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        # Хранение состояния анкеты: {user_id: current_question_index}
        self._questionnaire_state = {}
        # Хранение ответов: {user_id: {key: answer}}
        self._questionnaire_answers = {}
        # Пользователи, которые ждут запроса ника в ЛС
        self._nick_state = set()
        # Однократная ретро-пометка уже верифицированных участников
        self._rules_backfill_done = False
        # Регистрируем постоянные панели (кнопки работают после рестартов)
        self._panel_view = VerificationPanelView(self)
        self._rules_view = RulesConsentView(self)
        bot.add_view(self._panel_view)
        bot.add_view(self._rules_view)

    # ==================== ПАНЕЛЬ ВЕРИФИКАЦИИ ====================

    @commands.Cog.listener()
    async def on_ready(self):
        await self._ensure_panel()
        await self._ensure_rules_panel()
        await self._backfill_rules_consent()

    async def _ensure_panel(self):
        """Ищет закреплённую панель верификации; редактирует или создаёт её."""
        channel = self.bot.get_channel(VERIFICATION_CHANNEL_ID)
        if not channel:
            logger.warning("[Verification] Канал верификации не найден!")
            return

        embed = _build_panel_embed()

        target = None
        try:
            for msg in await channel.pins():
                if msg.embeds and msg.embeds[0].footer.text == PANEL_FOOTER_MARKER:
                    target = msg
                    break
        except discord.HTTPException as e:
            logger.debug(f"[Verification] Не удалось получить закреплённые сообщения: {e}")

        try:
            if target:
                if not (target.embeds and target.embeds[0].description == embed.description
                        and target.embeds[0].title == embed.title):
                    await target.edit(embed=embed, view=self._panel_view)
                elif not target.components:
                    # Embed актуален, но кнопки потеряны (отправлены без view) — дотачиваем
                    await target.edit(view=self._panel_view)
                logger.debug("[Verification] Панель верификации на месте")
            else:
                # Панели нет — чистим чат (кроме сообщений бота) и создаём новую
                try:
                    await channel.purge(limit=100, check=lambda m: m.author != self.bot.user)
                except discord.HTTPException:
                    pass
                new_msg = await channel.send(embed=embed, view=self._panel_view)
                try:
                    await new_msg.pin()
                except discord.HTTPException:
                    logger.debug("[Verification] Не удалось закрепить панель")
                logger.info("[Verification] Создана новая панель верификации")
        except discord.Forbidden:
            logger.warning("[Verification] Нет прав для обновления панели верификации")
        except Exception as e:
            logger.error(f"[Verification] Ошибка панели верификации: {e}")

    async def _ensure_rules_panel(self):
        """Создаёт/обновляет закреплённое сообщение с кнопкой согласия в канале правил."""
        channel = self.bot.get_channel(RULES_CHANNEL_ID)
        if not channel:
            logger.warning("[Verification] Канал правил для согласия не найден!")
            return

        embed = _build_rules_consent_embed()
        target = None
        try:
            for msg in await channel.pins():
                if msg.embeds and msg.embeds[0].footer.text == RULES_PANEL_FOOTER_MARKER:
                    target = msg
                    break
        except discord.HTTPException as e:
            logger.debug(f"[Verification] Не удалось получить закреплённые правила: {e}")

        try:
            if target:
                if not (target.embeds and target.embeds[0].description == embed.description
                        and target.embeds[0].title == embed.title):
                    await target.edit(embed=embed, view=self._rules_view)
                    logger.info("[Verification] Панель согласия с правилами обновлена")
                else:
                    logger.info("[Verification] Панель согласия с правилами уже актуальна")
            else:
                msg = await channel.send(embed=embed, view=self._rules_view)
                try:
                    await msg.pin()
                except discord.HTTPException:
                    pass
                logger.info("[Verification] Панель согласия с правилами создана и закреплена")
        except Exception as e:
            logger.error(f"[Verification] Ошибка панели согласия с правилами: {e}")

    async def _backfill_rules_consent(self):
        """Помечает уже верифицированных участников как согласившихся с правилами."""
        if self._rules_backfill_done:
            return
        self._rules_backfill_done = True

        guild = self.bot.get_guild(GUILD_ID) if GUILD_ID else None
        if not guild:
            return
        member_role = guild.get_role(MEMBER_ROLE_ID)
        if not member_role:
            return

        updated = 0
        for member in guild.members:
            if member.bot or member_role not in member.roles:
                continue
            user = self.db.get_user(member.id)
            if not user or user.get('rules_accepted_at'):
                continue
            try:
                self.db.update_user(
                    member.id,
                    rules_accepted_at=datetime.now(timezone.utc)
                )
                updated += 1
            except Exception as e:
                logger.error(
                    f"[Verification] Не удалось пометить согласие правил "
                    f"для {member.id}: {e}"
                )

        if updated:
            logger.info(
                f"[Verification] Согласие с правилами отмечено "
                f"для {updated} уже верифицированных участников"
            )

    async def _handle_rules_accept(self, interaction: discord.Interaction):
        """Обязательное согласие с правилами: выдаёт Member после анкеты."""
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ Команда доступна только на сервере.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        guild = member.guild
        member_role = guild.get_role(MEMBER_ROLE_ID)
        guest_role = guild.get_role(GUEST_ROLE_ID)

        if not member_role:
            await interaction.followup.send(
                "❌ Ошибка конфигурации бота: роль участника не найдена. "
                "Обратитесь к администратору.",
                ephemeral=True
            )
            return

        # Уже верифицированные участники считаются согласившимися.
        if member_role in member.roles:
            user = self.db.get_user(member.id) or {}
            if not user.get('rules_accepted_at'):
                try:
                    self.db.update_user(
                        member.id,
                        rules_accepted_at=datetime.now(timezone.utc)
                    )
                except Exception as e:
                    logger.error(
                        f"[Verification] Не удалось сохранить согласие правил "
                        f"для {member.id}: {e}"
                    )
            if guest_role and guest_role in member.roles:
                try:
                    await member.remove_roles(
                        guest_role, reason="Согласие с правилами: снятие Guest"
                    )
                except Exception:
                    pass
            await interaction.followup.send(
                "✅ Вы уже верифицированы. Согласие с правилами учтено.",
                ephemeral=True
            )
            return

        user = self.db.get_user(member.id)
        if not user or not user.get('questionnaire'):
            await interaction.followup.send(
                "❌ Сначала завершите верификацию: укажите игровой ник и "
                "заполните анкету рекрута. После анкеты вернитесь сюда и "
                "нажмите кнопку ещё раз.",
                ephemeral=True
            )
            return

        if guest_role and guest_role not in member.roles:
            await interaction.followup.send(
                "❌ Согласие с правилами доступно только гостям сервера.",
                ephemeral=True
            )
            return

        if member.guild_permissions.administrator:
            await interaction.followup.send(
                "❌ Этот шаг предназначен для новых участников. "
                "У вас есть права администратора.",
                ephemeral=True
            )
            return

        if guild.me.top_role.position <= member.top_role.position:
            await interaction.followup.send(
                "❌ У бота недостаточно прав для выдачи роли. "
                "Обратитесь к администратору сервера.",
                ephemeral=True
            )
            return

        try:
            await member.add_roles(
                member_role, reason="Согласие с правилами: выдача Member"
            )
            if guest_role and guest_role in member.roles:
                await member.remove_roles(
                    guest_role, reason="Согласие с правилами: снятие Guest"
                )
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ Не удалось выдать роль из-за ограничений прав. "
                "Обратитесь к администратору сервера.",
                ephemeral=True
            )
            return
        except Exception as e:
            logger.error(
                f"[Verification] Ошибка выдачи Member после согласия "
                f"с правилами {member.id}: {e}"
            )
            await interaction.followup.send(
                "❌ Произошла ошибка при выдаче роли. Попробуйте позже.",
                ephemeral=True
            )
            return

        try:
            self.db.update_user(
                member.id,
                rules_accepted_at=datetime.now(timezone.utc)
            )
        except Exception as e:
            logger.error(
                f"[Verification] Не удалось сохранить согласие с правилами "
                f"для {member.id}: {e}"
            )

        await interaction.followup.send(
            "✅ Спасибо! Вы подтвердили, что ознакомились с правилами клана. "
            "Вам выдана роль **«Участник клана»**.",
            ephemeral=True
        )

        channel = self.bot.get_channel(VERIFICATION_CHANNEL_ID)
        if channel:
            try:
                await channel.send(
                    f"✅ {member.mention} принял правила и получил роль участника!",
                    delete_after=30
                )
            except Exception:
                pass

        achievements_cog = self.bot.get_cog("Achievements")
        if achievements_cog:
            try:
                await achievements_cog.sync_achievements(
                    member.id, member=member, notify=True
                )
            except Exception as e:
                logger.error(
                    f"[Verification] Не удалось синхронизировать достижения "
                    f"после согласия с правилами {member.id}: {e}"
                )

    async def _handle_verify_button(self, interaction: discord.Interaction):
        """Кнопка «Верифицироваться» — ephemeral-ответ + запрос ника в ЛС."""
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ Команда доступна только на сервере.", ephemeral=True)
            return

        member_role = interaction.guild.get_role(MEMBER_ROLE_ID)
        guest_role = interaction.guild.get_role(GUEST_ROLE_ID)

        if member_role and member_role in member.roles:
            await interaction.response.send_message(
                "✅ Вы уже верифицированы!", ephemeral=True)
            return
        if guest_role and guest_role not in member.roles:
            await interaction.response.send_message(
                "❌ Верификация доступна только гостям сервера.", ephemeral=True)
            return

        bot_member = interaction.guild.me
        if member.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ Бот не может верифицировать пользователей с правами администратора. "
                "Обратитесь к администрации.", ephemeral=True)
            return
        if bot_member.top_role.position <= member.top_role.position:
            await interaction.response.send_message(
                "❌ У бота недостаточно прав для верификации этого пользователя. "
                "Обратитесь к администратору сервера.", ephemeral=True)
            return
        if not guest_role or not member_role:
            await interaction.response.send_message(
                "❌ Ошибка конфигурации бота. Обратитесь к администратору.", ephemeral=True)
            return

        # Ник и анкета уже есть — остался только обязательный шаг с правилами.
        user = self.db.get_user(member.id)
        if user and user.get('questionnaire'):
            rules_channel = self.bot.get_channel(RULES_CHANNEL_ID)
            rules_mention = rules_channel.mention if rules_channel else f"<#{RULES_CHANNEL_ID}>"
            await interaction.response.send_message(
                f"✅ Ваш ник и анкета уже сохранены.\n\n"
                f"Осталось прочитать правила в канале {rules_mention} и нажать "
                f"кнопку ✅ «Я ознакомился с правилами» — после этого вы получите "
                f"роль **«Участник клана»**.",
                ephemeral=True
            )
            return

        # Ephemeral-подтверждение, дальше всё в ЛС
        await interaction.response.send_message(
            "📨 Я отправил вам в **ЛС** — напишите там свой игровой ник. "
            "Если ЛС от бота закрыты, разрешите их в настройках приватности сервера.",
            ephemeral=True)
        await self._ask_nick_in_dm(member)

    async def _ask_nick_in_dm(self, member: discord.Member):
        """Просит ник в ЛС и помечает пользователя как ожидающего ввода."""
        if member.id in self._nick_state:
            return
        self._nick_state.add(member.id)
        try:
            dm = await member.create_dm()
            embed = discord.Embed(
                title="🔑 Последний шаг — верификация",
                description=(
                    f"Привет, **{member.display_name}**!\n\n"
                    f"Напишите следующим сообщением ваш **игровой ник** — он будет "
                    f"установлен на сервере.\n\n"
                    f"**Требования:**\n"
                    f"• Максимум **{NICKNAME_MAX_LENGTH}** символов\n"
                    f"• Только латинские буквы, цифры, `_`, `-`, `.`, `[`, `]` и пробел"
                ),
                color=discord.Color.blurple()
            )
            embed.set_footer(text="Напишите ник одним сообщением")
            await dm.send(embed=embed)
        except discord.Forbidden:
            self._nick_state.discard(member.id)
            logger.debug(f"[Verification] ЛС закрыты для {member.id} (запрос ника)")
        except Exception as e:
            self._nick_state.discard(member.id)
            logger.error(f"[Verification] Ошибка запроса ника у {member.id}: {e}")

    async def _handle_nick_in_dm(self, message: discord.Message):
        """Обработка ника, присланного в ЛС после нажатия кнопки."""
        user_id = message.author.id
        nick = message.content.strip()

        guild = self.bot.get_guild(GUILD_ID) if GUILD_ID else (self.bot.guilds[0] if self.bot.guilds else None)
        member = guild.get_member(user_id) if guild else None

        def dm_reply(text, color=discord.Color.red()):
            return message.channel.send(embed=discord.Embed(description=text, color=color))

        if member is None:
            await dm_reply("❌ Не могу найти вас на сервере — зайдите на сервер и попробуйте снова.")
            return

        error = self._validate_nick(nick)
        if error:
            self._try_nickname_autocorrect(nick)
            await dm_reply(error)
            return

        guest_role = guild.get_role(GUEST_ROLE_ID)
        member_role = guild.get_role(MEMBER_ROLE_ID)

        if member.guild_permissions.administrator:
            await dm_reply("❌ Бот не может верифицировать пользователей с правами администратора.")
            return
        if guild.me.top_role.position <= member.top_role.position:
            await dm_reply("❌ У бота недостаточно прав для верификации вас. Обратитесь к администратору сервера.")
            return
        if not guest_role or not member_role:
            await dm_reply("❌ Ошибка конфигурации бота. Обратитесь к администратору.")
            return

        try:
            await member.edit(nick=nick, reason="Верификация: установка игрового ника")
        except discord.Forbidden:
            await dm_reply("К сожалению, верификация не прошла из-за ограничений прав. "
                           "Обратитесь к администратору сервера.")
            return
        except Exception as e:
            logger.error(f"[Verification] Непредвиденная ошибка верификации {user_id}: {e}")
            await dm_reply("Произошла непредвиденная ошибка. Попробуйте позже или обратитесь к основателю клана.")
            return

        self._nick_state.discard(user_id)

        rules_channel = self.bot.get_channel(RULES_CHANNEL_ID)
        rules_mention = rules_channel.mention if rules_channel else f"<#{RULES_CHANNEL_ID}>"
        await dm_reply(
            f"✅ Ник **{nick}** установлен!\n\n"
            f"Осталось два обязательных шага:\n"
            f"1. Заполнить анкету рекрута — вопросы уже отправляю в ЛС.\n"
            f"2. Прочитать правила в канале {rules_mention} и нажать "
            f"кнопку ✅ «Я ознакомился с правилами».\n\n"
            f"Роль **«Участник клана»** будет выдана только после согласия с правилами.",
            discord.Color.green()
        )

        # Подтверждение в канале верификации
        channel = guild.get_channel(VERIFICATION_CHANNEL_ID)
        if channel:
            try:
                await channel.send(
                    f"✅ {member.mention} указал игровой ник. "
                    f"Осталось: анкета и согласие с правилами.",
                    delete_after=30
                )
            except Exception:
                pass

        # Запускаем анкету рекрутинга через ЛС
        try:
            await self._start_questionnaire(member)
        except Exception as e:
            logger.error(f"[Verification] Не удалось запустить анкету для {user_id}: {e}")

    def _try_nickname_autocorrect(self, nick):
        """Хук на будущее: припаркованные подсказки при невалидном нике."""
        logger.debug(f"[Verification] Отклонён ник: {nick!r} (некорректный формат)")

    def _validate_nick(self, nick: str):
        """Возвращает строку ошибки или None, если ник корректен."""
        if not nick:
            return "Ник не может быть пустым. Напишите ваш игровой ник одним сообщением."
        if len(nick) > NICKNAME_MAX_LENGTH:
            return f"❌ Ник слишком длинный! Максимум {NICKNAME_MAX_LENGTH} символов."
        if not re.match(NICKNAME_ALLOWED, nick):
            return ("❌ Ник может содержать только латинские буквы, цифры, символы "
                    "`_`, `-`, `.`, `[`, `]` и пробел.")
        return None

    # ==================== ВХОД И СТАРЫЙ ПУТЬ ВЕРИФИКАЦИИ ====================

    @commands.Cog.listener()
    async def on_member_join(self, member):
        """Приветствие нового участника и выдача роли "Гость" при входе."""
        welcome_channel = self.bot.get_channel(WELCOME_CHANNEL_ID)
        verification_channel = self.bot.get_channel(VERIFICATION_CHANNEL_ID)
        guest_role = member.guild.get_role(GUEST_ROLE_ID)

        if guest_role:
            await member.add_roles(guest_role)

        # Создаём запись пользователя с реальной датой вступления из Discord
        real_joined = member.joined_at.strftime('%d.%m.%Y') if member.joined_at else None
        self.db.get_user(member.id, joined_at=real_joined)

        await welcome_channel.send(
            f"Добро пожаловать, {member.mention}! "
            f"Нажмите кнопку «✅ Верифицироваться» в канале {verification_channel.mention}.",
            delete_after=60
        )

    @commands.Cog.listener()
    async def on_message(self, message):
        """Ответы анкеты/ника в ЛС + очистка канала верификации от посторонних сообщений."""
        if message.author == self.bot.user:
            return

        # === ОБРАБОТКА ЛС (анкета / ник) ===
        if isinstance(message.channel, discord.DMChannel):
            user_id = message.author.id
            if user_id in self._questionnaire_state:
                await self._handle_questionnaire_answer(message)
                return
            if user_id in self._nick_state:
                await self._handle_nick_in_dm(message)
                return
            return

        # === КАНАЛ ВЕРИФИКАЦИИ: чистим от посторонних сообщений ===
        if message.channel.id == VERIFICATION_CHANNEL_ID:
            # Панель бота остаётся, чужие сообщения удаляем; гостям подсказываем кнопку
            await message.channel.purge(limit=100, check=lambda m: m.author != self.bot.user)
            logger.debug(
                f"[Verification] Сообщение удалено: {message.author} — "
                f"top_role={message.author.top_role.name} "
                f"(bot top_role={message.channel.guild.me.top_role.name})"
            )

    # ==================== СИСТЕМА АНКЕТЫ ====================

    async def _start_questionnaire(self, member):
        """Начинает анкету рекрутинга — отправляет первый вопрос в ЛС."""
        user_id = member.id

        # Проверяем, не заполнена ли уже анкета
        user_data = self.db.get_user(user_id)
        if user_data.get('questionnaire'):
            logger.debug(f"[Questionnaire] Анкета уже заполнена для {user_id}")
            return

        # Проверяем, не в процессе ли уже
        if user_id in self._questionnaire_state:
            return

        dm_channel = await member.create_dm()
        await dm_channel.send(embed=_build_welcome_embed(member))

        # Начинаем с вопроса 0
        self._questionnaire_state[user_id] = 0
        await self._send_current_question(member, dm_channel)

    def _save_answer(self, user_id, q_index, answer):
        """Сохраняет ответ на текущий вопрос."""
        question = RECRUITMENT_QUESTIONS[q_index]
        value = str(answer or '').strip() or 'Не указано'
        if user_id not in self._questionnaire_answers:
            self._questionnaire_answers[user_id] = {}
        self._questionnaire_answers[user_id][question['key']] = value

    async def _advance_question(self, member, dm_channel):
        """Переходит к следующему вопросу или завершает анкету."""
        user_id = member.id
        q_index = self._questionnaire_state.get(user_id)
        if q_index is None:
            return

        next_index = q_index + 1
        if next_index >= len(RECRUITMENT_QUESTIONS):
            await self._complete_questionnaire(member)
        else:
            self._questionnaire_state[user_id] = next_index
            await self._send_current_question(member, dm_channel)

    async def _send_current_question(self, member, dm_channel):
        """Отправляет текущий вопрос из анкеты."""
        user_id = member.id
        q_index = self._questionnaire_state.get(user_id)

        if q_index is None or q_index >= len(RECRUITMENT_QUESTIONS):
            return

        question = RECRUITMENT_QUESTIONS[q_index]
        embed = _build_question_embed(q_index)

        view = None
        if question.get('type') == 'choice':
            view = QuestionChoiceView(self, member, q_index, dm_channel)
        elif question.get('type') == 'multi':
            view = QuestionMultiView(self, member, q_index, dm_channel)

        await dm_channel.send(embed=embed, view=view)

    async def _handle_questionnaire_answer(self, message):
        """Обрабатывает текстовый ответ на вопрос анкеты."""
        user_id = message.author.id
        q_index = self._questionnaire_state.get(user_id)

        if q_index is None or q_index >= len(RECRUITMENT_QUESTIONS):
            return

        answer = message.content.strip()

        # Пропуск вопроса
        if answer.lower() in ['-', 'пропустить', 'skip', '']:
            answer = 'Не указано'

        self._save_answer(user_id, q_index, answer)

        # Удаляем сообщение с ответом из ЛС, чтобы не засорять переписку
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await self._advance_question(message.author, message.channel)

    async def _complete_questionnaire(self, member):
        """Завершает анкету — сохраняет в БД и отправляет в канал рекрутинга."""
        user_id = member.id
        answers = self._questionnaire_answers.pop(user_id, {})
        self._questionnaire_state.pop(user_id, None)

        # Сохраняем в БД
        questionnaire_data = {
            'filled_at': datetime.now().strftime('%d.%m.%Y %H:%M'),
            'user_id': str(user_id),
            'username': member.display_name,
        }
        for q in RECRUITMENT_QUESTIONS:
            questionnaire_data[q['key']] = answers.get(q['key'], 'Не указано')

        self.db.update_user(user_id, questionnaire=questionnaire_data)

        # Централизованная проверка: анкета + всё остальное, что уже выполнено.
        achievements_cog = self.bot.get_cog("Achievements")
        if achievements_cog:
            try:
                await achievements_cog.sync_achievements(user_id, member=member, notify=True)
            except Exception as e:
                logger.error(f"[Questionnaire] Не удалось синхронизировать достижения: {e}")

        # Если пользователь указал имя — добавляем его в скобках к нику на сервере
        real_name = (answers.get('name') or '').strip()
        if real_name and real_name.lower() not in ['не указано', '-', 'пропустить', 'skip', '']:
            try:
                current_nick = member.display_name
                # Проверяем, нет ли уже скобок с именем
                if '(' not in current_nick and ')' not in current_nick:
                    new_nick = f"{current_nick} ({real_name})"
                    # Ограничение на 32 символа
                    if len(new_nick) <= 32:
                        await member.edit(nick=new_nick)
                        logger.debug(f"[Questionnaire] Ник изменён на '{new_nick}' для {user_id}")
                    else:
                        # Обрезаем игровой ник если слишком длинный
                        max_game_nick_len = 32 - len(real_name) - 4  # 4 = " ()"
                        if max_game_nick_len > 5:
                            trimmed_nick = current_nick[:max_game_nick_len]
                            new_nick = f"{trimmed_nick} ({real_name})"
                            await member.edit(nick=new_nick)
                            logger.debug(f"[Questionnaire] Ник изменён на '{new_nick}' (обрезан) для {user_id}")
            except discord.Forbidden:
                logger.debug(f"[Questionnaire] Нет прав для изменения ника {user_id}")
            except Exception as e:
                logger.error(f"[Questionnaire] Ошибка изменения ника {user_id}: {e}")

        # Отправляем подтверждение в ЛС
        try:
            dm_channel = await member.create_dm()
            rules_channel = self.bot.get_channel(RULES_CHANNEL_ID)
            rules_mention = rules_channel.mention if rules_channel else f"<#{RULES_CHANNEL_ID}>"
            embed = discord.Embed(
                title="✅ Анкета заполнена!",
                description=(
                    "Спасибо за заполнение анкеты! 🎉\n"
                    "Твоя заявка отправлена администрации.\n\n"
                    f"**Последний обязательный шаг:** перейди в канал {rules_mention}, "
                    "внимательно прочитай правила и нажми кнопку ✅ "
                    "«Я ознакомился с правилами» под сообщением.\n\n"
                    "После этого бот выдаст тебе роль **«Участник клана»**. "
                    "Добро пожаловать в **Arasaka Plaza**!"
                ),
                color=discord.Color.green()
            )
            summary_fields = [
                ('name', '👋 Имя'),
                ('activity', '🕒 Активность'),
                ('favorite_activities', '⚔️ Любимые активности'),
                ('voice_chat', '🎙️ Голосовой чат'),
            ]
            for key, title in summary_fields:
                value = answers.get(key)
                if value and value != 'Не указано':
                    embed.add_field(name=title, value=_truncate(value, 256), inline=True)
            embed.set_footer(text="Анкету можно посмотреть на сайте клана")
            await dm_channel.send(embed=embed)
        except Exception:
            pass

        # Отправляем анкету в канал рекрутинга
        await self._send_recruitment_embed(member, questionnaire_data)

    async def _send_recruitment_embed(self, member, data):
        """Отправляет заполненную анкету в канал рекрутинга по категориям."""
        channel = self.bot.get_channel(RECRUITMENT_CHANNEL_ID)
        if not channel:
            logger.error(f"[Questionnaire] Канал рекрутинга {RECRUITMENT_CHANNEL_ID} не найден!")
            return

        embeds = []
        for category, meta in QUESTIONNAIRE_CATEGORIES.items():
            questions = [
                q for q in RECRUITMENT_QUESTIONS
                if q.get('category') == category
            ]
            if not questions:
                continue

            embed = discord.Embed(
                title=f"📋 АНКЕТА РЕКРУТА — {meta['icon']} {meta['title']}",
                description=f"Новая анкета от {member.mention}",
                color=QUESTION_CATEGORY_COLORS.get(category, discord.Color.purple()),
                timestamp=datetime.now()
            )
            for question in questions:
                value = data.get(question['key'], 'Не указано')
                embed.add_field(
                    name=f"{question['icon']} {question['label']}",
                    value=_truncate(value, 1024),
                    inline=False,
                )
            embed.set_footer(
                text=f"ID: {member.id} | Заполнено: {data.get('filled_at', 'N/A')}"
            )
            embeds.append(embed)

        try:
            for embed in embeds:
                await channel.send(embed=embed)
            logger.debug(f"[Questionnaire] Анкета {member.id} отправлена в канал рекрутинга")
        except Exception as e:
            logger.error(f"[Questionnaire] Ошибка отправки анкеты: {e}")

    # ==================== КОМАНДА МАССОВОЙ РАССЫЛКИ АНКЕТЫ ====================

    @commands.hybrid_command(name="sendquestionnaire",
                             description="Отправить анкету рекрутинга всем участникам в ЛС")
    @commands.has_permissions(administrator=True)
    async def send_questionnaire_to_all(self, ctx):
        """Отправляет анкету рекрутинга всем участникам сервера в ЛС (только для администрации)"""
        if not isinstance(ctx.interaction, discord.Interaction):
            await ctx.message.delete()

        msg = await ctx.send("⏳ Начинаю отправку анкет всем участникам...")

        sent_count = 0
        fail_count = 0
        already_filled = 0

        for member in ctx.guild.members:
            if member.bot:
                continue

            user_id = member.id

            # Проверяем, не заполнена ли уже анкета
            user_data = self.db.get_user(user_id)
            if user_data.get('questionnaire'):
                already_filled += 1
                continue

            # Проверяем, не в процессе ли уже
            if user_id in self._questionnaire_state:
                continue

            try:
                dm_channel = await member.create_dm()
                await dm_channel.send(embed=_build_welcome_embed(member))

                # Начинаем анкету
                self._questionnaire_state[user_id] = 0
                await self._send_current_question(member, dm_channel)
                sent_count += 1

                # Небольшая задержка, чтобы не спамить Discord API
                await asyncio.sleep(0.5)

            except discord.Forbidden:
                fail_count += 1
            except Exception as e:
                logger.error(f"[MassQuestionnaire] Ошибка для {user_id}: {e}")
                fail_count += 1

        # Отправляем отчёт
        report = (
            f"📊 **Отчёт о массовой отправке анкет:**\n"
            f"✅ Отправлено: **{sent_count}**\n"
            f"❌ Ошибок (ЛС закрыты): **{fail_count}**\n"
            f"⏭️ Уже заполнено: **{already_filled}**"
        )
        await msg.edit(content=report)


async def setup(bot):
    await bot.add_cog(Verification(bot))
