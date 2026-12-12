"""Download logic for Universal Video Downloader.

Nothing here imports Qt, so the functions run from the GUI worker thread and
from headless tests alike.
"""
from __future__ import annotations

import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

ProgressCallback = Callable[[float, str], None]  # overall percent 0..100, details text
StatusCallback = Callable[[str], None]

_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class CancelledDownload(Exception):
    """Raised from progress hooks and loops when the user presses Cancel."""


@dataclass
class DownloadReport:
    title: str
    folder: Path
    playlist: bool = False
    total: int = 1
    saved: int = 0
    errors: list[str] = field(default_factory=list)


# --- URL helpers -----------------------------------------------------------

def _parse(value: str):
    try:
        return urlparse(value.strip())
    except ValueError:
        return None


def is_web_url(value: str) -> bool:
    parsed = _parse(value)
    return bool(parsed and parsed.scheme in {"http", "https"} and parsed.hostname)


def is_youtube_url(value: str) -> bool:
    """True for regular, shortened, Shorts, Music and mobile YouTube links."""
    parsed = _parse(value)
    if parsed is None or parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def youtube_playlist_id(value: str) -> str | None:
    """Return the `list=` id of a YouTube link, or None when there is none."""
    if not is_youtube_url(value):
        return None
    parsed = urlparse(value.strip())
    return (parse_qs(parsed.query).get("list") or [""])[0] or None


def is_playlist_only_url(value: str) -> bool:
    """True for a YouTube playlist link that names no single video (/playlist?list=...)."""
    if youtube_playlist_id(value) is None:
        return False
    parsed = urlparse(value.strip())
    names_video = (
        "v" in parse_qs(parsed.query)
        or (parsed.hostname or "").lower() == "youtu.be" and parsed.path.strip("/")
        or parsed.path.startswith(("/shorts/", "/live/", "/embed/"))
    )
    return not names_video


# --- Formatting and format selection ---------------------------------------

def human_size(value: float | int | None) -> str:
    if value is None:
        return ""
    size = float(value)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if size < 1024 or unit == "ТБ":
            return f"{size:.1f} {unit}"
        size /= 1024
    return ""


def format_selector(container: str, max_height: int | None,
                    audio_format_id: str | None = None) -> str:
    """Select source streams that can be remuxed without transcoding audio."""
    height = f"[height<={max_height}]" if max_height else ""
    video = f"bv{height}"
    if container in {"mp4", "webm"}:
        video = f"bv[ext={container}]{height}"
    if audio_format_id:
        return f"{video}+{audio_format_id}"
    if container == "mp4":
        return f"{video}+ba[ext=m4a]/b[ext=mp4]{height}"
    if container == "webm":
        return f"{video}+ba[ext=webm]/b[ext=webm]{height}"
    return f"{video}+ba/b{height}"


def audio_tracks(info: dict) -> list[tuple[str, str]]:
    """Return the highest-bitrate source format for each named audio track."""
    if info.get("entries"):
        info = next((entry for entry in info["entries"] if entry), info)
    best: dict[tuple[str, str], dict] = {}
    for item in info.get("formats") or []:
        if item.get("vcodec") != "none" or item.get("acodec") in {None, "none"}:
            continue
        language = str(item.get("language") or "Не указан")
        name = str(item.get("format_note") or item.get("name") or "Основная дорожка")
        key = (language, name)
        score = item.get("abr") or item.get("tbr") or 0
        old_score = best.get(key, {}).get("abr") or best.get(key, {}).get("tbr") or 0
        if key not in best or score > old_score:
            best[key] = item
    result = []
    for (language, name), item in best.items():
        codec = item.get("acodec") or "audio"
        bitrate = item.get("abr") or item.get("tbr")
        details = f"{codec}, {bitrate:.0f} кбит/с" if isinstance(bitrate, (int, float)) else codec
        result.append((f"{language} — {name} ({details})", str(item["format_id"])))
    return sorted(result, key=lambda value: value[0].casefold())


def safe_name(value: str, fallback: str = "Плейлист") -> str:
    name = _UNSAFE_NAME_CHARS.sub("_", value).strip(" .")[:120]
    return name or fallback


# --- yt-dlp plumbing --------------------------------------------------------

def _escape_template(folder: Path) -> str:
    """yt-dlp treats % in output templates as field markers; escape the folder part."""
    return str(folder).replace("%", "%%")


def _ydl_options(outtmpl: str, *, container: str, max_height: int | None,
                 audio_format_id: str | None, http_headers: dict[str, str] | None,
                 hook: Callable[[dict], None], noplaylist: bool) -> dict:
    import imageio_ffmpeg

    return {
        "format": format_selector(container, max_height, audio_format_id),
        "outtmpl": outtmpl,
        "merge_output_format": container,
        "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        "noplaylist": noplaylist,
        "windowsfilenames": sys.platform.startswith("win"),
        "progress_hooks": [hook],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,  # the GUI draws its own progress bar; keep stdout quiet
        "http_headers": dict(http_headers or {}),
    }


def _progress_hook(cancel: threading.Event, on_progress: ProgressCallback,
                   base: float, span: float,
                   on_merge: Callable[[], None] | None = None) -> Callable[[dict], None]:
    """Map one yt-dlp download onto the [base, base + span] slice of the overall bar."""
    def hook(data: dict) -> None:
        if cancel.is_set():
            raise CancelledDownload()
        status = data.get("status")
        if status == "downloading":
            done = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            fraction = min(done / total, 1.0) if total else 0.0
            text = human_size(done)
            if total:
                text += f" / {human_size(total)}"
            if data.get("speed"):
                text += f" · {human_size(data['speed'])}/с"
            if data.get("eta") is not None:
                text += f" · осталось {round(data['eta'])} с"
            on_progress(base + span * fraction, text)
        elif status == "finished" and on_merge is not None:
            on_merge()
    return hook


# --- Public download functions ----------------------------------------------

def list_audio_tracks(url: str) -> list[tuple[str, str]]:
    import yt_dlp

    options = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=False)
    return audio_tracks(info)


def download_video(url: str, folder: Path, *, container: str, max_height: int | None,
                   audio_format_id: str | None, http_headers: dict[str, str] | None,
                   cancel: threading.Event, on_progress: ProgressCallback,
                   on_status: StatusCallback) -> DownloadReport:
    import yt_dlp

    folder = Path(folder)
    hook = _progress_hook(cancel, on_progress, 0.0, 100.0,
                          on_merge=lambda: on_status("Объединение видео и аудио…"))
    options = _ydl_options(
        f"{_escape_template(folder)}/%(title)s [%(id)s].%(ext)s",
        container=container, max_height=max_height, audio_format_id=audio_format_id,
        http_headers=http_headers, hook=hook, noplaylist=True,
    )
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=True)
    return DownloadReport(title=(info or {}).get("title") or "Видео", folder=folder, saved=1)


def _entry_url(entry: dict) -> str | None:
    for key in ("webpage_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    video_id = entry.get("id")
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else None


def download_playlist(url: str, folder: Path, *, container: str, max_height: int | None,
                      cancel: threading.Event, on_progress: ProgressCallback,
                      on_status: StatusCallback) -> DownloadReport:
    """Download every video of a YouTube playlist into <folder>/<playlist title>/.

    Videos are fetched one by one, so Cancel takes effect between videos and a
    failing video is recorded in the report while the rest keep downloading.
    """
    import yt_dlp

    on_status("Получение списка видео плейлиста…")
    listing_options = {"quiet": True, "no_warnings": True, "noprogress": True,
                       "skip_download": True, "extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(listing_options) as downloader:
        info = downloader.extract_info(url, download=False) or {}
    entries = [entry for entry in (info.get("entries") or []) if entry]
    if cancel.is_set():
        raise CancelledDownload()
    if not entries:
        raise RuntimeError("В плейлисте нет доступных видео.")

    target = Path(folder) / safe_name(info.get("title") or "Плейлист")
    target.mkdir(parents=True, exist_ok=True)
    total = len(entries)
    report = DownloadReport(title=target.name, folder=target, playlist=True, total=total, saved=0)

    for number, entry in enumerate(entries, 1):
        if cancel.is_set():
            raise CancelledDownload()
        label = entry.get("title") or entry.get("id") or f"видео {number}"
        on_status(f"Видео {number} из {total}: {label}")
        entry_url = _entry_url(entry)
        if entry_url is None:
            report.errors.append(f"{number}. {label}: нет ссылки на видео")
            continue

        hook = _progress_hook(cancel, on_progress, (number - 1) * 100 / total, 100 / total)
        options = _ydl_options(
            f"{_escape_template(target)}/{number:03d} - %(title)s [%(id)s].%(ext)s",
            container=container, max_height=max_height, audio_format_id=None,
            http_headers=None, hook=hook, noplaylist=True,
        )
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                downloader.extract_info(entry_url, download=True)
            report.saved += 1
            on_progress(number * 100 / total, "")
        except CancelledDownload:
            raise
        except Exception as exc:
            report.errors.append(f"{number}. {label}: {exc}")

    return report
