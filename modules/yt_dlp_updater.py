"""yt-dlp version checks and upgrades shared by /update_yt_dlp and the hourly auto update."""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass

import requests
from packaging.version import Version

from modules.Song_processer import YOUTUBE_WORKERS

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
# [default] also upgrades yt-dlp-ejs, the JS challenge solver pinned to each yt-dlp release.
PIP_UPGRADE_COMMAND = [sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"]
PIP_TIMEOUT = 300


@dataclass
class UpgradeResult:
    ok: bool
    installed: Version | None
    message: str


def installed_version() -> Version:
    """Query a fresh process: the bot's own yt_dlp import keeps its start-up version."""
    completed = subprocess.run(
        [sys.executable, "-c", "from importlib.metadata import version; print(version('yt-dlp'))"],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return Version(completed.stdout.strip())


def latest_version() -> Version:
    response = requests.get(PYPI_URL, timeout=10)
    response.raise_for_status()
    return Version(response.json()["info"]["version"].strip())


def upgrade(target: Version) -> UpgradeResult:
    """Blocking: run in EXTRACTION_EXECUTOR so pip inherits the extraction CPUs and priority.

    The extraction worker is stopped while pip rewrites yt-dlp; the next request
    starts a worker that imports the new version, so no bot restart is required.
    """
    with YOUTUBE_WORKERS.stopped():
        print(f'[YT-DLP UPDATE] pip_start target={target}')
        process = subprocess.run(PIP_UPGRADE_COMMAND, capture_output=True, text=True, check=False,
                                 timeout=PIP_TIMEOUT)
        print(f'[YT-DLP UPDATE] pip_exit returncode={process.returncode}')
        if process.returncode != 0:
            output = (process.stderr or process.stdout or 'pip 출력 없음')[-1500:]
            return UpgradeResult(False, None, f"pip 실패 (returncode={process.returncode})\n{output}")

        installed = installed_version()
        print(f'[YT-DLP UPDATE] installed={installed} target={target}')
        if installed < target:
            return UpgradeResult(
                False, installed,
                f"pip는 정상 종료됐지만 설치 버전({installed})이 목표 버전({target})보다 낮습니다. "
                "pip 저장소·프록시 설정을 확인해주세요.",
            )
        return UpgradeResult(True, installed, f"yt-dlp {installed} 설치를 확인했습니다.")
