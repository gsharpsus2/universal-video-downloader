"""Download logic for Universal Video Downloader.

Nothing here imports Qt, so the same code runs in worker threads and in headless tests.
"""
from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlparse

_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CHANNEL_PATH = re.compile(
    r"^/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)(?:/(videos|shorts|streams))?/?$", re.IGNORECASE
)
_VIDEO_EXT = (".mp4", ".mkv", ".webm")
_PARTIAL_EXT = (".part", ".ytdl", ".temp")
# Audio that YouTube already has, saved as it is (no re-encoding): option -> (file extension, yt-dlp format).
NATIVE_AUDIO = {
    "source-m4a": ("m4a", "bestaudio[ext=m4a]"),
    "source-webm": ("webm", "bestaudio[ext=webm]"),
}
# Audio made from the video by re-encoding (ffmpeg).
RE_ENCODED_AUDIO = ("mp3", "flac")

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
    # None | "mp3" | "flac" (re-encoded) | "source-m4a" | "source-webm" (YouTube's own audio, as is)
    extra_audio: str | None = None
    audio_only: bool = False                # True: save only the audio chosen in extra_audio, no video
    http_headers: dict[str, str] = field(default_factory=dict)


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


class DownloadQueue:
    """Videos waiting to be downloaded, in the order they will start. Thread-safe.

    The window may reorder it while a download runs. The video being downloaded
    is not affected; only the ones still waiting move.
    """

    def __init__(self, entries: Iterable[Entry]) -> None:
        self._lock = threading.Lock()
        self._pending = list(entries)

    def snapshot(self) -> list[Entry]:
        with self._lock:
            return list(self._pending)

    def pop(self) -> Entry | None:
        with self._lock:
            return self._pending.pop(0) if self._pending else None

    def reorder(self, numbers: Sequence[int]) -> None:
        """Start order follows `numbers`. Waiting entries that are not listed keep their order at the end."""
        with self._lock:
            rank = {number: index for index, number in enumerate(numbers)}
            self._pending.sort(key=lambda entry: rank.get(entry.number, len(rank)))


def move_items(order: Sequence[int], picked: set[int], where: str) -> list[int]:
    """Move the picked numbers to the top, one step up, or one step down.

    The picked items keep their order among themselves.
    """
    result = list(order)
    if where == "top":
        return [n for n in result if n in picked] + [n for n in result if n not in picked]
    if where == "up":
        for i in range(1, len(result)):
            if result[i] in picked and result[i - 1] not in picked:
                result[i - 1], result[i] = result[i], result[i - 1]
    elif where == "down":
        for i in range(len(result) - 2, -1, -1):
            if result[i] in picked and result[i + 1] not in picked:
                result[i], result[i + 1] = result[i + 1], result[i]
    else:
        raise ValueError(f"unknown move: {where}")
    return result


def move_to_position(order: Sequence[int], picked: set[int], position: int) -> list[int]:
    """Drop the picked numbers in front of order[position] (or at the end when position == len(order)).

    The picked items keep their order among themselves. Used for drag and drop.
    """
    remaining = [n for n in order if n not in picked]
    before = sum(1 for n in order[:position] if n not in picked)
    moved = [n for n in order if n in picked]
    return remaining[:before] + moved + remaining[before:]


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


def matches_search(title: str, query: str) -> bool:
    """Search in a video title: ignores case and ё/е, and an empty query matches everything."""
    def normal(text: str) -> str:
        return text.casefold().replace("ё", "е")

    needle = normal(query.strip())
    return not needle or needle in normal(title)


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


def _template(folder: Path, number: int | None, suffix: str = "") -> str:
    prefix = f"{number:03d} - " if number is not None else ""
    return f"{_escape_template(folder)}/{prefix}%(title)s [%(id)s]{suffix}.%(ext)s"


def _postprocessor(extra_audio: str) -> dict:
    """The ffmpeg step that cuts MP3 or FLAC out of the downloaded audio."""
    if extra_audio == "mp3":
        # 320 kbps is the top MP3 bitrate; the source is YouTube's audio, so this is a re-encode.
        return {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}
    return {"key": "FFmpegExtractAudio", "preferredcodec": "flac"}


def _audio_options(extra_audio: str | None) -> dict:
    """Also keep the video and write a re-encoded audio file next to it."""
    if extra_audio not in RE_ENCODED_AUDIO:
        return {}
    return {"keepvideo": True, "postprocessors": [_postprocessor(extra_audio)]}


def _ydl_options(outtmpl: str, *, selector: str, progress: Callable[[dict], None],
                 postprocess: Callable[[dict], None], headers: dict[str, str] | None,
                 merge_to: str | None = None, extra: dict | None = None) -> dict:
    import imageio_ffmpeg

    options = {
        "format": selector,
        "outtmpl": outtmpl,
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
    if merge_to:
        options["merge_output_format"] = merge_to
    options.update(extra or {})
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


def _progress_hooks(cancel: threading.Event, emit: Callable[[float, str], None],
                    start: float = 0.0, span: float = 100.0):
    """Turn yt-dlp progress events into one percent per download pass.

    A pass with separate video and audio streams reports two downloads, so the
    percent covers both streams in turn instead of jumping back to zero. The pass
    fills the range start..start+span, so several passes can share one bar.
    """
    finished = {"streams": 0}

    def scaled(percent: float) -> float:
        return start + span * percent / 100

    def progress(data: dict) -> None:
        if cancel.is_set():
            raise CancelledDownload()
        streams = len((data.get("info_dict") or {}).get("requested_formats") or []) or 1
        status = data.get("status")
        if status == "downloading":
            done = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            fraction = min(done / total, 1.0) if total else 0.0
            emit(scaled((finished["streams"] + fraction) / streams * 100), _details(done, total, data))
        elif status == "finished":
            finished["streams"] += 1
            text = "Объединение видео и аудио…" if streams > 1 and finished["streams"] == streams else ""
            emit(scaled(finished["streams"] / streams * 100), text)

    def postprocess(data: dict) -> None:
        if cancel.is_set():
            raise CancelledDownload()
        if data.get("status") == "started":
            name = str(data.get("postprocessor") or "")
            if "Extract" in name:
                text = "Сохранение аудио…"
            elif "Merg" in name:
                text = "Объединение видео и аудио…"
            else:
                text = ""
            emit(scaled(100.0), text)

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


def scan_files(root: Path) -> list[Path]:
    """Every file under the download folder, subfolders included. Read once per download."""
    files: list[Path] = []
    for dirpath, _dirs, names in os.walk(root):
        files.extend(Path(dirpath) / name for name in names)
    return files


def _saved_files(known: Sequence[Path], video_id: str) -> list[Path]:
    """Finished files of one video anywhere in the download folder: `[id].ext`.

    Stream parts, partial files and the native audio copy do not count.
    """
    if not video_id:
        return []
    marker = f"[{video_id}]."
    stream_marker = f"[{video_id}].f"        # separate streams, e.g. `[id].f396.mp4`
    audio_marker = f"[{video_id}].audio"     # audio copies: `.audio.<ext>` and the `.audio-src` temporary
    return [path for path in known
            if marker in path.name and stream_marker not in path.name
            and audio_marker not in path.name and not path.name.endswith(_PARTIAL_EXT)]


def _rename_converted(folder: Path, video_id: str, ext: str) -> None:
    """Give the finished MP3/FLAC its `.audio` name (yt-dlp named it after the `.audio-src` download).

    The download itself is named `.audio-src` so it can never overwrite or delete a saved
    `.audio.<ext>` copy of the same source (YouTube's own M4A or WebM).
    """
    if not video_id or not folder.is_dir():
        return
    for path in folder.iterdir():
        if (path.is_file() and f"[{video_id}].audio-src." in path.name
                and path.suffix.lower() == f".{ext}"):
            path.replace(path.with_name(path.name.replace(".audio-src.", ".audio.")))


def _audio_copy_saved(known: Sequence[Path], video_id: str, ext: str) -> bool:
    """The separate audio file `title [id].audio.<ext>` is somewhere in the download folder (not a partial one)."""
    if not video_id:
        return False
    marker = f"[{video_id}].audio."
    return any(marker in path.name and path.suffix.lower() == f".{ext}"
               and not path.name.endswith(_PARTIAL_EXT)
               for path in known)


# --- Downloading --------------------------------------------------------------

RETRY_DELAYS = (3, 8, 15)   # seconds to wait before the 1st, 2nd and 3rd retry of a pass
_TEMPORARY_ERROR = re.compile(
    r"\b(?:403|429|5\d\d)\b|forbidden|too many requests|timed out|timeout|connection (?:reset|aborted|refused)"
    r"|remote end closed|incompleteread|temporary failure|temporarily|urlopen error|remotedisconnected",
    re.IGNORECASE,
)


def _is_temporary(message: str) -> bool:
    """A server or network hiccup that a new try can get past (not 'unavailable' or 'private')."""
    return bool(_TEMPORARY_ERROR.search(message))


def _emitters(emit: Callable[..., None]):
    """Progress for the window. A retry keeps the last percent instead of jumping back to zero."""
    last = {"percent": 0.0}

    def on_progress(percent: float, text: str) -> None:
        last["percent"] = percent
        emit("downloading", percent, text)

    def on_retry(text: str) -> None:
        emit("downloading", last["percent"], text)

    return on_progress, on_retry


def _run_pass(options: dict, url: str, cancel: threading.Event,
              on_retry: Callable[[str], None]) -> dict:
    """One yt-dlp pass, retried when the server hiccups (403 on a signed link, 429, a dropped connection).

    Every retry asks YouTube again, so the links are fresh, and yt-dlp resumes the partial file.
    """
    import yt_dlp

    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                return downloader.extract_info(url, download=True) or {}
        except CancelledDownload:
            raise
        except Exception as exc:
            if cancel.is_set() or attempt == attempts - 1 or not _is_temporary(str(exc)):
                raise
            on_retry(f"ошибка сервера, повтор {attempt + 2} из {attempts}")
            if cancel.wait(RETRY_DELAYS[attempt]):
                raise CancelledDownload()
    return {}


def _download_audio_only(entry: Entry, *, folder: Path, numbered: bool, opts: DownloadOptions,
                         cancel: threading.Event, emit: Callable[..., None],
                         headers: dict[str, str] | None, known: Sequence[Path]) -> _Outcome:
    """Only the audio of a video, saved as one file: `Title [id].audio.<ext>`."""
    choice = opts.extra_audio
    if choice in NATIVE_AUDIO:
        ext, selector = NATIVE_AUDIO[choice]
        extra: dict = {}
        suffix = ".audio"
    elif choice in RE_ENCODED_AUDIO:
        # No keepvideo: yt-dlp deletes the downloaded source once the MP3 or FLAC is made.
        ext, selector = choice, "bestaudio"
        extra = {"postprocessors": [_postprocessor(choice)]}
        suffix = ".audio-src"  # temporary name, renamed to `.audio` below
    else:
        message = "не выбран формат аудио"
        emit("failed", 0.0, message)
        return _Outcome("failed", error=f"{entry.number}. {entry.title}: {message}")
    if _audio_copy_saved(known, entry.video_id, ext):
        emit("skipped", 100.0, "уже скачано")
        return _Outcome("skipped", title=entry.title)

    on_progress, on_retry = _emitters(emit)
    progress, postprocess = _progress_hooks(cancel, on_progress)
    options = _ydl_options(_template(folder, entry.number if numbered else None, suffix),
                           selector=selector, progress=progress, postprocess=postprocess,
                           headers=headers, extra=extra)
    emit("downloading", 0.0, "")
    try:
        title = _run_pass(options, entry.url, cancel, on_retry).get("title") or entry.title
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
    if choice in RE_ENCODED_AUDIO:
        _rename_converted(folder, entry.video_id, ext)
    emit("done", 100.0)
    return _Outcome("done", title=title)


def _download_one(entry: Entry, *, folder: Path, numbered: bool, opts: DownloadOptions,
                  cancel: threading.Event, on_update: UpdateCallback, known: Sequence[Path],
                  headers: dict[str, str] | None = None,
                  audio_format_id: str | None = None) -> _Outcome:
    def emit(state: str, percent: float = 0.0, text: str = "") -> None:
        on_update(ItemUpdate(entry.number, state, percent, text))

    if cancel.is_set():
        emit("cancelled")
        return _Outcome("cancelled")
    if opts.audio_only:
        return _download_audio_only(entry, folder=folder, numbered=numbered, opts=opts,
                                    cancel=cancel, emit=emit, headers=headers, known=known)

    saved = _saved_files(known, entry.video_id)
    has_video = any(path.suffix.lower() in _VIDEO_EXT for path in saved)
    native = NATIVE_AUDIO.get(opts.extra_audio or "")
    if native:
        native_ext, native_selector = native
        has_audio = _audio_copy_saved(known, entry.video_id, native_ext)
    elif opts.extra_audio:
        has_audio = any(path.suffix.lower() == f".{opts.extra_audio}" for path in saved)
    else:
        has_audio = True
    if has_video and has_audio:
        emit("skipped", 100.0, "уже скачано")
        return _Outcome("skipped", title=entry.title)

    # MP3 and FLAC are cut from the video file, so a missing copy means the video pass runs again.
    need_video = not has_video or (bool(opts.extra_audio) and not native and not has_audio)
    need_native = bool(native) and not has_audio
    video_span = 90.0 if need_native else 100.0   # with a native audio copy, it is the last 10%
    video_saved = False
    stage = "video"
    title = entry.title

    on_progress, on_retry = _emitters(emit)
    emit("downloading", 0.0, "")
    try:
        if need_video:
            progress, postprocess = _progress_hooks(cancel, on_progress, 0.0, video_span)
            options = _ydl_options(
                _template(folder, entry.number if numbered else None),
                selector=format_selector(opts.container, opts.max_height, audio_format_id),
                progress=progress, postprocess=postprocess, headers=headers,
                merge_to=opts.container, extra=_audio_options(opts.extra_audio))
            title = _run_pass(options, entry.url, cancel, on_retry).get("title") or title
            video_saved = True
        if need_native:
            stage = "audio"
            start = video_span if need_video else 0.0
            progress, postprocess = _progress_hooks(cancel, on_progress, start, 100.0 - start)
            options = _ydl_options(
                _template(folder, entry.number if numbered else None, ".audio"),
                selector=native_selector, progress=progress, postprocess=postprocess, headers=headers)
            _run_pass(options, entry.url, cancel, on_retry)
    except CancelledDownload:
        emit("cancelled")
        return _Outcome("cancelled")
    except Exception as exc:
        if cancel.is_set():
            emit("cancelled")
            return _Outcome("cancelled")
        message = str(exc)
        if stage == "audio":
            label = native[0].upper() if native else ""
            message = f"аудио {label}: {message}"
            if video_saved:
                message = f"видео сохранено, {message}"
        emit("failed", 100.0, message)
        return _Outcome("failed", error=f"{entry.number}. {entry.title}: {message}")
    if opts.extra_audio in RE_ENCODED_AUDIO:
        _remove_stream_parts(folder, entry.video_id)
    emit("done", 100.0)
    return _Outcome("done", title=title)


def _run_queue(queue: DownloadQueue, *, folder: Path, numbered: bool, opts: DownloadOptions,
               cancel: threading.Event, on_update: UpdateCallback, known: Sequence[Path],
               headers: dict[str, str] | None = None,
               audio_format_id: str | None = None) -> list[_Outcome]:
    """Download the queue one video after another. The queue may be reordered while this runs.

    One video at a time keeps the number of requests to YouTube low. After Cancel,
    the videos still waiting are reported as cancelled, and nothing else starts.
    """
    outcomes: list[_Outcome] = []
    while (entry := queue.pop()) is not None:
        outcomes.append(_download_one(entry, folder=folder, numbered=numbered, opts=opts,
                                      cancel=cancel, on_update=on_update, known=known,
                                      headers=headers, audio_format_id=audio_format_id))
    return outcomes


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
    outcomes = _run_queue(DownloadQueue([entry]), folder=opts.folder, numbered=False, opts=opts,
                          cancel=cancel, on_update=on_update, known=scan_files(opts.folder),
                          headers=opts.http_headers,
                          audio_format_id=opts.audio_format_id)
    title = outcomes[0].title or url
    return _report(title, opts.folder, False, outcomes)


def download_listing(listing: Listing, queue: DownloadQueue, opts: DownloadOptions,
                     cancel: threading.Event, on_update: UpdateCallback) -> DownloadReport:
    """The videos in the queue, one by one, into a folder named after the list."""
    folder = Path(opts.folder) / safe_name(listing.title)
    chosen = queue.snapshot()
    for entry in chosen:
        on_update(ItemUpdate(entry.number, "queued"))
    if not chosen:
        return _report(listing.title, folder, True, [])
    folder.mkdir(parents=True, exist_ok=True)
    # Videos saved anywhere in the download folder count as done, not only the ones in this list's folder.
    outcomes = _run_queue(queue, folder=folder, numbered=True, opts=opts,
                          cancel=cancel, on_update=on_update, known=scan_files(Path(opts.folder)))
    return _report(listing.title, folder, True, outcomes)


def list_audio_tracks(url: str) -> list[tuple[str, str]]:
    import yt_dlp

    options = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=False)
    return audio_tracks(info)
