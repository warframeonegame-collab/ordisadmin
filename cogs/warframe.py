import discord
from discord.ext import commands, tasks
import httpx
import logging
import os
import io
import traceback
from datetime import datetime, timezone

# Импортируем менеджер ошибок бота
from bot import bot_errors
from utils.warframe_i18n import (
    CYCLE_TRANSLATIONS,
    DUVIRI_STATE_TRANSLATIONS,
    translate_baro_location,
    translate_item,
    translate_twitch_message,
)

WARFRAME_API = "https://api.warframestat.us/pc/"
WARFRAME_COLOR = discord.Color.from_rgb(255, 185, 15)

BARO_NOTIFY_CHANNEL_ID = 1255444820902543380
WARFRAME_INFO_CHANNEL_ID = 1514184364941119528


# Один общий клиент httpx (переиспользуем соединения вместо создания клиента на каждый запрос)
_http_client: httpx.AsyncClient | None = None


async def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=120, headers={"User-Agent": "OrdisBot/1.0"}
        )
    return _http_client


async def fetch_warframe_data(retries=3):
    """Получает данные Warframe API с повторными попытками."""
    client = await _get_http_client()
    for attempt in range(retries):
        try:
            r = await client.get(WARFRAME_API)
            r.raise_for_status()
            return r.json()
        except httpx.ReadTimeout:
            print(f"[Warframe] API таймаут (попытка {attempt + 1}/{retries})")
            if attempt < retries - 1:
                import asyncio as _aio
                await _aio.sleep(5)
            else:
                raise


class WarframeView(discord.ui.View):
    """View с кнопкой для переключения между таймерами и ротацией Дувири."""

    def __init__(self, main_embed: discord.Embed, rotation_embed: discord.Embed):
        super().__init__(timeout=300)
        self.main_embed = main_embed
        self.rotation_embed = rotation_embed
        self.showing_rotation = False

    @discord.ui.button(label="🔄 Цепь Дувири", style=discord.ButtonStyle.primary)
    async def toggle_rotation(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.showing_rotation:
            await interaction.response.edit_message(embed=self.main_embed, view=self)
            button.label = "🔄 Цепь Дувири"
            self.showing_rotation = False
        else:
            await interaction.response.edit_message(embed=self.rotation_embed, view=self)
            button.label = "🌍 Таймеры"
            self.showing_rotation = True

    async def on_timeout(self):
        self.stop()


class Warframe(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._baro_notified = False
        self._main_message_id = None
        self._notified_news_ids = set()
        self._twitch_drops_message_id = None
        print("[Warframe] Ког инициализирован")

    @commands.Cog.listener()
    async def on_ready(self):
        print("[Warframe] on_ready — очистка канала и первая отправка...")
        info_channel = self.bot.get_channel(WARFRAME_INFO_CHANNEL_ID)
        if info_channel:
            # Очищаем канал
            try:
                await info_channel.purge()
                print("[Warframe] Канал таймеров очищен")
            except Exception as e:
                print(f"[Warframe] Ошибка очистки канала: {e}")

        try:
            data = await fetch_warframe_data()
            print(f"[Warframe] API отвечает, info_channel найден: {info_channel is not None}")
            if info_channel:
                await self._handle_baro(data.get("voidTrader", {}))
                await self._build_and_send_main_embed(data, info_channel)
                await self._check_twitch_drops(data)
                print("[Warframe] Начальное обновление выполнено!")
            else:
                print(f"[Warframe] ОШИБКА: Канал {WARFRAME_INFO_CHANNEL_ID} не найден!")
            # Запускаем цикл обновлений
            if not self.warframe_update_loop.is_running():
                self.warframe_update_loop.start()
                print("[Warframe] Цикл обновлений запущен!")
        except Exception as e:
            print(f"[Warframe] ОШИБКА: {e}")
            import traceback
            traceback.print_exc()

    # ==================== ЦИКЛ ====================

    @tasks.loop(minutes=5)
    async def warframe_update_loop(self):
        try:
            data = await fetch_warframe_data()
        except Exception as e:
            logging.error(f"[Warframe] Ошибка API: {e}")
            return

        info_channel = self.bot.get_channel(WARFRAME_INFO_CHANNEL_ID)
        if not info_channel:
            logging.warning("[Warframe] Канал таймеров не найден!")
            return

        await self._handle_baro(data.get("voidTrader", {}))
        await self._build_and_send_main_embed(data, info_channel)
        
        # Twitch Drops — оборачиваем в try, чтобы краш не валил весь цикл
        try:
            await self._check_twitch_drops(data)
        except Exception as e:
            logging.error(f"[Warframe] Ошибка в _check_twitch_drops: {e}")
            traceback.print_exc()
            try:
                bot_errors.add_error(
                    error_type="WarframeTwitchDrops",
                    error_message=str(e),
                    source="warframe_update_loop",
                    details={'traceback': traceback.format_exc()[:2000]}
                )
            except Exception:
                pass

    @warframe_update_loop.before_loop
    async def before_warframe_loop(self):
        await self.bot.wait_until_ready()

    @warframe_update_loop.error
    async def warframe_loop_error(self, error):
        logging.error(f"[Warframe] Ошибка в цикле: {error}")

    # ==================== БАРО КИ'ТИР ====================

    async def _handle_baro(self, vt):
        """Отправляет уведомление о прибытии Баро в канал уведомлений (только 1 раз)."""
        if not vt:
            return

        now = datetime.now(timezone.utc)
        activation = vt.get("activation", "")
        expiry = vt.get("expiry", "")
        location = translate_baro_location(vt.get("location"))
        inventory = vt.get("inventory", [])

        is_here = False
        if activation:
            try:
                act_dt = datetime.fromisoformat(activation.replace("Z", "+00:00"))
                is_here = now >= act_dt
            except Exception:
                pass

        if is_here and inventory and not self._baro_notified:
            self._baro_notified = True
            notify_channel = self.bot.get_channel(BARO_NOTIFY_CHANNEL_ID)
            if notify_channel:
                items_text = []
                file_lines = []
                for item in inventory:
                    name = translate_item(item.get("item", "?"))
                    ducats = item.get("ducats", 0)
                    credits = item.get("credits", 0)
                    ducats_str = f"{int(ducats):,}".replace(",", " ") if str(ducats).isdigit() else str(ducats)
                    credits_str = f"{int(credits):,}".replace(",", " ") if str(credits).isdigit() else str(credits)
                    items_text.append(f"**{name}** — <:OldDucats:1512114394094502050> {ducats_str} | <:Credits:1514175092035424319> {credits_str}")
                    file_lines.append(f"- {name} — {ducats_str} дукатов, {credits_str} кредитов")

                site_url = os.getenv("SITE_URL", "https://ordis.bothost.tech").rstrip("/")
                timers_url = f"{site_url}/timers"

                embed = discord.Embed(
                    title="🛒 Баро Ки'Тир прибыл!",
                    description=(
                        f"📍 **Локация:** {location}\n"
                        f"📦 **Товаров:** {len(inventory)}\n"
                        f"🔗 Полный список: {timers_url}"
                    ),
                    color=WARFRAME_COLOR,
                    timestamp=datetime.now(timezone.utc)
                )

                # Превью товаров в embed (лимиты Discord: 25 полей, ~6000 символов)
                max_item_fields = 21
                max_item_chars = 4200
                overflow = 0
                used_chars = len(embed.description or "")
                chunk = []
                chunk_len = 0
                for line in items_text:
                    line_len = len(line) + 1
                    if len(embed.fields) >= max_item_fields or used_chars + line_len > max_item_chars:
                        overflow += 1
                        continue
                    if chunk and chunk_len + line_len > 1000:
                        embed.add_field(name="\u200b", value="\n".join(chunk), inline=True)
                        used_chars += chunk_len
                        chunk = []
                        chunk_len = 0
                        if len(embed.fields) >= max_item_fields or used_chars + line_len > max_item_chars:
                            overflow += 1
                            continue
                    chunk.append(line)
                    chunk_len += line_len
                    if len(chunk) >= 2:
                        embed.add_field(name="\u200b", value="\n".join(chunk), inline=True)
                        used_chars += chunk_len
                        chunk = []
                        chunk_len = 0
                if chunk:
                    if len(embed.fields) < max_item_fields and used_chars + chunk_len <= max_item_chars:
                        embed.add_field(name="\u200b", value="\n".join(chunk), inline=True)
                        used_chars += chunk_len
                    else:
                        overflow += len(chunk)

                if overflow > 0:
                    embed.add_field(
                        name="📋 Полный список",
                        value=f"Показано {len(inventory) - overflow} из {len(inventory)}. Остальное — в файле ниже и на сайте: {timers_url}",
                        inline=False,
                    )

                if expiry and len(embed.fields) < 25:
                    try:
                        exp_dt = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                        diff = exp_dt - now
                        hours = int(diff.total_seconds() // 3600)
                        mins = int((diff.total_seconds() % 3600) // 60)
                        embed.add_field(name="⏳ Улетает через", value=f"~{hours}ч {mins}м", inline=True)
                    except Exception:
                        pass

                embed.set_footer(text="Данные: warframestat.us • Полный ассортимент на сайте")

                attachments = []
                if file_lines:
                    content = "\n".join([
                        f"Баро Ки'Тир — {location}",
                        f"Товаров: {len(file_lines)}",
                        f"Сайт: {timers_url}",
                        "",
                        *file_lines,
                    ])
                    attachments.append(discord.File(io.BytesIO(content.encode("utf-8")), filename="baro_inventory.txt"))

                await notify_channel.send(embed=embed, files=attachments or None)

        if not is_here and self._baro_notified:
            self._baro_notified = False

    # ==================== СБОРКА ОДНОГО EMBED'А ====================

    async def _build_and_send_main_embed(self, data, info_channel):
        """Собирает один общий embed со всеми таймерами + состояние цепи и отправляет/редактирует."""
        now = datetime.now(timezone.utc)
        all_lines = []

        # --- Баро ---
        vt = data.get("voidTrader", {})
        if vt:
            activation = vt.get("activation", "")
            expiry = vt.get("expiry", "")
            location = translate_baro_location(vt.get("location"))

            is_here = False
            if activation:
                try:
                    act_dt = datetime.fromisoformat(activation.replace("Z", "+00:00"))
                    is_here = now >= act_dt
                except Exception:
                    pass

            if not is_here and activation:
                try:
                    act_dt = datetime.fromisoformat(activation.replace("Z", "+00:00"))
                    diff = act_dt - now
                    if diff.total_seconds() > 0:
                        days = int(diff.total_seconds() // 86400)
                        hours = int((diff.total_seconds() % 86400) // 3600)
                        mins = int((diff.total_seconds() % 3600) // 60)
                        all_lines.append(f"🕐 **Баро Ки'Тир** прибудет через: **{days}д {hours}ч {mins}м**")
                    else:
                        all_lines.append("🕐 **Баро Ки'Тир** только что прибыл!")
                except Exception:
                    pass
            elif is_here and expiry:
                try:
                    exp_dt = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                    diff = exp_dt - now
                    if diff.total_seconds() > 0:
                        hours = int(diff.total_seconds() // 3600)
                        mins = int((diff.total_seconds() % 3600) // 60)
                        all_lines.append(f"🕐 **Баро Ки'Тир** улетает через: **{hours}ч {mins}м**")
                    else:
                        all_lines.append("🕐 **Баро Ки'Тир** улетел!")
                except Exception:
                    pass
            all_lines.append(f"📍 **Локация**: {location}")
            all_lines.append("")

        # --- Циклы мира ---
        cetus = data.get("cetusCycle", {})
        if cetus:
            state = CYCLE_TRANSLATIONS.get(cetus.get("state", ""), cetus.get("state", "?"))
            emoji = "☀️" if cetus.get("isDay", True) else "🌙"
            try:
                exp_dt = datetime.fromisoformat(cetus.get("expiry", "").replace("Z", "+00:00"))
                diff = exp_dt - now
                total_mins = max(0, int(diff.total_seconds() // 60))
                hours = total_mins // 60
                mins = total_mins % 60
                all_lines.append(f"{emoji} **Равнины Эйдолона**: {state} (до смены: {hours}ч {mins}м)")
            except Exception:
                all_lines.append(f"{emoji} **Равнины Эйдолона**: {state}")

        vallis = data.get("vallisCycle", {})
        if vallis:
            state = CYCLE_TRANSLATIONS.get(vallis.get("state", ""), vallis.get("state", "?"))
            emoji = "🔥" if vallis.get("isWarm", False) else "❄️"
            try:
                exp_dt = datetime.fromisoformat(vallis.get("expiry", "").replace("Z", "+00:00"))
                diff = exp_dt - now
                total_mins = max(0, int(diff.total_seconds() // 60))
                hours = total_mins // 60
                mins = total_mins % 60
                all_lines.append(f"{emoji} **Долина Сфер**: {state} (до смены: {hours}ч {mins}м)")
            except Exception:
                all_lines.append(f"{emoji} **Долина Сфер**: {state}")

        cambion = data.get("cambionCycle", {})
        if cambion:
            state = CYCLE_TRANSLATIONS.get(cambion.get("state", ""), cambion.get("state", "?"))
            emoji = "🦠" if cambion.get("state", "") == "fass" else "🐛"
            try:
                exp_dt = datetime.fromisoformat(cambion.get("expiry", "").replace("Z", "+00:00"))
                diff = exp_dt - now
                total_mins = max(0, int(diff.total_seconds() // 60))
                hours = total_mins // 60
                mins = total_mins % 60
                all_lines.append(f"{emoji} **Камбионский Дрейф**: {state} (до смены: {hours}ч {mins}м)")
            except Exception:
                all_lines.append(f"{emoji} **Камбионский Дрейф**: {state}")

        all_lines.append("")

        # --- Состояние цепи Дувири ---
        duviri = data.get("duviriCycle", {})
        if duviri:
            state_raw = duviri.get("state", "")
            state_display = DUVIRI_STATE_TRANSLATIONS.get(state_raw, state_raw)
            all_lines.append(f"⚔️ **Цепь Дувири**: {state_display}")

            # Время до смены состояния (цикл 2 часа)
            try:
                exp_dt = datetime.fromisoformat(duviri.get("expiry", "").replace("Z", "+00:00"))
                diff = exp_dt - now
                total_mins = max(0, int(diff.total_seconds() // 60))
                hours = total_mins // 60
                mins = total_mins % 60
                all_lines.append(f"⏳ до смены состояния: {hours}ч {mins}м")
            except Exception:
                pass

        # --- Сборка embed ---
        description = "\n".join(all_lines).strip()
        embed = discord.Embed(
            title="🌌 Warframe — Таймеры и циклы",
            description=description,
            color=WARFRAME_COLOR,
            timestamp=now
        )
        embed.set_footer(text="warframestat.us • обновляется каждые 5 мин")

        # --- Сборка embed с ротацией Дувири ---
        rotation_embed = await self._build_rotation_embed(data)

        # --- Отправка/редактирование ---
        if self._main_message_id:
            try:
                msg = await info_channel.fetch_message(self._main_message_id)
                await msg.edit(embed=embed, view=WarframeView(embed, rotation_embed))
                return
            except (discord.NotFound, discord.HTTPException):
                self._main_message_id = None
            except Exception as e:
                logging.error(f"[Warframe] Ошибка редактирования сообщения: {e}")

        try:
            sent = await info_channel.send(embed=embed, view=WarframeView(embed, rotation_embed))
            self._main_message_id = sent.id
            logging.info(f"[Warframe] Отправлено главное сообщение в {info_channel.name}")
        except Exception as e:
            logging.error(f"[Warframe] Ошибка отправки: {e}")

    async def _build_rotation_embed(self, data):
        """Создаёт embed с информацией о ротации цепи Дувири."""
        duviri = data.get("duviriCycle", {})
        if not duviri:
            return discord.Embed(
                title="🔄 Ротация цепи Дувири",
                description="Нет данных о ротации.",
                color=WARFRAME_COLOR
            )

        choices = duviri.get("choices", [])
        normal_choices = []
        hard_choices = []
        for choice in choices:
            category = choice.get("categoryKey", "")
            items = choice.get("choices", [])
            if category == "EXC_NORMAL":
                normal_choices = items
            elif category == "EXC_HARD":
                hard_choices = items

        description_parts = []
        if normal_choices:
            description_parts.append(
                "**🌀 Обычная цепь (Варфреймы):**\n" +
                "\n".join(f"• {translate_item(name)}" for name in normal_choices)
            )
        if hard_choices:
            description_parts.append(
                "\n**💀 Стальной путь (Оружие):**\n" +
                "\n".join(f"• {translate_item(name)}" for name in hard_choices)
            )

        if not description_parts:
            description_parts.append("Нет данных о текущей ротации.")

        embed = discord.Embed(
            title="🔄 Ротация цепи Дувири",
            description="\n".join(description_parts),
            color=WARFRAME_COLOR,
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(text="warframestat.us • обновляется каждые 5 мин")
        return embed

    # ==================== TWITCH DROPS ====================

    async def _check_twitch_drops(self, data):
        """Проверяет новости на наличие Twitch Drops и отправляет уведомления."""
        news_list = data.get("news", [])
        if not news_list:
            return

        now = datetime.now(timezone.utc)
        notify_channel = self.bot.get_channel(BARO_NOTIFY_CHANNEL_ID)
        if not notify_channel:
            return

        for news_item in news_list:
            news_id = news_item.get("id", "")
            if not news_id:
                continue

            # Проверяем, связано ли с Twitch
            link = news_item.get("link", "")
            message = news_item.get("message", "")
            is_twitch = "twitch.tv" in link.lower() or "twitch" in message.lower()

            if not is_twitch:
                continue

            # Проверяем, не отправляли ли уже
            if news_id in self._notified_news_ids:
                continue

            # Получаем перевод
            ru_translations = news_item.get("translations", {}).get("ru", "")
            title = ru_translations if ru_translations else translate_twitch_message(message)

            # Форматируем даты
            activation = news_item.get("date", "")
            expiry = news_item.get("expiry", "")

            time_str = ""
            if activation:
                try:
                    act_dt = datetime.fromisoformat(activation.replace("Z", "+00:00"))
                    act_local = act_dt.strftime("%d.%m.%Y %H:%M")
                    time_str = f"📅 **Начало:** {act_local} МСК"
                except Exception:
                    time_str = f"📅 **Начало:** {activation}"

            if expiry:
                try:
                    exp_dt = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                    exp_local = exp_dt.strftime("%d.%m.%Y %H:%M")
                    time_str += f"\n📅 **Окончание:** {exp_local} МСК"
                except Exception:
                    time_str += f"\n📅 **Окончание:** {expiry}"

            # Собираем embed
            embed = discord.Embed(
                title=f"🎮 Twitch Drops: {title}",
                description=time_str,
                color=WARFRAME_COLOR,
                timestamp=now
            )

            # Добавляем ссылку на стрим
            if link:
                embed.add_field(name="🔗 Ссылка", value=f"[Смотреть на Twitch]({link})", inline=False)

            embed.set_footer(text="warframestat.us • обновляется каждые 5 мин")

            # Отправляем
            try:
                await notify_channel.send(embed=embed)
                self._notified_news_ids.add(news_id)
                print(f"[Warframe] Отправлено уведомление о Twitch Drops: {title}")
            except Exception as e:
                logging.error(f"[Warframe] Ошибка отправки Twitch Drops: {e}")

    # ==================== КОМАНДЫ ====================

    @commands.hybrid_command(name="update", description="Принудительно обновить данные Warframe и лидерборд")
    @commands.has_permissions(administrator=True)
    async def update_command(self, ctx):
        """Принудительно обновляет все данные (Warframe, лидерборд)."""
        if not isinstance(ctx.interaction, discord.Interaction):
            try:
                await ctx.message.delete()
            except Exception:
                pass

        await ctx.send("🔄 Запускаю обновление всех данных...", delete_after=5)
        
        try:
            # Обновляем Warframe данные
            data = await fetch_warframe_data()
            info_channel = self.bot.get_channel(WARFRAME_INFO_CHANNEL_ID)
            if info_channel:
                await self._handle_baro(data.get("voidTrader", {}))
                await self._build_and_send_main_embed(data, info_channel)
                await self._check_twitch_drops(data)
            
            # Обновляем таблицу лидеров
            leaderboard_cog = self.bot.get_cog("Leaderboard")
            if leaderboard_cog:
                await leaderboard_cog.update_leaderboard_manual(ctx)
            
            await ctx.send("✅ Все данные обновлены! (Warframe + Лидерборд)", delete_after=10)
        except Exception as e:
            await ctx.send(f"❌ Ошибка обновления: {e}", delete_after=15)
            logging.error(f"[Warframe] Ошибка в update: {e}")


async def setup(bot):
    await bot.add_cog(Warframe(bot))