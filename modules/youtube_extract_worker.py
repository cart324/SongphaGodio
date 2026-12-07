from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import traceback


# Environment variables set by the bot when it spawns this worker.
WORKER_CPUS_ENV = 'SONGPHA_EXTRACTION_CPUS'
WORKER_NICE_ENV = 'SONGPHA_EXTRACTION_NICE'


def _isolate_from_playback() -> None:
    """Keep this worker and its JS runtime children off the playback CPU.

    Applied before importing yt-dlp so the import itself already runs on the
    extraction CPUs. Children (deno) inherit both affinity and niceness.
    """
    cpu_text = os.environ.get(WORKER_CPUS_ENV, '').strip()
    if cpu_text and hasattr(os, 'sched_setaffinity'):
        try:
            os.sched_setaffinity(0, {int(cpu) for cpu in cpu_text.split(',')})
        except (OSError, ValueError) as error:
            print(f'[WARNING] extraction worker affinity failed: {error}', file=sys.stderr)

    nice_text = os.environ.get(WORKER_NICE_ENV, '').strip()
    if nice_text and hasattr(os, 'getpriority') and hasattr(os, 'setpriority'):
        try:
            target = int(nice_text)
            if os.getpriority(os.PRIO_PROCESS, 0) < target:
                os.setpriority(os.PRIO_PROCESS, 0, target)
        except (OSError, ValueError) as error:
            print(f'[WARNING] extraction worker priority failed: {error}', file=sys.stderr)


_isolate_from_playback()

import yt_dlp  # noqa: E402

from modules.stream_diagnostics import ExtractionDiagnosticLogger  # noqa: E402


def _find_js_runtime() -> dict:
    runtime_candidates = (
        ("deno", os.path.expanduser("~/.deno/bin/deno")),
        ("deno", shutil.which("deno")),
        ("node", shutil.which("node")),
        ("node", shutil.which("nodejs")),
        ("bun", shutil.which("bun")),
        ("quickjs", shutil.which("qjs")),
    )

    for runtime, path in runtime_candidates:
        if path and os.path.exists(path):
            return {runtime: {"path": path}}
    return {"deno": {}}


BASE_YDL_OPTIONS = {
    'format': 'bestaudio/best',
    'quiet': True,
    'listformats': False,
    'postprocessor_args': [],
    'js_runtimes': _find_js_runtime(),
    'socket_timeout': 15,
}

# Full path: yt-dlp's default clients. Some of them need the player JS challenge
# solved by a JS runtime (deno), which costs ~6-7 CPU seconds on a Raspberry Pi 4.
YDL_OPTIONS = {
    **BASE_YDL_OPTIONS,
    'noplaylist': True,
}

# Fast path: the client yt-dlp itself uses when no JS runtime is available.
# Its stream URLs carry no n/signature challenge, so no JS runtime is started.
FAST_CLIENTS = ['visionos']
YDL_FAST_OPTIONS = {
    **YDL_OPTIONS,
    'extractor_args': {'youtube': {'player_client': FAST_CLIENTS}},
}

YDL_PLAYLIST_OPTIONS = {
    **BASE_YDL_OPTIONS,
    'extract_flat': 'in_playlist',
    'ignoreerrors': True,
}


def _audio_bitrate_kbps(info: dict) -> int | None:
    """Average audio bitrate of the selected format in kbps (file size / duration).

    tbr and the file size include video, so they are used only for audio-only formats.
    """
    bitrate = info.get('abr')
    if not bitrate and info.get('vcodec') in (None, 'none'):
        bitrate = info.get('tbr')
        size = info.get('filesize') or info.get('filesize_approx')
        if not bitrate and size and info.get('duration'):
            bitrate = size * 8 / info['duration'] / 1000
    return round(bitrate) if bitrate else None


class _RequestLogger:
    """Stable logger for a reused YoutubeDL that reports to the current request."""

    def __init__(self) -> None:
        self.target: ExtractionDiagnosticLogger | None = None

    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        if self.target is not None:
            self.target.warning(message)

    def error(self, message: str) -> None:
        if self.target is not None:
            self.target.error(message)


class Extractor:
    """Keeps YoutubeDL instances warm: reuse saves init time and HTTPS handshakes."""

    def __init__(self) -> None:
        self._logger = _RequestLogger()
        self._instances: dict[str, yt_dlp.YoutubeDL] = {}

    def _ydl(self, kind: str) -> yt_dlp.YoutubeDL:
        ydl = self._instances.get(kind)
        if ydl is None:
            options = {'fast': YDL_FAST_OPTIONS, 'full': YDL_OPTIONS, 'playlist': YDL_PLAYLIST_OPTIONS}[kind]
            ydl = yt_dlp.YoutubeDL({**options, 'logger': self._logger})
            self._instances[kind] = ydl
        return ydl

    def warm_up(self) -> None:
        self._ydl('fast')

    def _extract(self, kind: str, url: str, diagnostic_logger: ExtractionDiagnosticLogger | None) -> dict:
        self._logger.target = diagnostic_logger
        try:
            return self._ydl(kind).extract_info(url, download=False)
        except yt_dlp.utils.DownloadError:
            raise
        except Exception:
            # Unexpected internal failure: do not reuse a possibly inconsistent instance.
            self._instances.pop(kind, None)
            raise
        finally:
            self._logger.target = None

    def video(self, url: str, fallback_thumbnail: str) -> list:
        extraction_path = 'fast'
        diagnostic_logger = ExtractionDiagnosticLogger()
        try:
            info = self._extract('fast', url, diagnostic_logger)
            if not info.get('url'):
                raise RuntimeError('fast path returned no stream url')
        except Exception as fast_error:
            # Age-restricted, bot-checked or changed clients: use yt-dlp's full client set.
            print(f'[EXTRACT] fast path failed, using full path: {str(fast_error)[:300]}', file=sys.stderr)
            extraction_path = 'full'
            diagnostic_logger = ExtractionDiagnosticLogger()
            info = self._extract('full', url, diagnostic_logger)

        stream_metadata = {
            'availability': info.get('availability'),
            'age_limit': info.get('age_limit'),
            'playable_in_embed': info.get('playable_in_embed'),
            'format_id': info.get('format_id'),
            'protocol': info.get('protocol'),
            'extraction_path': extraction_path,
            'audio_bitrate': _audio_bitrate_kbps(info),
            'extracted_at': time.time(),
            'extraction_warning_codes': diagnostic_logger.codes,
            'extraction_warning_count': diagnostic_logger.warning_count,
            'yt_dlp_version': getattr(getattr(yt_dlp, 'version', None), '__version__', 'unknown'),
            'http_headers': dict(info.get('http_headers') or {}),
        }
        return [
            info.get('title', '제목 없음'),
            info.get('url'),
            info.get('thumbnail', fallback_thumbnail),
            info.get('duration', 0),
            stream_metadata,
        ]

    def playlist(self, playlist_url: str) -> list | bool:
        video_list = []
        playlist_info = self._extract('playlist', playlist_url, None)
        # ignoreerrors makes yt-dlp return None instead of raising, e.g. for the
        # private "Liked videos" (list=LL) playlist that requires a login.
        if not playlist_info:
            return False

        for entry in playlist_info.get('entries') or []:
            if not entry or not entry.get('title'):
                continue

            entry_url = entry.get('webpage_url') or entry.get('original_url') or entry.get('url')
            if entry_url and not re.compile(r'^(http|https)://').match(entry_url):
                entry_id = entry.get('id') or entry_url
                entry_url = f"https://www.youtube.com/watch?v={entry_id}"

            if entry_url:
                video_list.append([entry_url, entry['title']])

        return video_list if video_list else False


def _handle(extractor: Extractor, operation: str, request: dict):
    if operation == 'ping':
        extractor.warm_up()
        return True
    if operation == 'video':
        return extractor.video(request['url'], request['fallback_thumbnail'])
    if operation == 'playlist':
        return extractor.playlist(request['url'])
    raise ValueError(f"Unknown extraction operation: {operation}")


def serve() -> int:
    """Answer one JSON request per stdin line until the bot closes stdin."""
    # Only protocol lines may reach the bot's pipe; route stray prints to stderr.
    protocol = os.fdopen(os.dup(sys.stdout.fileno()), 'w', encoding='utf-8')
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr

    extractor = Extractor()
    for line in sys.stdin:
        if not line.strip():
            continue
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.get('id')
            response = {'id': request_id, 'ok': True, 'result': _handle(extractor, request['op'], request)}
        except Exception:
            response = {'id': request_id, 'ok': False, 'error': traceback.format_exc()}
        protocol.write(json.dumps(response, ensure_ascii=False) + '\n')
        protocol.flush()
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == 'serve':
        return serve()

    # One-shot mode (manual testing): python -m modules.youtube_extract_worker video < request.json
    try:
        request = json.load(sys.stdin)
        result = _handle(Extractor(), sys.argv[1], request)
        json.dump({'ok': True, 'result': result}, sys.stdout, ensure_ascii=False)
        return 0
    except Exception:
        json.dump({'ok': False, 'error': traceback.format_exc()}, sys.stdout, ensure_ascii=False)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
