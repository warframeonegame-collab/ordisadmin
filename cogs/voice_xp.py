import discord
from discord.ext import commands, tasks
from utils.database import Database
import config
import logging

logger = logging.getLogger(__name__)

# Минуты, на которых переключаются голосовые достижения.
VOICE_ACHIEVEMENT_MINUTES = (60, 600, 1500, 3000, 6000)


class VoiceXP(commands.Cog):
    """Система начисления опыта за нахождение в голосовых каналах."""

    def __init__(self, bot):
        self.bot = bot
        self.db = Database()
        self.voice_xp_loop.start()

    def cog_unload(self):
        self.voice_xp_loop.cancel()

    @tasks.loop(seconds=config.VOICE_XP_INTERVAL)
    async def voice_xp_loop(self):
        """Каждые N секунд проверяет всех участников в голосовых каналах и начисляет XP."""
        for guild in self.bot.guilds:
            afk_channel = guild.afk_channel  # Может быть None

            for member in guild.members:
                # Проверяем, что участник в голосовом канале
                if not member.voice or not member.voice.channel:
                    continue

                voice = member.voice

                # Пропускаем, если пользователь в AFK-канале
                if afk_channel and voice.channel.id == afk_channel.id:
                    continue

                # Пропускаем, если пользователь не подключён (например, роутер)
                if not voice.self_stream and not voice.channel:
                    continue

                # Проверяем микрофон: пользователь НЕ должен быть заглушен
                # self_mute = True → пользователь сам себя замутил
                # mute = True → сервер замутил пользователя
                if voice.self_mute or voice.mute:
                    continue

                # Проверяем звук (deaf): пользователь НЕ должен быть глух
                # self_deaf = True → пользователь сам себя заглушил
                # deaf = True → сервер заглушил пользователя
                if voice.self_deaf or voice.deaf:
                    continue

                # Начисляем опыт (единый read-modify-write + голосовые минуты)
                try:
                    level_up, new_level, minutes = self.db.add_voice_xp(
                        member.id, config.XP_PER_VOICE)
                    if level_up:
                        leveling = self.bot.get_cog("LevelingSystem")
                        if leveling:
                            await leveling.maybe_award_level(member.id, new_level)
                        logger.info(f"[VoiceXP] {member} достиг уровня {new_level} "
                                    f"({minutes} мин в голосе)")

                    # На порогах (и при новом уровне) догоняем достижения централизованно.
                    # Остальные пропущенные флаги подхватит ретро-проверка каждые 15 мин.
                    if level_up or minutes in VOICE_ACHIEVEMENT_MINUTES:
                        achievements = self.bot.get_cog("Achievements")
                        if achievements:
                            await achievements.sync_achievements(
                                member.id, member=member, notify=True)
                except Exception as e:
                    logging.error(f"[VoiceXP] Ошибка начисления XP пользователю {member.id}: {e}")

    @voice_xp_loop.before_loop
    async def before_voice_xp(self):
        """Ждём, пока бот полностью не запустится."""
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(VoiceXP(bot))