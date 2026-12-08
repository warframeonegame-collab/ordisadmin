import discord
from discord.ext import commands, tasks
import logging
import re
from datetime import datetime

from utils.database import Database
from utils.rules_store import SYNC_RULES_COMMAND

class WebCommands(commands.Cog):
    """Cog для обработки команд с веб-панели"""
    
    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        self.check_commands.start()
    
    def cog_unload(self):
        self.check_commands.cancel()
    
    @tasks.loop(seconds=5)
    async def check_commands(self):
        """Забирает команды из очереди PostgreSQL (таблица pending_commands)."""
        # До готовности бота не трогаем очередь: иначе команды удалятся,
        # так и не выполнившись (каналы ещё недоступны).
        if not self.bot.is_ready():
            return
        try:
            pending = self.db.pop_pending_commands()
        except Exception as e:
            logging.error(f"[WebCommands] Ошибка чтения pending_commands: {e}")
            return
        for item in pending:
            await self.execute_command(item)
    
    async def execute_command(self, item):
        command_text = item.get('command', '')
        channel_id = item.get('channel_id')
        executor = item.get('executor', 'Unknown')
        executor_id = item.get('executor_id', '')

        # Служебная команда: обновить сообщение с правилами в канале правил
        if command_text.strip() == SYNC_RULES_COMMAND:
            cog = self.bot.get_cog('RulesPanel')
            if cog:
                logging.info(f"[WebCommands] Синхронизация правил (запросил {executor})")
                await cog.sync_from_web(executor)
            else:
                logging.error("[WebCommands] Cog RulesPanel не найден")
            return

        if not command_text or not channel_id:
            return
        
        try:
            channel = self.bot.get_channel(int(channel_id))
            if not channel:
                logging.error(f"[WebCommands] Канал {channel_id} не найден")
                return
            
            guild = channel.guild

            # Кик/бан из админки идёт отдельным форматом, не через конвертеры команд
            if command_text.strip().lower().startswith('webmod'):
                await self._execute_webmod(guild, channel, command_text, executor, executor_id)
                return

            # Определяем реального исполнителя из участников гильдии
            fake_author = None
            if executor_id:
                try:
                    member = guild.get_member(int(executor_id))
                    if member:
                        fake_author = member
                except (ValueError, TypeError):
                    pass
            
            # Fallback: используем роль бота как автора
            if fake_author is None:
                fake_author = guild.me
            
            # Проверяем, не является ли это командой botmsg (отправка ЛС от имени бота)
            if command_text.strip().startswith('botmsg'):
                await self._send_bot_message(guild, channel, command_text, executor, executor_id)
                return
            
            prefix = '.'
            content = command_text
            if not content.startswith(prefix):
                content = prefix + content
                
            logging.info(f"[WebCommands] Выполнение: {content} (от {executor} / {executor_id})")
            
            # Создаём объект сообщения через правильный конструктор
            fake_id = discord.utils.time_snowflake(datetime.utcnow())
            message_data = {
                'id': str(fake_id),
                'content': content,
                'channel_id': str(channel.id),
                'author': {
                    'id': str(fake_author.id),
                    'username': fake_author.name,
                    'discriminator': getattr(fake_author, 'discriminator', '0'),
                    'avatar': str(fake_author.avatar.key) if fake_author.avatar else None,
                },
                'timestamp': datetime.utcnow().isoformat(),
                'edited_timestamp': None,
                'tts': False,
                'pinned': False,
                'mention_everyone': False,
                'attachments': [],
                'embeds': [],
                'mentions': [],
                'mention_roles': [],
                'mention_channels': [],
                'type': 0,
            }
            message = discord.Message(state=self.bot._connection, channel=channel, data=message_data)
            
            # Выполняем команду
            await self.bot.process_commands(message)
            logging.info(f"[WebCommands] Выполнено: {content}")
            
            # Уведомление об успехе
            embed = discord.Embed(
                title="✅ Команда выполнена",
                description=f"```{command_text}```",
                color=discord.Color.green()
            )
            embed.add_field(name="Исполнитель", value=f"Web: {executor}", inline=True)
            embed.timestamp = datetime.utcnow()
            await channel.send(embed=embed, delete_after=10)
            
        except Exception as e:
            logging.error(f"[WebCommands] Ошибка: {e}")
            import traceback
            traceback.print_exc()
            try:
                ch = self.bot.get_channel(int(channel_id))
                if ch:
                    await ch.send(embed=discord.Embed(
                        title="❌ Ошибка",
                        description=f"```{command_text}```\n\n{str(e)[:200]}",
                        color=discord.Color.red()
                    ), delete_after=15)
            except:
                pass
    
    async def _execute_webmod(self, guild, channel, command_text, executor, executor_id):
        """Кик/бан по списку ID из админки.

        Формат: webmod <kick|ban> <id,id,id> | <причина>
        """
        parts = command_text.strip().split(None, 2)
        if len(parts) < 3:
            await channel.send(embed=discord.Embed(
                title="❌ Ошибка",
                description="Неверный формат команды webmod",
                color=discord.Color.red()
            ))
            return

        action = parts[1].lower()
        if action not in ('kick', 'ban'):
            await channel.send(embed=discord.Embed(
                title="❌ Ошибка",
                description=f"Неизвестное действие webmod: {action}",
                color=discord.Color.red()
            ))
            return

        rest = parts[2]
        ids_raw, reason = rest.split('|', 1) if '|' in rest else (rest, '')
        reason = reason.strip()
        if not reason:
            await channel.send(embed=discord.Embed(
                title="❌ Ошибка",
                description="Для кика/бана обязательна причина",
                color=discord.Color.red()
            ))
            return
        reason = reason[:512]

        ids = []
        seen = set()
        for token in re.split(r'[\s,;]+', ids_raw.strip()):
            token = token.strip().strip('<@!>')
            if not token.isdigit() or token in seen:
                continue
            seen.add(token)
            ids.append(int(token))

        if not ids:
            await channel.send(embed=discord.Embed(
                title="❌ Ошибка",
                description="Список ID пуст или содержит некорректные значения",
                color=discord.Color.red()
            ))
            return

        # Нельзя кикнуть/забанить владельца, бота или самого себя
        protected = {guild.owner_id, self.bot.user.id}
        if str(executor_id).isdigit():
            protected.add(int(executor_id))

        results = []
        for uid in ids:
            label = f'<@{uid}> (`{uid}`)'
            if uid in protected:
                results.append(f'⏭️ {label} — пропущен (владелец / бот / исполнитель)')
                continue

            member = guild.get_member(uid)
            try:
                if action == 'kick':
                    if not member:
                        try:
                            member = await guild.fetch_member(uid)
                        except discord.NotFound:
                            member = None
                    if not member:
                        results.append(f'⚠️ {label} — не найден на сервере')
                        continue
                    await member.kick(reason=reason)
                    results.append(f'✅ {label} — кикнут')
                else:
                    try:
                        if member:
                            await member.ban(reason=reason, delete_message_seconds=0)
                        else:
                            await guild.ban(discord.Object(id=uid), reason=reason,
                                            delete_message_seconds=0)
                    except TypeError:
                        # discord.py < 2.4: только delete_message_days
                        if member:
                            await member.ban(reason=reason, delete_message_days=0)
                        else:
                            await guild.ban(discord.Object(id=uid), reason=reason,
                                            delete_message_days=0)
                    results.append(f'✅ {label} — забанен')
            except discord.Forbidden:
                results.append(f'❌ {label} — недостаточно прав бота')
            except discord.NotFound:
                results.append(f'⚠️ {label} — не найден на сервере')
            except Exception as e:
                results.append(f'❌ {label} — {str(e)[:100]}')

        title = '✅ Кик из Discord' if action == 'kick' else '✅ Бан в Discord'
        embed = discord.Embed(
            title=title,
            description='\n'.join(results)[:4000] or 'Нет результатов',
            color=discord.Color.green() if action == 'kick' else discord.Color.red()
        )
        embed.add_field(name='Инициатор (сайт)', value=str(executor)[:256], inline=True)
        embed.add_field(name='Причина', value=reason[:1024], inline=False)
        embed.timestamp = datetime.utcnow()
        await channel.send(embed=embed)
        logging.info(f"[WebCommands] webmod {action}: {len(ids)} ID от {executor} / {executor_id}")

    async def _send_bot_message(self, guild, channel, command_text, executor, executor_id):
        """Отправляет сообщение от имени бота в ЛС пользователю.
        Формат: botmsg <@user> сообщение
        """
        try:
            # Парсим аргументы: botmsg <@user> сообщение
            parts = command_text.split(None, 2)  # botmsg, user, message
            if len(parts) < 3:
                embed = discord.Embed(
                    title="❌ Ошибка",
                    description="Использование: `botmsg <@user> сообщение`",
                    color=discord.Color.red()
                )
                await channel.send(embed=embed, delete_after=10)
                return
            
            user_mention = parts[1]
            msg_text = parts[2]
            
            # Извлекаем ID пользователя из упоминания
            user_id = user_mention.strip('<@!>')
            try:
                member = guild.get_member(int(user_id))
                if not member:
                    member = await guild.fetch_member(int(user_id))
            except (ValueError, discord.NotFound):
                embed = discord.Embed(
                    title="❌ Ошибка",
                    description=f"Пользователь {user_mention} не найден на сервере.",
                    color=discord.Color.red()
                )
                await channel.send(embed=embed, delete_after=10)
                return
            
            # Отправляем ЛС
            dm_embed = discord.Embed(
                title="📬 Сообщение от администрации",
                description=msg_text,
                color=discord.Color.blurple()
            )
            dm_embed.set_footer(text=f"Отправлено от имени клана Arasaka Plaza")
            dm_embed.timestamp = datetime.utcnow()
            
            await member.send(embed=dm_embed)
            
            # Подтверждение в канал
            embed = discord.Embed(
                title="✅ Сообщение отправлено",
                description=f"Пользователю {member.mention} отправлено ЛС.",
                color=discord.Color.green()
            )
            embed.add_field(name="Текст", value=msg_text[:200], inline=False)
            embed.add_field(name="Отправитель (Web)", value=executor, inline=True)
            embed.timestamp = datetime.utcnow()
            await channel.send(embed=embed, delete_after=10)
            logging.info(f"[WebCommands] ЛС отправлено {member.id} от {executor}: {msg_text[:50]}")
            
        except discord.Forbidden:
            embed = discord.Embed(
                title="❌ Ошибка",
                description=f"Не удалось отправить ЛС пользователю — он закрыт для сообщений от бота.",
                color=discord.Color.red()
            )
            await channel.send(embed=embed, delete_after=10)
        except Exception as e:
            logging.error(f"[WebCommands] Ошибка botmsg: {e}")
            embed = discord.Embed(
                title="❌ Ошибка",
                description=f"Не удалось отправить сообщение: {str(e)[:200]}",
                color=discord.Color.red()
            )
            await channel.send(embed=embed, delete_after=10)
    
    @check_commands.before_loop
    async def before_check(self):
        await self.bot.wait_until_ready()

async def setup(bot):
    await bot.add_cog(WebCommands(bot))