import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from downloader import (  # noqa: E402
    CancelledDownload, audio_tracks, download_playlist, download_video, format_selector,
    human_size, is_playlist_only_url, is_web_url, is_youtube_url, safe_name, youtube_playlist_id,
)


def fake_yt_dlp(playlist_info, failing_urls=(), on_download=None):
    """Stand-in for yt_dlp.YoutubeDL that records every single-video download."""
    calls = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, url, download=True):
            if not download:
                return playlist_info
            calls.append((url, self.options))
            if on_download:
                on_download(url)
            if url in failing_urls:
                raise RuntimeError("video unavailable")
            for hook in self.options["progress_hooks"]:
                hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
                hook({"status": "finished"})
            return {"title": f"title of {url}"}

    module = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
    ffmpeg = types.SimpleNamespace(get_ffmpeg_exe=lambda: "ffmpeg")
    return {"yt_dlp": module, "imageio_ffmpeg": ffmpeg}, calls


PLAYLIST = {
    "title": "My: List",
    "entries": [
        {"id": "a", "title": "First", "url": "https://www.youtube.com/watch?v=a"},
        {"id": "b", "title": "Second"},
    ],
}


class UrlTests(unittest.TestCase):
    def test_accepts_web_and_stream_urls(self):
        self.assertTrue(is_web_url("https://example.com/watch/123"))
        self.assertTrue(is_web_url("https://cdn.example.com/master.m3u8"))
        self.assertTrue(is_web_url("http://localhost/video.mp4"))

    def test_rejects_non_web_inputs(self):
        self.assertFalse(is_web_url("file:///private/video.mp4"))
        self.assertFalse(is_web_url("javascript:alert(1)"))
        self.assertFalse(is_web_url("example.com/video"))

    def test_accepts_common_youtube_links(self):
        self.assertTrue(is_youtube_url("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(is_youtube_url("https://youtu.be/abc"))
        self.assertTrue(is_youtube_url("https://music.youtube.com/watch?v=abc"))

    def test_rejects_non_youtube_links(self):
        self.assertFalse(is_youtube_url("https://example.com/video"))
        self.assertFalse(is_youtube_url("youtube.com/watch?v=abc"))
        self.assertFalse(is_youtube_url(""))

    def test_detects_playlist_links(self):
        self.assertEqual(youtube_playlist_id("https://www.youtube.com/playlist?list=PL123"), "PL123")
        self.assertEqual(youtube_playlist_id("https://www.youtube.com/watch?v=a&list=PL123"), "PL123")
        self.assertIsNone(youtube_playlist_id("https://www.youtube.com/watch?v=a"))
        self.assertIsNone(youtube_playlist_id("https://example.com/playlist?list=PL123"))

    def test_playlist_only_means_no_single_video_in_link(self):
        self.assertTrue(is_playlist_only_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertFalse(is_playlist_only_url("https://www.youtube.com/watch?v=a&list=PL123"))
        self.assertFalse(is_playlist_only_url("https://youtu.be/abc?list=PL123"))
        self.assertFalse(is_playlist_only_url("https://www.youtube.com/watch?v=a"))


class FormatTests(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(human_size(0), "0.0 Б")
        self.assertEqual(human_size(1024), "1.0 КБ")
        self.assertEqual(human_size(1024 * 1024), "1.0 МБ")

    def test_format_selector_preserves_source_audio(self):
        self.assertEqual(
            format_selector("mp4", 1080),
            "bv[ext=mp4][height<=1080]+ba[ext=m4a]/b[ext=mp4][height<=1080]",
        )
        self.assertEqual(format_selector("mkv", None), "bv+ba/b")
        self.assertEqual(format_selector("mkv", 720, "audio-ru"), "bv[height<=720]+audio-ru")
        self.assertNotIn("recode", format_selector("webm", 720))

    def test_audio_tracks_keeps_best_variant_of_each_voice(self):
        info = {"formats": [
            {"format_id": "ru-low", "vcodec": "none", "acodec": "aac", "language": "ru", "format_note": "Dub", "abr": 64},
            {"format_id": "ru-high", "vcodec": "none", "acodec": "aac", "language": "ru", "format_note": "Dub", "abr": 128},
            {"format_id": "en", "vcodec": "none", "acodec": "opus", "language": "en", "format_note": "Original", "abr": 96},
            {"format_id": "video", "vcodec": "h264", "acodec": "none"},
        ]}
        self.assertEqual({item[1] for item in audio_tracks(info)}, {"ru-high", "en"})

    def test_safe_name_removes_characters_windows_forbids(self):
        self.assertEqual(safe_name("Mix: 2/3 "), "Mix_ 2_3")
        self.assertEqual(safe_name(" . "), "Плейлист")


class PlaylistDownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        self.cancel = threading.Event()
        self.progress = []
        self.status = []

    def tearDown(self):
        self._tmp.cleanup()

    def run_playlist(self, modules):
        with mock.patch.dict(sys.modules, modules):
            return download_playlist(
                "https://www.youtube.com/playlist?list=PL123", self.folder,
                container="mkv", max_height=720, cancel=self.cancel,
                on_progress=lambda percent, text: self.progress.append(percent),
                on_status=self.status.append,
            )

    def test_downloads_every_entry_into_named_folder(self):
        modules, calls = fake_yt_dlp(PLAYLIST)
        report = self.run_playlist(modules)

        self.assertEqual(report.folder, self.folder / "My_ List")
        self.assertTrue((self.folder / "My_ List").is_dir())
        self.assertTrue(report.playlist)
        self.assertEqual(report.saved, 2)
        self.assertEqual(report.total, 2)
        self.assertEqual(report.errors, [])
        self.assertEqual([url for url, _ in calls],
                         ["https://www.youtube.com/watch?v=a", "https://www.youtube.com/watch?v=b"])
        self.assertTrue(calls[0][1]["outtmpl"].endswith("001 - %(title)s [%(id)s].%(ext)s"))
        self.assertTrue(calls[1][1]["outtmpl"].endswith("002 - %(title)s [%(id)s].%(ext)s"))
        self.assertTrue(all(options["noplaylist"] for _, options in calls))
        self.assertEqual(calls[0][1]["merge_output_format"], "mkv")
        self.assertIn("Видео 1 из 2: First", self.status)
        self.assertIn("Видео 2 из 2: Second", self.status)
        self.assertEqual(self.progress[-1], 100.0)

    def test_failed_video_is_reported_and_playlist_goes_on(self):
        modules, calls = fake_yt_dlp(PLAYLIST, failing_urls={"https://www.youtube.com/watch?v=a"})
        report = self.run_playlist(modules)

        self.assertEqual(len(calls), 2)
        self.assertEqual(report.saved, 1)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("First", report.errors[0])
        self.assertIn("video unavailable", report.errors[0])

    def test_cancel_stops_before_the_next_video(self):
        modules, calls = fake_yt_dlp(
            PLAYLIST, on_download=lambda url: self.cancel.set() if url.endswith("=a") else None)
        with self.assertRaises(CancelledDownload):
            self.run_playlist(modules)
        self.assertEqual(len(calls), 1)

    def test_empty_playlist_is_an_error(self):
        modules, calls = fake_yt_dlp({"title": "Empty", "entries": []})
        with self.assertRaisesRegex(RuntimeError, "нет доступных видео"):
            self.run_playlist(modules)
        self.assertEqual(calls, [])

    def test_percent_sign_in_folder_is_escaped_for_yt_dlp(self):
        self.folder = self.folder / "100% done"
        modules, calls = fake_yt_dlp(PLAYLIST)
        self.run_playlist(modules)
        self.assertIn("100%% done", calls[0][1]["outtmpl"])


class SingleVideoTests(unittest.TestCase):
    def test_single_video_passes_headers_and_skips_playlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules, calls = fake_yt_dlp({})
            with mock.patch.dict(sys.modules, modules):
                report = download_video(
                    "https://cdn.example.com/master.m3u8", Path(tmp), container="mp4",
                    max_height=None, audio_format_id=None,
                    http_headers={"Referer": "https://example.com/"},
                    cancel=threading.Event(), on_progress=lambda *_: None,
                    on_status=lambda _text: None,
                )
        self.assertEqual(report.saved, 1)
        self.assertFalse(report.playlist)
        options = calls[0][1]
        self.assertTrue(options["noplaylist"])
        self.assertEqual(options["http_headers"], {"Referer": "https://example.com/"})
        self.assertEqual(options["format"], "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]")


if __name__ == "__main__":
    unittest.main()
