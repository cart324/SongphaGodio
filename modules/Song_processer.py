import re
import asyncio
import atexit
import queue
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import subprocess
import discord
from discord.ext import commands
import os
import json
import sys
import threading
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.id3 import ID3
from pydub import AudioSegment
from io import BytesIO
import traceback
import urllib.parse
from contextlib import contextmanager


EXTRACTION_MAX_WORKERS = 3
EXTRACTION_NICE = 5
EXTRACTION_CPU_LIMIT = 3


def _compute_cpu_layout() -> tuple[frozenset[int], frozenset[int]] | None:
    """(playback CPUs, all other CPUs). The playback CPU is the lowest available one."""
    if not hasattr(os, "sched_getaffinity"):
        return None
    try:
        available_cpus = sorted(os.sched_getaffinity(0))
    except OSError:
        return None
    if len(available_cpus) < 2:
        return None
    return frozenset(available_cpus[:1]), frozenset(available_cpus[1:])


# Computed once on import (main thread). sched_getaffinity(0) reports the calling
# thread, so recomputing inside an already restricted thread would drop CPUs.
_CPU_LAYOUT = _compute_cpu_layout()


def playback_cpu_layout() -> tuple[frozenset[int], frozenset[int]] | None:
    """Used by cogs/Audio_player.py to reserve the playback CPU for voice playback."""
    return _CPU_LAYOUT


def extraction_cpus() -> frozenset[int] | None:
    """CPUs for extraction work: everything except the playback CPU."""
    if _CPU_LAYOUT is None:
        return None
    return frozenset(sorted(_CPU_LAYOUT[1])[:EXTRACTION_CPU_LIMIT])


def _isolate_current_task(task_id: int) -> None:
    """Move a thread (task_id) or process (0) to the extraction CPUs at lower priority."""
    cpus = extraction_cpus()
    if cpus and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(task_id, cpus)
        except OSError as error:
            print(f"[WARNING] Failed to limit extraction CPU affinity: {error}")

    if hasattr(os, "setpriority") and hasattr(os, "PRIO_PROCESS"):
        try:
            if os.getpriority(os.PRIO_PROCESS, task_id) < EXTRACTION_NICE:
                os.setpriority(os.PRIO_PROCESS, task_id, EXTRACTION_NICE)
        except OSError as error:
            print(f"[WARNING] Failed to lower extraction worker priority: {error}")


def _initialize_extraction_worker() -> None:
    """Keep extraction threads and their child processes away from one playback CPU."""
    _isolate_current_task(threading.get_native_id())


def _initialize_volume_worker() -> None:
    """The volume pool decodes whole files with ffmpeg; keep it off the playback CPU too."""
    _isolate_current_task(0)


EXTRACTION_EXECUTOR = ThreadPoolExecutor(
    max_workers=EXTRACTION_MAX_WORKERS,
    thread_name_prefix="song-extraction",
    initializer=_initialize_extraction_worker,
)
_VOLUME_EXECUTOR = None
YOUTUBE_WORKER_TIMEOUT = 120
# Recycle a worker after this many requests to bound memory growth.
YOUTUBE_WORKER_MAX_REQUESTS = 200
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_volume_executor() -> ProcessPoolExecutor:
    """Return the shared process pool used for ffmpeg/pydub volume analysis."""
    global _VOLUME_EXECUTOR
    if _VOLUME_EXECUTOR is None:
        _VOLUME_EXECUTOR = ProcessPoolExecutor(max_workers=1, initializer=_initialize_volume_worker)
    return _VOLUME_EXECUTOR


# URL 패턴
youtube_pattern = re.compile(r'^(http|https)://((www|m|music)\.)?(youtube\.com|youtu\.be)/')
google_drive_pattern = re.compile(r'^(http|https)://(www\.)?drive\.google\.com/')
online_url_pattern = re.compile(r'^(http|https)://')

# 목표 RMS 값
TARGET_RMS = 2100

neogulman = "https://cdn.discordapp.com/attachments/469870241699069963/1259233014899277955/image.png?ex=6767c2e2&is=67667162&hm=b3d52daea4e3ed108a190d1eb83b094023d8592186d3a18cab66a0fec1cb18da&"

cover_channel = 1337411762252681279


class _YoutubeWorker:
    """One persistent yt-dlp process (modules.youtube_extract_worker serve).

    Keeping it alive skips ~1.2s of Python start-up and yt-dlp import per song on
    the Raspberry Pi, and lets yt-dlp reuse its HTTPS connections.
    """

    def __init__(self) -> None:
        env = dict(os.environ)
        cpus = extraction_cpus()
        if cpus:
            env['SONGPHA_EXTRACTION_CPUS'] = ','.join(str(cpu) for cpu in sorted(cpus))
        env['SONGPHA_EXTRACTION_NICE'] = str(EXTRACTION_NICE)
        env['PYTHONIOENCODING'] = 'utf-8'
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        self.process = subprocess.Popen(
            [sys.executable, '-m', 'modules.youtube_extract_worker', 'serve'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,  # worker warnings go to the bot console
            text=True,
            encoding='utf-8',
            bufsize=1,
            cwd=PROJECT_ROOT,
            env=env,
            creationflags=creationflags,
        )
        self.requests_served = 0
        self._next_id = 0
        self._responses: queue.Queue = queue.Queue()
        threading.Thread(target=self._read_responses, name='yt-worker-reader', daemon=True).start()

    def _read_responses(self) -> None:
        try:
            for line in self.process.stdout:
                self._responses.put(line)
        except (OSError, ValueError):
            pass
        self._responses.put(None)

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def request(self, operation: str, url: str | None, timeout: float) -> dict:
        self._next_id += 1
        request_id = self._next_id
        payload = {'id': request_id, 'op': operation, 'url': url, 'fallback_thumbnail': neogulman}
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + '\n')
        self.process.stdin.flush()

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'yt-dlp worker timed out after {timeout}s')
            try:
                line = self._responses.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError(f'yt-dlp worker exited (returncode={self.process.poll()})')
            try:
                response = json.loads(line)
            except json.JSONDecodeError as error:
                raise RuntimeError('yt-dlp worker returned an invalid response') from error
            if response.get('id') == request_id:
                self.requests_served += 1
                return response

    def close(self, kill: bool = False) -> None:
        if kill and self.is_alive():
            self.process.kill()
        try:
            if self.process.stdin:
                self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


class YoutubeWorkerService:
    """One persistent worker; concurrent requests wait and are served one at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._worker: _YoutubeWorker | None = None

    def _discard_worker(self, kill: bool) -> None:
        """Caller holds self._lock."""
        if self._worker is not None:
            self._worker.close(kill=kill)
            self._worker = None

    def _current_worker(self) -> _YoutubeWorker:
        """Caller holds self._lock."""
        worker = self._worker
        if worker is not None and (not worker.is_alive() or worker.requests_served >= YOUTUBE_WORKER_MAX_REQUESTS):
            self._discard_worker(kill=False)
        if self._worker is None:
            self._worker = _YoutubeWorker()
        return self._worker

    def run(self, operation: str, url: str | None, timeout: float = YOUTUBE_WORKER_TIMEOUT):
        with self._lock:
            worker = self._current_worker()
            try:
                response = worker.request(operation, url, timeout)
            except BaseException:
                # A timed-out or broken worker is killed so its late answer cannot leak.
                self._discard_worker(kill=True)
                raise

        if not response.get('ok'):
            raise RuntimeError((response.get('error') or 'unknown worker error')[-4000:])
        return response.get('result')

    @contextmanager
    def stopped(self):
        """Stop the worker and hold off extraction (e.g. while pip replaces yt-dlp).

        Requests arriving meanwhile wait, then start a worker with the new yt-dlp.
        """
        with self._lock:
            self._discard_worker(kill=False)
            yield

    def prewarm(self) -> None:
        """Start the worker ahead of the first /play so it pays the import cost early."""
        try:
            self.run('ping', None, timeout=60)
        except Exception:
            print(f"[WARNING] yt-dlp worker prewarm failed:\n{traceback.format_exc()}")

    def shutdown(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.close()


YOUTUBE_WORKERS = YoutubeWorkerService()
atexit.register(YOUTUBE_WORKERS.shutdown)


def _run_youtube_worker(operation: str, url: str):
    """Run yt-dlp outside the bot process so extraction cannot block voice packet timing."""
    return YOUTUBE_WORKERS.run(operation, url)


def youtube_download(url: str) -> tuple:
    """유튜브 영상 정보를 별도 프로세스에서 추출합니다."""
    try:
        result = _run_youtube_worker('video', url)
        if not isinstance(result, list) or len(result) != 5:
            raise RuntimeError('yt-dlp worker returned incomplete video information')
        return tuple(result)
    except Exception:
        print(f"[ERROR] youtube_download failed for {url}:\n{traceback.format_exc()}")
        return '제목 없음', None, neogulman, 0, {}


def youtube_playlist_extract(playlist_url: str) -> list or False:
    """유튜브 플레이리스트 목록을 별도 프로세스에서 추출합니다."""
    try:
        result = _run_youtube_worker('playlist', playlist_url)
        if result is False:
            return False
        return [(url, title) for url, title in result]
    except Exception:
        print(f"[ERROR] youtube_playlist_extract failed for {playlist_url}:\n{traceback.format_exc()}")
        return False


async def download_cover(cover_path: str, bot: commands.Bot) -> str:
    try:
        with open("covers/cover_link.json", "r", encoding="utf-8") as json_file:
            data = json.load(json_file)
            cover_massage_id = data.get(cover_path)
            if cover_massage_id is None:
                return None
            channel = await bot.fetch_channel(cover_channel)
            cover_massage = await channel.fetch_message(cover_massage_id)
            cover = cover_massage.attachments[0].url
        return cover
    except Exception:
        print(f"[ERROR] download_cover failed for {cover_path}:\n{traceback.format_exc()}")
        return None


async def upload_cover(cover_path: str, bot: commands.Bot) -> str:
    try:
        channel = await bot.fetch_channel(1337411762252681279)
        massage = await channel.send(file=discord.File(cover_path))
        cover_massage = massage.id
        cover = massage.attachments[0].url

        with open("covers/cover_link.json", "r", encoding="utf-8") as json_file:
            data = json.load(json_file)
        data[f"{cover_path}"] = cover_massage
        with open("covers/cover_link.json", "w", encoding="utf-8") as json_file:
            json.dump(data, json_file, ensure_ascii=False, indent=4)

        return cover
    except Exception:
        print(f"[ERROR] upload_cover failed for {cover_path}:\n{traceback.format_exc()}")
        return None


def _kbps(bits_per_second) -> int | None:
    try:
        value = round(float(bits_per_second) / 1000)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _bitrate_from_ffmpeg_log(log: str) -> int | None:
    """Audio bitrate (kbps) from `ffmpeg -i` output.

    Prefer the audio stream's own bitrate; the overall bitrate also counts video,
    so it is used only when the file has no video stream other than cover art.
    """
    audio = re.search(r"Stream #[^\n]*?: Audio: [^\n]*?(\d+) kb/s", log)
    if audio:
        return int(audio.group(1)) or None
    videos = re.findall(r"Stream #[^\n]*?: Video: [^\n]*", log)
    if any('attached pic' not in line for line in videos):
        return None
    total = re.search(r"Duration: [^\n]*?bitrate: (\d+) kb/s", log)
    return (int(total.group(1)) or None) if total else None


def online_file_download(url: str) -> tuple:
    """Title and duration of a direct online media link (e.g. a Discord attachment).

    Runs ffprobe from an extraction thread, so it inherits the extraction CPUs.
    The title falls back to the file name when the file has no title tag.

    Returns:
        tuple: title, song_url, image, duration, bitrate(kbps 또는 None)
    """
    path = urllib.parse.urlparse(url).path
    title = os.path.splitext(urllib.parse.unquote(os.path.basename(path)))[0] or '제목 없음'
    duration = 0
    bitrate = None
    try:
        completed = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries',
             'format=duration,bit_rate:format_tags=title:stream=codec_type,bit_rate:stream_disposition=attached_pic',
             '-of', 'json', url],
            capture_output=True, text=True, encoding='utf-8', timeout=15,
        )
        probe = json.loads(completed.stdout or '{}')
        file_format = probe.get('format') or {}
        tags = {str(key).lower(): value for key, value in (file_format.get('tags') or {}).items()}
        if tags.get('title'):
            title = tags['title']
        duration = int(float(file_format.get('duration') or 0))

        # The overall bitrate also counts video (e.g. an .mp4 clip): prefer the audio stream's.
        streams = probe.get('streams') or []
        audio_streams = [stream for stream in streams if stream.get('codec_type') == 'audio']
        has_video = any(
            stream.get('codec_type') == 'video' and not (stream.get('disposition') or {}).get('attached_pic')
            for stream in streams
        )
        if audio_streams:
            bitrate = _kbps(audio_streams[0].get('bit_rate'))
        if bitrate is None and not has_video:
            bitrate = _kbps(file_format.get('bit_rate'))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"[WARNING] online_file_download could not probe {url}: {error}")
    return title, url, neogulman, duration, bitrate


def google_drive_download(url: str):
    """
    스트리밍 가능한 Google Drive 링크를 변환하고 ffmpeg로 재생하는 함수.

    Parameters:
        url (str): Google Drive 공유 링크 (e.g., "https://drive.google.com/file/d/FILE_ID/view?usp=sharing")
    """
    try:
        # 1. Google Drive 공유 링크에서 FILE_ID 추출
        file_id_match = re.search(r"/d/([a-zA-Z0-9_-]+)/", url)
        if not file_id_match:
            raise ValueError("유효한 Google Drive 링크가 아닙니다.")

        file_id = file_id_match.group(1)
        download_url = f"https://drive.google.com/uc?export=download&id={file_id}"

        # ffmpeg 명령 실행 (메타데이터 추출)
        try:
            result = subprocess.run(
                ["ffmpeg", "-i", download_url, "-f", "ffmetadata", "-"],
                capture_output=True,
                text=True,
                timeout=10 # Add a timeout for subprocess
            )
            if result.returncode != 0:
                raise RuntimeError(f"ffmpeg 오류: {result.stderr}")

            metadata = result.stderr  # 메타데이터는 stderr에 출력됨
        except FileNotFoundError:
            raise RuntimeError("ffmpeg가 설치되어 있지 않습니다.")
        except subprocess.TimeoutExpired:
            raise RuntimeError("ffmpeg 명령 실행 시간 초과.")
        except subprocess.SubprocessError as e:
            raise RuntimeError(f"ffmpeg 실행 오류: {e}")

        # 제목(title) 추출
        title_match = re.search(r"title\s*:\s*(.+)", metadata, re.IGNORECASE)
        title = title_match.group(1).strip() if title_match else "제목 없음"

        # 음악 길이(duration) 추출
        duration_match = re.search(r"Duration:\s*([0-9:.]+)", metadata)
        if duration_match:
            duration_str = duration_match.group(1)
            h, m, s = map(float, duration_str.split(":"))
            duration = int(h * 3600 + m * 60 + s)  # 초 단위로 변환
        else:
            duration = 0

        # 음원 비트레이트(kbps) 추출
        bitrate = _bitrate_from_ffmpeg_log(metadata)

        cover_path = f"covers/{file_id}.jpg"
        if not os.path.exists(cover_path):
            # 앨범 커버 추출 및 저장
            try:
                subprocess.run(
                    ["ffmpeg", "-i", download_url, "-an", "-vcodec", "copy", cover_path],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10 # Add a timeout for subprocess
                )
            except subprocess.TimeoutExpired:
                print(f"[WARNING] ffmpeg cover extraction timed out for {url}")
                cover_path = None
            except subprocess.SubprocessError:
                print(f"[WARNING] ffmpeg cover extraction failed for {url}")
                cover_path = None

        return title, download_url, cover_path, duration, bitrate
    except Exception:
        print(f"[ERROR] google_drive_download failed for {url}:\n{traceback.format_exc()}")
        return '제목 없음', None, None, 0, None


async def get_audio_metadata(file_path: str, bot: commands.Bot) -> tuple:
    """
    오디오 파일(FALC/MP3)의 제목, 길이, 커버 이미지를 반환합니다.

    Parameters:
        file_path (str): 오디오 파일 경로.
        bot (commands.bot): 봇 객체.

    Returns:
        tuple: title, song_url, image, duration, bitrate(kbps 또는 None)
    """
    try:
        if not os.path.exists(file_path):
            print(f"[ERROR] get_audio_metadata: File not found at {file_path}")
            return "Unknown Title", file_path, neogulman, int(0), None

        file_extension = os.path.splitext(file_path)[-1].lower()

        # 커버 이름 자동 생성
        folder_name = file_path.split("\\")[-2] if len(file_path.split("\\")) > 1 else ""
        file_name = os.path.basename(file_path).split(".")[0]
        cover_path = f"covers/{folder_name}_{file_name}.jpg"

        cover = None
        if os.path.exists(cover_path):
            cover = await download_cover(cover_path, bot)
        
        if cover is None and os.path.exists(cover_path):
            # If download_cover failed or returned None, try to upload it again
            cover = await upload_cover(cover_path, bot)

        title = "Unknown Title"
        duration = 0
        bitrate = None

        if file_extension == ".flac":
            # FLAC 파일 처리
            audio = FLAC(file_path)
            title = audio.get("title", ["Unknown Title"])[0]
            duration = audio.info.length
            bitrate = _kbps(getattr(audio.info, 'bitrate', None))

            if cover is None:
                # FLAC 커버 이미지 추출
                picture = next((p for p in audio.pictures if p.type == 3), None)  # type 3: Cover(front)
                if picture:
                    temp_cover_path = f"covers/temp_{file_name}.jpg"
                    with open(temp_cover_path, "wb") as img_file:
                        img_file.write(picture.data)
                    cover = await upload_cover(temp_cover_path, bot)
                    os.remove(temp_cover_path) # Clean up temp file
                else:
                    cover = neogulman

        elif file_extension == ".mp3":
            # MP3 파일 처리
            audio = MP3(file_path, ID3=ID3)
            title = audio.tags.get("TIT2", "Unknown Title").text[0] if audio.tags and "TIT2" in audio.tags else "Unknown Title"
            duration = audio.info.length
            bitrate = _kbps(getattr(audio.info, 'bitrate', None))

            if cover is None:
                # MP3 커버 이미지 추출
                if audio.tags and "APIC:" in audio.tags:
                    apic = audio.tags["APIC:"]
                    temp_cover_path = f"covers/temp_{file_name}.jpg"
                    with open(temp_cover_path, "wb") as img_file:
                        img_file.write(apic.data)
                    cover = await upload_cover(temp_cover_path, bot)
                    os.remove(temp_cover_path) # Clean up temp file
                else:
                    cover = neogulman

        else:
            print(f"[WARNING] Unsupported file format: {file_extension} for {file_path}")
            return "Unknown Title", file_path, neogulman, int(0), None

        return title, file_path, cover if cover else neogulman, duration, bitrate

    except Exception:
        print(f"[ERROR] get_audio_metadata failed for {file_path}:\n{traceback.format_exc()}")
        return "Unknown Title", file_path, neogulman, int(0), None


def convert_sec_to_hour(sec: int) -> str:
    """초를 입력 받으면 "시:분:초"형식으로 변환해주는 함수"""
    try:
        sec = int(sec)
        if sec == 0:
            return ""
        else:
            second = sec % 60  # 초에서 60으로 나눈 나머지
            minute = (sec // 60) % 60  # 초를 분으로 환산하여 60으로 나눈 나머지
            hour = sec // 60 // 60  # 초를 분으로 환산하고, 그 분을 시간으로 환산한 몫
            if hour == 0:
                return f"{minute}:{second:02d}"
            else:
                return f"{hour}:{minute}:{second:02d}"
    except Exception:
        print(f"[ERROR] convert_sec_to_hour failed for {sec}:\n{traceback.format_exc()}")
        return "0:00"


async def preprocessing_song(url, bot: commands.Bot) -> dict:
    """주어진 url을 유튜브, 구글 드라이브, 로컬 저장소로 구분한 뒤 정보를 추출하여 song_dict를 반환하는 함수"""
    song_dict = {
        'title': '알 수 없는 오류',
        'original_url': url,
        'play_url': None,
        'requester': None,
        'cover': neogulman,
        'duration': "0:00",
        'volume': 0.2,
        'volume_change': 100,
        'stream_metadata': {},
        'bitrate': None,
    }
    try:
        loop = asyncio.get_event_loop()
        stream_metadata = {}

        # 유튜브 링크일 경우
        if youtube_pattern.match(url):
            # yt-dlp는 네트워크/외부 런타임 대기가 대부분이라 프로세스 생성 없이 스레드에서 처리합니다.
            title, song_url, image, duration, stream_metadata = await loop.run_in_executor(
                EXTRACTION_EXECUTOR, youtube_download, url
            )
            bitrate = (stream_metadata or {}).get('audio_bitrate')

            # 고정 볼륨
            volume_adjustment = 0.2

        # 구글 드라이브 링크일 경우
        elif google_drive_pattern.match(url):
            title, song_url, cover_path, duration, bitrate = await loop.run_in_executor(
                EXTRACTION_EXECUTOR, google_drive_download, url
            )
            # 커버 추출 실패 시
            if cover_path is None:
                image = neogulman
            else:
                # 이미지 url 처리
                image = await download_cover(cover_path, bot)
                if image is None:
                    image = await upload_cover(cover_path, bot)

            # 동적 볼륨 계산
            volume_adjustment = await async_normalize_volume(song_url)

        # 그 외 온라인 파일 링크일 경우 (ex: 디스코드 첨부파일)
        elif online_url_pattern.match(url):
            title, song_url, image, duration, bitrate = await loop.run_in_executor(
                EXTRACTION_EXECUTOR, online_file_download, url
            )
            # 고정 볼륨
            volume_adjustment = 0.2

        # 로컬 파일일 경우
        else:
            # 파일 정보 추출
            title, song_url, image, duration, bitrate = await get_audio_metadata(url, bot)
            # 고정 볼륨
            volume_adjustment = 0.2

        song_dict = {
            'title': title if title else '제목 없음',
            'original_url': url,
            'play_url': song_url,
            'requester': None,
            'cover': image if image else neogulman,
            'duration': convert_sec_to_hour(duration),
            'volume': volume_adjustment,
            'volume_change': 100,
            'stream_metadata': stream_metadata,
            # 음원의 측정된 평균 비트레이트(kbps). 모르면 None
            'bitrate': bitrate,
        }
        return song_dict
    except Exception:
        print(f"[ERROR] preprocessing_song failed for {url}:\n{traceback.format_exc()}")
        return song_dict # Return default error dict


def normalize_volume(audio_url: str) -> float:
    """볼륨 정규화를 위한 RMS 분석 및 조정 배율 계산"""
    try:
        # ffmpeg로 오디오 데이터를 추출하여 pydub로 로드
        process = subprocess.Popen(
            ['ffmpeg', '-i', audio_url, '-f', 'mp3', '-ar', '44100', '-ac', '2', '-'], # Add sample rate and channels
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL
        )
        audio_data = BytesIO(process.stdout.read())
        audio = AudioSegment.from_file(audio_data, format="mp3")
        rms = audio.rms
        adjustment_factor = TARGET_RMS / max(rms, 1)
        return min(max(adjustment_factor, 0.01), 1.0)  # 0.01배 ~ 1.0배로 제한
    except Exception:
        print(f"[ERROR] normalize_volume failed for {audio_url}:\n{traceback.format_exc()}")
        return 0.15  # 오류 시 기본 배율


async def async_normalize_volume(audio_url: str) -> float:
    """Run volume analysis in a shared process pool so playback is isolated."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(get_volume_executor(), normalize_volume, audio_url)

# =========================================================
# 새로 추가된 URL 갱신 로직
# =========================================================

def get_refreshed_stream(original_url: str) -> tuple[str | None, dict | None]:
    """단일 곡의 재생 URL과 제한 메타데이터를 다시 추출합니다."""
    if youtube_pattern.match(original_url):
        _, song_url, _, _, stream_metadata = youtube_download(original_url)
        return song_url, stream_metadata
    if google_drive_pattern.match(original_url):
        song_url = google_drive_download(original_url)[1]
        return song_url, {}
    return original_url, None


async def async_get_refreshed_stream(original_url: str, loop, executor):
    """비동기적으로 get_refreshed_stream을 병렬 실행합니다."""
    if re.compile(r'^(http|https)://').match(original_url):
        return await loop.run_in_executor(executor, get_refreshed_stream, original_url)
    return original_url, None


async def refresh_song_urls(song_list: list) -> None:
    """큐에 있는 모든 인터넷 링크 곡의 재생 URL(play_url)을 새로 갱신합니다."""
    if not song_list:
        return

    loop = asyncio.get_event_loop()
    # 재생목록 내의 모든 곡을 병렬로 다시 추출
    tasks = [
        async_get_refreshed_stream(song.get('original_url'), loop, EXTRACTION_EXECUTOR)
        for song in song_list
    ]
    results = await asyncio.gather(*tasks)

    # 추출 결과를 기존 리스트의 딕셔너리에 업데이트
    for song, (new_url, stream_metadata) in zip(song_list, results):
        if new_url:
            song['play_url'] = new_url
            if stream_metadata is not None:
                song['stream_metadata'] = stream_metadata
                # 재추출로 다른 포맷이 선택됐을 수 있으므로 비트레이트도 갱신합니다.
                if stream_metadata.get('audio_bitrate'):
                    song['bitrate'] = stream_metadata['audio_bitrate']
