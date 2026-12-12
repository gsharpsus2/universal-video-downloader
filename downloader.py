"""Download logic for Universal Video Downloader.

Nothing here imports Qt, so the same code runs in worker threads and in headless tests.
"""
from __future__ import annotations

import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CHANNEL_PATH = re.compile(
    r"^/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)(?:/(videos|shorts|streams))?/?$", re.IGNORECASE
)
_VIDEO_EXT = (".mp4", ".mkv", ".webm")
_PARTIAL_EXT = (".part", ".ytdl", ".temp")

UpdateCallback = Callable[["ItemUpdate"], None]


class CancelledDownload(Exception):
    """Raised from progress hooks when the user presses Cancel."""


# --- Data --------------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    number: int        # position in the full list, 1-based; stays the same when only some are chosen
    video_id: str
    title: str
    url: str


@dataclass
class Listing:
    kind: str          # "playlist" or "channel"
    title: str
    source_url: str
    entries: list[Entry]


@dataclass
class DownloadOptions:
    folder: Path
    container: str = "mp4"                  # mp4 | mkv | webm
    max_height: int | None = None
    audio_format_id: str | None = None      # alternative dub track, single video only
    extra_audio: str | None = None          # None | "mp3" | "flac": also save the audio next to the video
    http_headers: dict[str, str] = field(default_factory=dict)
    concurrency: int = 1                    # how many videos download at the same time


@dataclass(frozen=True)
class ItemUpdate:
    number: int        # Entry.number (always 1 for a single video)
    state: str         # queued | downloading | done | skipped | failed | cancelled
    percent: float = 0.0
    text: str = ""


@dataclass
class DownloadReport:
    title: str
    folder: Path
    is_list: bool
    total: int
    done: int = 0
    skipped: int = 0
    cancelled: int = 0
    failed: list[str] = field(default_factory=list)


@dataclass
class _Outcome:
    state: str
    title: str = ""
    error: str = ""


# --- URL helpers -------------------------------------------------------------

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


def is_youtube_channel(value: str) -> bool:
    parsed = _parse(value)
    return bool(parsed and is_youtube_url(value) and _CHANNEL_PATH.match(parsed.path))


def youtube_channel_videos_url(value: str) -> str:
    """Channel home or one of its tabs -> the Videos tab (Shorts/Streams if asked for)."""
    match = _CHANNEL_PATH.match(urlparse(value.strip()).path)
    base, tab = match.group(1), (match.group(2) or "videos").lower()
    return f"https://www.youtube.com/{base}/{tab}"


def youtube_video_id(value: str) -> str | None:
    parsed = _parse(value)
    if parsed is None or not is_youtube_url(value):
        return None
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host == "youtu.be" and parts:
        return parts[0]
    if len(parts) > 1 and parts[0] in {"shorts", "live", "embed"}:
        return parts[1]
    return (parse_qs(parsed.query).get("v") or [None])[0]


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
        or ((parsed.hostname or "").lower() == "youtu.be" and parsed.path.strip("/"))
        or parsed.path.startswith(("/shorts/", "/live/", "/embed/"))
    )
    return not names_video


def classify(value: str) -> str:
    """'channel', 'playlist', 'video' (a YouTube video, maybe inside a playlist) or 'web'."""
    if is_youtube_channel(value):
        return "channel"
    if is_playlist_only_url(value):
        return "playlist"
    if is_youtube_url(value):
        return "video"
    return "web"


# --- Formatting and format selection -----------------------------------------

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


def safe_name(value: str, fallback: str = "Список") -> str:
    name = _UNSAFE_NAME_CHARS.sub("_", value).strip(" .")[:120]
    return name or fallback


# --- Listing a playlist or channel -------------------------------------------

def _entry_url(item: dict) -> str | None:
    for key in ("webpage_url", "url"):
        value = item.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    video_id = item.get("id")
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else None


def list_entries(url: str) -> Listing:
    """Fetch the video list of a YouTube playlist or channel without downloading anything."""
    import yt_dlp

    if is_youtube_channel(url):
        kind, source = "channel", youtube_channel_videos_url(url)
    else:
        kind, source = "playlist", url.strip()
    options = {"quiet": True, "no_warnings": True, "noprogress": True,
               "skip_download": True, "extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(source, download=False) or {}

    entries: list[Entry] = []
    for number, item in enumerate(info.get("entries") or [], 1):
        if not item:
            continue
        entry_url = _entry_url(item)
        if entry_url is None:
            continue
        video_id = str(item.get("id") or "")
        title = item.get("title") or video_id or f"Видео {number}"
        entries.append(Entry(number=number, video_id=video_id, title=title, url=entry_url))
    if not entries:
        raise RuntimeError("В этом списке нет доступных видео.")

    if kind == "channel":
        title = info.get("uploader") or info.get("channel") or info.get("title") or "Канал"
    else:
        title = info.get("title") or "Плейлист"
    return Listing(kind=kind, title=title, source_url=source, entries=entries)


# --- yt-dlp plumbing ---------------------------------------------------------

def _escape_template(folder: Path) -> str:
    """yt-dlp treats % in output templates as field markers; escape the folder part."""
    return str(folder).replace("%", "%%")


def _template(folder: Path, number: int | None) -> str:
    prefix = f"{number:03d} - " if number is not None else ""
    return f"{_escape_template(folder)}/{prefix}%(title)s [%(id)s].%(ext)s"


def _audio_options(extra_audio: str | None) -> dict:
    """Also keep the video and write a separate audio file next to it."""
    if extra_audio == "mp3":
        # 320 kbps is the top MP3 bitrate; the source is YouTube's audio, so this is a re-encode.
        post = {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}
    elif extra_audio == "flac":
        post = {"key": "FFmpegExtractAudio", "preferredcodec": "flac"}
    else:
        return {}
    return {"keepvideo": True, "postprocessors": [post]}


def _ydl_options(outtmpl: str, opts: DownloadOptions, progress: Callable[[dict], None],
                 postprocess: Callable[[dict], None], *, audio_format_id: str | None,
                 headers: dict[str, str] | None) -> dict:
    import imageio_ffmpeg

    options = {
        "format": format_selector(opts.container, opts.max_height, audio_format_id),
        "outtmpl": outtmpl,
        "merge_output_format": opts.container,
        "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        "noplaylist": True,
        "windowsfilenames": sys.platform.startswith("win"),
        "progress_hooks": [progress],
        "postprocessor_hooks": [postprocess],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,          # the GUI draws its own progress; keep stdout quiet
        "http_headers": dict(headers or {}),
        "continuedl": True,          # resume .part files from an earlier, cancelled run
        "retries": 10,
        "fragment_retries": 10,
    }
    options.update(_audio_options(opts.extra_audio))
    return options


def _details(done: float, total: float | None, data: dict) -> str:
    text = human_size(done)
    if total:
        text += f" / {human_size(total)}"
    if data.get("speed"):
        text += f" · {human_size(data['speed'])}/с"
    if data.get("eta") is not None:
        text += f" · осталось {round(data['eta'])} с"
    return text


def _progress_hooks(cancel: threading.Event, emit: Callable[[float, str], None]):
    """Turn yt-dlp progress events into one 0..100 percent per video.

    A video with separate video and audio streams reports two downloads, so the
    percent covers both streams in turn instead of jumping back to zero.
    """
    finished = {"streams": 0}

    def progress(data: dict) -> None:
        if cancel.is_set():
            raise CancelledDownload()
        streams = len((data.get("info_dict") or {}).get("requested_formats") or []) or 1
        status = data.get("status")
        if status == "downloading":
            done = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            fraction = min(done / total, 1.0) if total else 0.0
            emit((finished["streams"] + fraction) / streams * 100, _details(done, total, data))
        elif status == "finished":
            finished["streams"] += 1
            text = "Объединение видео и аудио…" if streams > 1 and finished["streams"] == streams else ""
            emit(finished["streams"] / streams * 100, text)

    def postprocess(data: dict) -> None:
        if cancel.is_set():
            raise CancelledDownload()
        if data.get("status") == "started":
            emit(100.0, "Сохранение аудио…")

    return progress, postprocess


def _remove_stream_parts(folder: Path, video_id: str) -> None:
    """Delete the separate video/audio streams yt-dlp keeps when a copy of audio is requested.

    They are named like `title [id].f396.mp4`; the finished `title [id].mp4` does not match.
    """
    if not video_id or not folder.is_dir():
        return
    marker = f"[{video_id}].f"
    for path in folder.iterdir():
        if path.is_file() and marker in path.name:
            path.unlink(missing_ok=True)


def _is_done(folder: Path, video_id: str, extra_audio: str | None) -> bool:
    """A video counts as downloaded when its finished file is in the folder (not a .part)."""
    if not video_id or not folder.is_dir():
        return False
    marker = f"[{video_id}]."
    stream_marker = f"[{video_id}].f"  # separate streams, not the finished file
    names = [path for path in folder.iterdir()
             if path.is_file() and marker in path.name and stream_marker not in path.name
             and not path.name.endswith(_PARTIAL_EXT)]
    if not any(path.suffix.lower() in _VIDEO_EXT for path in names):
        return False
    if extra_audio:
        return any(path.suffix.lower() == f".{extra_audio}" for path in names)
    return True


# --- Downloading --------------------------------------------------------------

def _download_one(entry: Entry, *, folder: Path, numbered: bool, opts: DownloadOptions,
                  cancel: threading.Event, on_update: UpdateCallback,
                  headers: dict[str, str] | None = None,
                  audio_format_id: str | None = None) -> _Outcome:
    def emit(state: str, percent: float = 0.0, text: str = "") -> None:
        on_update(ItemUpdate(entry.number, state, percent, text))

    if cancel.is_set():
        emit("cancelled")
        return _Outcome("cancelled")
    if _is_done(folder, entry.video_id, opts.extra_audio):
        emit("skipped", 100.0, "уже скачано")
        return _Outcome("skipped", title=entry.title)

    import yt_dlp

    progress, postprocess = _progress_hooks(
        cancel, lambda percent, text: emit("downloading", percent, text))
    options = _ydl_options(_template(folder, entry.number if numbered else None), opts,
                           progress, postprocess, audio_format_id=audio_format_id, headers=headers)
    emit("downloading", 0.0, "")
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(entry.url, download=True) or {}
    except CancelledDownload:
        emit("cancelled")
        return _Outcome("cancelled")
    except Exception as exc:
        if cancel.is_set():
            emit("cancelled")
            return _Outcome("cancelled")
        message = str(exc)
        emit("failed", 100.0, message)
        return _Outcome("failed", error=f"{entry.number}. {entry.title}: {message}")
    if opts.extra_audio:
        _remove_stream_parts(folder, entry.video_id)
    emit("done", 100.0)
    return _Outcome("done", title=info.get("title") or entry.title)


def _run_entries(entries: list[Entry], *, folder: Path, numbered: bool, opts: DownloadOptions,
                 cancel: threading.Event, on_update: UpdateCallback,
                 headers: dict[str, str] | None = None,
                 audio_format_id: str | None = None) -> list[_Outcome]:
    workers = max(1, int(opts.concurrency))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_download_one, entry, folder=folder, numbered=numbered, opts=opts,
                               cancel=cancel, on_update=on_update, headers=headers,
                               audio_format_id=audio_format_id)
                   for entry in entries]
        return [future.result() for future in futures]


def _report(title: str, folder: Path, is_list: bool, outcomes: list[_Outcome]) -> DownloadReport:
    return DownloadReport(
        title=title, folder=folder, is_list=is_list, total=len(outcomes),
        done=sum(o.state == "done" for o in outcomes),
        skipped=sum(o.state == "skipped" for o in outcomes),
        cancelled=sum(o.state == "cancelled" for o in outcomes),
        failed=[o.error for o in outcomes if o.state == "failed"],
    )


def download_video(url: str, opts: DownloadOptions, cancel: threading.Event,
                   on_update: UpdateCallback) -> DownloadReport:
    """One video or one stream, saved straight into opts.folder."""
    entry = Entry(number=1, video_id=youtube_video_id(url) or "", title=url, url=url)
    outcomes = _run_entries([entry], folder=opts.folder, numbered=False, opts=opts,
                            cancel=cancel, on_update=on_update, headers=opts.http_headers,
                            audio_format_id=opts.audio_format_id)
    title = outcomes[0].title or url
    return _report(title, opts.folder, False, outcomes)


def download_listing(listing: Listing, selected: set[int] | frozenset[int],
                     opts: DownloadOptions, cancel: threading.Event,
                     on_update: UpdateCallback) -> DownloadReport:
    """Only the chosen videos of a playlist or channel, into a folder named after the list."""
    folder = Path(opts.folder) / safe_name(listing.title)
    chosen = [entry for entry in listing.entries if entry.number in selected]
    for entry in chosen:
        on_update(ItemUpdate(entry.number, "queued"))
    if not chosen:
        return _report(listing.title, folder, True, [])
    folder.mkdir(parents=True, exist_ok=True)
    outcomes = _run_entries(chosen, folder=folder, numbered=True, opts=opts,
                            cancel=cancel, on_update=on_update)
    return _report(listing.title, folder, True, outcomes)


def list_audio_tracks(url: str) -> list[tuple[str, str]]:
    import yt_dlp

    options = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=False)
    return audio_tracks(info)
