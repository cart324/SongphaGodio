import discord
from discord.ext import commands, tasks
import traceback
import subprocess
import requests
import asyncio
from packaging.version import InvalidVersion
from modules.error_notifier import send_error_log
from modules import yt_dlp_updater
from modules.Song_processer import EXTRACTION_EXECUTOR, YOUTUBE_WORKERS

# Audio_player.py 에서 server_info_dict를 가져오기 위함
# 이 import 경로는 프로젝트 구조에 따라 달라질 수 있습니다.
# 만약 main.py와 cogs 폴더가 같은 레벨에 있다면 이 경로는 유효합니다.
from cogs.Audio_player import server_info_dict

# 개발 서버 ID
DEVELOP_SERVER_ID = 1242846739434569738
AUTO_UPDATE_INTERVAL_SECONDS = 3600


class Maintenance(commands.Cog):
    """봇의 유지보수 및 상태 확인을 위한 관리자용 명령어 세트입니다."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Shared by /update_yt_dlp and the hourly auto update so pip never runs twice.
        self._update_lock = asyncio.Lock()
        self._auto_update_failed_target = None
        # Cogs load before asyncio.run() at start-up; a task started then would bind to
        # the wrong event loop. Start now only when reloaded on a running bot.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self._start_auto_update()

    def _start_auto_update(self) -> None:
        if not self.auto_update_yt_dlp.is_running():
            self.auto_update_yt_dlp.start()

    @commands.Cog.listener()
    async def on_ready(self):
        self._start_auto_update()

    def _has_active_player(self) -> bool:
        if any(voice_client.is_connected() for voice_client in self.bot.voice_clients):
            return True
        return any(
            state.voice_client is not None or state.song_cache is not None or state.queue
            for state in server_info_dict.values()
        )

    @tasks.loop(seconds=AUTO_UPDATE_INTERVAL_SECONDS)
    async def auto_update_yt_dlp(self):
        """매 시간 활성 플레이어가 없을 때만 yt-dlp를 확인하고 자동 업데이트합니다."""
        if self._update_lock.locked():
            return
        if self._has_active_player():
            print('[YT-DLP AUTO UPDATE] skipped: active player')
            return

        async with self._update_lock:
            try:
                loop = asyncio.get_running_loop()
                current, latest = await asyncio.gather(
                    loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.installed_version),
                    loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.latest_version),
                )
                if current >= latest:
                    return
                # A player may have started while the versions were fetched.
                if self._has_active_player():
                    print('[YT-DLP AUTO UPDATE] skipped: player became active')
                    return

                print(f'[YT-DLP AUTO UPDATE] updating {current} -> {latest}')
                result = await loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.upgrade, latest)
                if result.ok:
                    print(f'[YT-DLP AUTO UPDATE] done: {result.message}')
                    self._auto_update_failed_target = None
                    # Load the new yt-dlp now instead of on the next /play.
                    EXTRACTION_EXECUTOR.submit(YOUTUBE_WORKERS.prewarm)
                else:
                    print(f'[YT-DLP AUTO UPDATE] failed: {result.message}')
                    # Report once per target version instead of every hour.
                    if self._auto_update_failed_target != latest:
                        self._auto_update_failed_target = latest
                        await send_error_log(f"yt-dlp 자동 업데이트 실패 ({current} -> {latest})\n{result.message}")
            except (requests.RequestException, InvalidVersion, subprocess.SubprocessError) as error:
                print(f'[YT-DLP AUTO UPDATE] check failed: {type(error).__name__}: {error}')
            except Exception:
                await send_error_log(traceback.format_exc())

    @auto_update_yt_dlp.before_loop
    async def before_auto_update_yt_dlp(self):
        await self.bot.wait_until_ready()

    def cog_unload(self):
        self.auto_update_yt_dlp.cancel()

    @commands.slash_command(
        name="update_yt_dlp",
        description="yt-dlp 라이브러리를 최신 버전으로 업데이트합니다. (관리자 전용)",
        guild_ids=[DEVELOP_SERVER_ID],
        default_member_permissions=discord.Permissions(administrator=True)
    )
    async def update_yt_dlp(self, ctx: discord.ApplicationContext):
        """yt-dlp를 최신 버전으로 업데이트하는 관리자 명령어"""
        await ctx.defer()

        if self._update_lock.locked():
            await ctx.followup.send("이미 yt-dlp 업데이트를 확인하거나 진행 중입니다.")
            return

        async with self._update_lock:
            try:
                loop = asyncio.get_running_loop()
                current_version, latest_version = await asyncio.gather(
                    loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.installed_version),
                    loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.latest_version),
                )

                if current_version == latest_version:
                    await ctx.followup.send(f"✅ `yt-dlp`는 이미 최신 버전({latest_version})입니다.")
                    return

                if current_version > latest_version:
                    await ctx.followup.send(
                        f"현재 `yt-dlp`({current_version})는 PyPI 최신 버전({latest_version})보다 높습니다. "
                        "업데이트하거나 다운그레이드하지 않습니다."
                    )
                    return

                await ctx.followup.send(
                    f"현재 `yt-dlp` 버전({current_version}) -> 최신({latest_version})으로 업데이트를 시작합니다...\n"
                    "업데이트 중에는 새 곡 추출이 잠시 대기합니다."
                )
                result = await loop.run_in_executor(EXTRACTION_EXECUTOR, yt_dlp_updater.upgrade, latest_version)
                if result.ok:
                    # The extraction worker restarts with the new yt-dlp; the bot itself needs no restart.
                    await ctx.followup.send(f"✅ {result.message}\n추출 워커를 새 버전으로 교체했습니다. (봇 재시작 불필요)")
                    EXTRACTION_EXECUTOR.submit(YOUTUBE_WORKERS.prewarm)
                else:
                    await ctx.followup.send(f"❌ 업데이트에 실패했습니다.\n```\n{result.message}\n```")

            except InvalidVersion:
                await ctx.followup.send("버전 정보를 해석할 수 없어 업데이트를 중단했습니다.")
            except subprocess.TimeoutExpired:
                print('[YT-DLP UPDATE] subprocess_timeout')
                await ctx.followup.send("업데이트 또는 설치 버전 확인 시간이 초과되었습니다.")
            except requests.RequestException as e:
                await ctx.followup.send(f"PyPI에서 최신 버전 정보를 가져오는 데 실패했습니다: {e}")
            except Exception:
                error_log = traceback.format_exc()
                print(f"yt-dlp update failed: {error_log}")
                await ctx.followup.send("알 수 없는 오류가 발생했습니다. 로그를 확인해주세요.")

    @commands.slash_command(
        name="check_players",
        description="현재 봇이 활성화된 (음성 채널에 있는) 서버 목록을 확인합니다. (관리자 전용)",
        guild_ids=[DEVELOP_SERVER_ID],
        default_member_permissions=discord.Permissions(administrator=True)
    )
    async def check_players(self, ctx: discord.ApplicationContext):
        """현재 활성화된 플레이어(음성 채널)가 있는 서버 목록을 확인합니다."""
        await ctx.defer()

        active_guilds = []
        # bot.voice_clients는 현재 봇이 연결된 모든 음성 클라이언트 목록을 담고 있습니다.
        if not self.bot.voice_clients:
            await ctx.followup.send("현재 활성화된 플레이어가 있는 서버가 없습니다.")
            return

        embed = discord.Embed(
            title="🎧 활성 플레이어 목록",
            description=f"현재 총 {len(self.bot.voice_clients)}개의 서버에서 플레이어가 활성화되어 있습니다.",
            color=discord.Color.blue()
        )

        for vc in self.bot.voice_clients:
            guild = vc.guild
            server_info = server_info_dict.get(guild.id)

            # 상태 정보 생성
            status = "재생 중" if vc.is_playing() else "일시정지" if vc.is_paused() else "대기 중"

            # 현재 곡 정보
            current_song = "없음"
            if server_info and server_info.song_cache:
                current_song = server_info.song_cache.get('title', '정보 없음')

            # 대기열 곡 수
            queue_count = 0
            if server_info:
                queue_count = len(server_info.queue)

            embed.add_field(
                name=f"서버: {guild.name} (ID: {guild.id})",
                value=(
                    f"**채널:** {vc.channel.name}\n"
                    f"**상태:** {status}\n"
                    f"**현재 곡:** {current_song}\n"
                    f"**대기열:** {queue_count}개"
                ),
                inline=False
            )

        await ctx.followup.send(embed=embed)

    @commands.slash_command(
        name="leave_all",
        description="활성화된 모든 플레이어를 종료합니다. (관리자 전용)",
        guild_ids=[DEVELOP_SERVER_ID],
        default_member_permissions=discord.Permissions(administrator=True)
    )
    async def leave_all(self, ctx: discord.ApplicationContext):
        await ctx.defer()
        audio_player = self.bot.get_cog("audio_player")
        if audio_player is None:
            await ctx.followup.send("오디오 플레이어를 찾을 수 없습니다.")
            return

        voice_clients = list(self.bot.voice_clients)
        if not voice_clients:
            await ctx.followup.send("종료할 활성 플레이어가 없습니다.")
            return

        results = await asyncio.gather(
            *(
                audio_player._close_player(voice_client.guild, disconnect=True)
                for voice_client in voice_clients
            ),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            error_log = "\n\n".join(
                "".join(traceback.format_exception(type(error), error, error.__traceback__))
                for error in errors
            )
            await send_error_log(error_log, ctx.author.name)

        await ctx.followup.send(
            f"모든 플레이어 종료 작업이 완료되었습니다.\n"
            f"✅ 종료: {results.count(True)} 서버\n"
            f"⏭️ 이미 종료됨: {results.count(False)} 서버\n"
            f"❌ 실패: {len(errors)} 서버"
        )

    # 모든 Maintenance 명령에 관리자 권한을 요구합니다.
    async def cog_check(self, ctx: discord.ApplicationContext) -> bool:
        return bool(ctx.guild and ctx.author.guild_permissions.administrator)

    async def cog_command_error(self, ctx: discord.ApplicationContext, error: Exception):
        if isinstance(error, commands.CheckFailure):
            await ctx.respond("이 명령어는 봇 소유자만 사용할 수 있습니다.", ephemeral=True)
        else:
            # 다른 종류의 에러가 발생했을 때 콘솔에 로그를 남깁니다.
            error_log = "".join(traceback.format_exception(type(error), error, error.__traceback__))

            await send_error_log(error_log, ctx.author.name)
            if not ctx.interaction.response.is_done():
                await ctx.respond("명령어 처리 중 오류가 발생했습니다.", ephemeral=True)

    @commands.slash_command(
        name="say",
        description="활성화된 모든 플레이어 채널에 관리자 메시지를 전송합니다. (관리자 전용)",
        guild_ids=[DEVELOP_SERVER_ID],
        default_member_permissions=discord.Permissions(administrator=True)
    )
    async def say(self, ctx: discord.ApplicationContext, text: discord.Option(str, "전송할 메시지 내용", required=True)):
        """활성화된 모든 플레이어에게 메시지를 보냅니다."""
        await ctx.defer()

        if not self.bot.voice_clients:
            await ctx.followup.send("메시지를 보낼 활성 플레이어가 없습니다.")
            return

        success_count = 0
        fail_count = 0

        for vc in self.bot.voice_clients:
            try:
                server_info = server_info_dict.get(vc.guild.id)
                if server_info and server_info.embed_channel:
                    await server_info.embed_channel.send(f"📢 **관리자 알림:** {text}")
                    success_count += 1
                else:
                    fail_count += 1
            except Exception as e:
                print(f"Failed to send message to guild {vc.guild.id}: {e}")
                fail_count += 1

        await ctx.followup.send(
            f"메시지 전송이 완료되었습니다.\n"
            f"✅ 성공: {success_count} 서버\n"
            f"❌ 실패: {fail_count} 서버"
        )

    async def cog_check(self, ctx: discord.ApplicationContext) -> bool:
        return bool(ctx.guild and ctx.author.guild_permissions.administrator)

    async def cog_command_error(self, ctx: discord.ApplicationContext, error: Exception):
        if isinstance(error, commands.CheckFailure):
            await ctx.respond("이 명령어는 봇 소유자만 사용할 수 있습니다.", ephemeral=True)
        else:
            error_log = "".join(traceback.format_exception(type(error), error, error.__traceback__))

            await send_error_log(error_log, ctx.author.name)


def setup(bot: commands.Bot):
    """Cog를 봇에 등록합니다."""
    bot.add_cog(Maintenance(bot))
