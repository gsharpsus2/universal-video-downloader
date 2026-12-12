import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from downloader import (  # noqa: E402
    DownloadOptions, Entry, Listing, audio_tracks, classify, download_listing, download_video,
    format_selector, human_size, is_playlist_only_url, is_web_url, is_youtube_channel,
    is_youtube_url, list_entries, safe_name, youtube_channel_videos_url, youtube_playlist_id,
    youtube_video_id,
)


def fake_yt_dlp(listing_info=None, failing=(), on_download=None, delay=0.0):
    """Stand-in for yt_dlp.YoutubeDL. Records downloads and how many run at once."""
    calls, listed = [], []
    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, url, download=True):
            if not download:
                listed.append(url)
                return listing_info
            with lock:
                calls.append((url, self.options))
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                if on_download:
                    on_download(url)
                time.sleep(delay)
                if url in failing:
                    raise RuntimeError("video unavailable")
                for hook in self.options["progress_hooks"]:
                    hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100, "info_dict": {}})
                    hook({"status": "finished", "info_dict": {}})
                return {"title": f"title of {url}"}
            finally:
                with lock:
                    active["now"] -= 1

    module = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
    ffmpeg = types.SimpleNamespace(get_ffmpeg_exe=lambda: "ffmpeg")
    return {"yt_dlp": module, "imageio_ffmpeg": ffmpeg}, calls, active, listed


def entries(*ids_and_titles):
    return [Entry(number=i, video_id=vid, title=title, url=f"https://www.youtube.com/watch?v={vid}")
            for i, (vid, title) in enumerate(ids_and_titles, 1)]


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

    def test_channel_links(self):
        self.assertTrue(is_youtube_channel("https://www.youtube.com/@YouTube"))
        self.assertTrue(is_youtube_channel("https://www.youtube.com/@YouTube/videos"))
        self.assertTrue(is_youtube_channel("https://www.youtube.com/channel/UC123/"))
        self.assertFalse(is_youtube_channel("https://www.youtube.com/watch?v=a"))
        self.assertEqual(youtube_channel_videos_url("https://www.youtube.com/@YouTube"),
                         "https://www.youtube.com/@YouTube/videos")
        self.assertEqual(youtube_channel_videos_url("https://www.youtube.com/channel/UC123/"),
                         "https://www.youtube.com/channel/UC123/videos")
        self.assertEqual(youtube_channel_videos_url("https://www.youtube.com/@YouTube/shorts"),
                         "https://www.youtube.com/@YouTube/shorts")

    def test_classify(self):
        self.assertEqual(classify("https://www.youtube.com/@YouTube"), "channel")
        self.assertEqual(classify("https://www.youtube.com/playlist?list=PL1"), "playlist")
        self.assertEqual(classify("https://www.youtube.com/watch?v=a&list=PL1"), "video")
        self.assertEqual(classify("https://cdn.example.com/master.m3u8"), "web")

    def test_youtube_video_id(self):
        self.assertEqual(youtube_video_id("https://www.youtube.com/watch?v=abc&list=PL1"), "abc")
        self.assertEqual(youtube_video_id("https://youtu.be/xyz?si=1"), "xyz")
        self.assertEqual(youtube_video_id("https://www.youtube.com/shorts/s1"), "s1")
        self.assertIsNone(youtube_video_id("https://www.youtube.com/playlist?list=PL1"))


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
        self.assertEqual(safe_name(" . "), "Список")


class ListingTests(unittest.TestCase):
    def test_list_entries_keeps_positions_and_skips_unavailable(self):
        info = {"title": "Mix", "entries": [
            {"id": "a", "title": "First", "url": "https://www.youtube.com/watch?v=a"},
            None,
            {"id": "c", "title": "Third"},
        ]}
        modules, _calls, _active, _listed = fake_yt_dlp(info)
        with mock.patch.dict(sys.modules, modules):
            listing = list_entries("https://www.youtube.com/playlist?list=PL1")
        self.assertEqual(listing.kind, "playlist")
        self.assertEqual(listing.title, "Mix")
        self.assertEqual([e.number for e in listing.entries], [1, 3])
        self.assertEqual(listing.entries[1].url, "https://www.youtube.com/watch?v=c")

    def test_channel_lists_its_videos_tab_and_uses_uploader_as_title(self):
        info = {"title": "YouTube - Videos", "uploader": "YouTube",
                "entries": [{"id": "a", "title": "First"}]}
        modules, _calls, _active, listed = fake_yt_dlp(info)
        with mock.patch.dict(sys.modules, modules):
            listing = list_entries("https://www.youtube.com/@YouTube")
        self.assertEqual(listing.kind, "channel")
        self.assertEqual(listing.title, "YouTube")
        self.assertEqual(listed, ["https://www.youtube.com/@YouTube/videos"])

    def test_empty_listing_is_an_error(self):
        modules, _calls, _active, _listed = fake_yt_dlp({"title": "Empty", "entries": []})
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(RuntimeError, "нет доступных видео"):
                list_entries("https://www.youtube.com/playlist?list=PL1")


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        self.cancel = threading.Event()
        self.updates = []

    def tearDown(self):
        self._tmp.cleanup()

    def record(self, update):
        self.updates.append(update)

    def listing(self, *items):
        return Listing(kind="playlist", title="My: List", source_url="x", entries=entries(*items))

    def run_listing(self, modules, listing, selected, **option_overrides):
        options = DownloadOptions(folder=self.folder, **option_overrides)
        with mock.patch.dict(sys.modules, modules):
            return download_listing(listing, set(selected), options, self.cancel, self.record)

    def test_only_chosen_videos_are_downloaded_and_numbered_by_position(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        listing = self.listing(("a", "First"), ("b", "Second"), ("c", "Third"))
        report = self.run_listing(modules, listing, {1, 3})

        self.assertEqual(report.folder, self.folder / "My_ List")
        self.assertEqual([url for url, _ in calls],
                         ["https://www.youtube.com/watch?v=a", "https://www.youtube.com/watch?v=c"])
        self.assertTrue(calls[0][1]["outtmpl"].endswith("001 - %(title)s [%(id)s].%(ext)s"))
        self.assertTrue(calls[1][1]["outtmpl"].endswith("003 - %(title)s [%(id)s].%(ext)s"))
        self.assertTrue(all(options["noplaylist"] for _, options in calls))
        self.assertEqual((report.done, report.total), (2, 2))

    def test_finished_video_is_skipped_and_partial_file_is_resumed(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        folder = self.folder / "My_ List"
        folder.mkdir()
        (folder / "001 - First [a].mp4").write_bytes(b"done")
        (folder / "002 - Second [b].mp4.part").write_bytes(b"half")
        report = self.run_listing(modules, self.listing(("a", "First"), ("b", "Second")), {1, 2})

        self.assertEqual(report.skipped, 1)
        self.assertEqual(report.done, 1)
        self.assertEqual([url for url, _ in calls], ["https://www.youtube.com/watch?v=b"])
        self.assertTrue(calls[0][1]["continuedl"])
        states = {(u.number, u.state) for u in self.updates}
        self.assertIn((1, "skipped"), states)
        self.assertIn((2, "done"), states)

    def test_concurrency_limits_how_many_videos_run_at_once(self):
        items = [(f"v{i}", f"T{i}") for i in range(6)]
        modules, _calls, active, _listed = fake_yt_dlp(delay=0.05)
        self.run_listing(modules, self.listing(*items), range(1, 7), concurrency=3)
        self.assertEqual(active["max"], 3)

        modules, _calls, active, _listed = fake_yt_dlp(delay=0.05)
        self.run_listing(modules, self.listing(*items), range(1, 7), concurrency=1)
        self.assertEqual(active["max"], 1)

    def test_cancel_stops_the_videos_that_have_not_started(self):
        modules, calls, _active, _listed = fake_yt_dlp(
            on_download=lambda url: self.cancel.set() if url.endswith("=a") else None)
        report = self.run_listing(modules, self.listing(("a", "A"), ("b", "B"), ("c", "C")),
                                  {1, 2, 3}, concurrency=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(report.cancelled, 3)
        self.assertEqual(report.done, 0)

    def test_failed_video_is_reported_and_the_rest_continue(self):
        modules, calls, _active, _listed = fake_yt_dlp(failing={"https://www.youtube.com/watch?v=a"})
        report = self.run_listing(modules, self.listing(("a", "First"), ("b", "Second")), {1, 2})
        self.assertEqual(len(calls), 2)
        self.assertEqual(report.done, 1)
        self.assertEqual(len(report.failed), 1)
        self.assertIn("video unavailable", report.failed[0])

    def test_progress_updates_end_with_done_and_stay_within_100(self):
        modules, _calls, _active, _listed = fake_yt_dlp()
        self.run_listing(modules, self.listing(("a", "First")), {1})
        percents = [u.percent for u in self.updates if u.state == "downloading"]
        self.assertTrue(percents)
        self.assertTrue(all(0 <= p <= 100 for p in percents))
        self.assertEqual(self.updates[-1].state, "done")

    def test_mp3_extra_audio_keeps_video_and_extracts_320k_mp3(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        with mock.patch.dict(sys.modules, modules):
            download_video("https://www.youtube.com/watch?v=a",
                           DownloadOptions(folder=self.folder, extra_audio="mp3"),
                           self.cancel, self.record)
        options = calls[0][1]
        self.assertTrue(options["keepvideo"])
        self.assertEqual(options["postprocessors"], [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}])

    def test_leftover_stream_without_merged_file_is_not_treated_as_done(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        folder = self.folder / "My_ List"
        folder.mkdir()
        (folder / "001 - First [a].f396.mp4").write_bytes(b"cancelled before merge")
        self.run_listing(modules, self.listing(("a", "First")), {1})
        self.assertEqual(len(calls), 1)

    def test_stream_parts_are_removed_after_audio_is_saved(self):
        modules, _calls, _active, _listed = fake_yt_dlp()
        folder = self.folder / "My_ List"
        folder.mkdir()
        (folder / "001 - First [a].f396.mp4").write_bytes(b"video stream")
        (folder / "001 - First [a].f140-20.m4a").write_bytes(b"audio stream")
        (folder / "002 - Other [z].mp4").write_bytes(b"unrelated, must stay")
        self.run_listing(modules, self.listing(("a", "First")), {1}, extra_audio="mp3")
        names = sorted(p.name for p in folder.iterdir())
        self.assertNotIn("001 - First [a].f396.mp4", names)
        self.assertNotIn("001 - First [a].f140-20.m4a", names)
        self.assertIn("002 - Other [z].mp4", names)

    def test_flac_extra_audio_is_lossless(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        with mock.patch.dict(sys.modules, modules):
            download_video("https://www.youtube.com/watch?v=a",
                           DownloadOptions(folder=self.folder, extra_audio="flac"),
                           self.cancel, self.record)
        self.assertEqual(calls[0][1]["postprocessors"],
                         [{"key": "FFmpegExtractAudio", "preferredcodec": "flac"}])

    def test_single_video_passes_headers_and_skips_playlist(self):
        modules, calls, _active, _listed = fake_yt_dlp()
        with mock.patch.dict(sys.modules, modules):
            report = download_video(
                "https://cdn.example.com/master.m3u8",
                DownloadOptions(folder=self.folder, container="mp4",
                                http_headers={"Referer": "https://example.com/"}),
                self.cancel, self.record)
        self.assertEqual(report.done, 1)
        options = calls[0][1]
        self.assertTrue(options["noplaylist"])
        self.assertEqual(options["http_headers"], {"Referer": "https://example.com/"})
        self.assertEqual(options["format"], "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]")

    def test_percent_sign_in_folder_is_escaped_for_yt_dlp(self):
        self.folder = self.folder / "100% done"
        modules, calls, _active, _listed = fake_yt_dlp()
        self.run_listing(modules, self.listing(("a", "First")), {1})
        self.assertIn("100%% done", calls[0][1]["outtmpl"])


if __name__ == "__main__":
    unittest.main()
