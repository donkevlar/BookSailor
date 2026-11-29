from dataclasses import dataclass
import os
import sys
import types
import unittest
from unittest.mock import patch

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from download_tracker import (
    DownloadTracker,
    SearchSession,
    SearchSessionStore,
    TrackedDownload,
    format_bytes,
    format_duration,
    format_speed,
    format_status_label,
    render_progress_bar,
)


@dataclass
class FakeSnapshot:
    id: int
    hash_string: str = "abc123"
    name: str = "Book Title"
    status: str = "downloading"
    progress: float = 0.0
    total_size: int = 1000
    left_until_done: int = 1000
    rate_download: int = 0
    eta_seconds: int | None = None
    peers_connected: int = 0
    peers_sending: int = 0
    error: int = 0
    error_string: str = ""

    @property
    def is_complete(self) -> bool:
        return self.status.lower() in {"seeding", "seed pending"} or (
            self.progress >= 100.0 and self.total_size > 0 and self.left_until_done == 0
        )

    @property
    def has_error(self) -> bool:
        return bool(self.error) or bool(self.error_string.strip())


class TestFormattingHelpers(unittest.TestCase):
    def test_render_progress_bar(self):
        self.assertEqual(render_progress_bar(0, width=10), "`[░░░░░░░░░░]` **0.0%**")
        self.assertEqual(render_progress_bar(50, width=10), "`[█████░░░░░]` **50.0%**")
        self.assertEqual(render_progress_bar(100, width=10), "`[██████████]` **100.0%**")
        self.assertEqual(render_progress_bar(125, width=10), "`[██████████]` **100.0%**")

    def test_format_bytes_and_speed(self):
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(1024), "1.00 KB")
        self.assertEqual(format_bytes(1024 * 1024 * 2), "2.00 MB")
        self.assertEqual(format_speed(2048), "2.00 KB/s")

    def test_format_duration(self):
        self.assertEqual(format_duration(None), "Calculating...")
        self.assertEqual(format_duration(-5), "Calculating...")
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_duration(3720), "1h 2m")

    def test_format_status_label(self):
        self.assertEqual(format_status_label("downloading"), "Downloading")
        self.assertEqual(format_status_label("seeding"), "Completed (Seeding)")
        self.assertEqual(format_status_label("download pending"), "Queued for Download")


class TestDownloadTracker(unittest.TestCase):
    def _make_download(self, torrent_id: int = 1, title: str = "Dune", now: float = 1000.0):
        return TrackedDownload(
            torrent_id=torrent_id,
            torrent_hash=f"hash-{torrent_id}",
            title=title,
            requester_id=42,
            requester_name="Alice",
            started_at=now,
            last_progress_at=now,
        )

    def test_progress_and_completion_lifecycle(self):
        tracker = DownloadTracker(stalled_threshold_seconds=600, progress_step_percent=1.0)
        dl = self._make_download(torrent_id=7, title="Project Hail Mary", now=1000.0)
        tracker.add(dl)

        # Initial progress update
        events = tracker.evaluate(
            {7: FakeSnapshot(id=7, hash_string="hash-7", progress=12.5, rate_download=50000)},
            now=1030.0,
        )
        self.assertEqual([e.kind for e in events], ["progress"])
        self.assertEqual(events[0].download.title, "Project Hail Mary")

        # Tiny progress change (< 1%) should NOT emit spam
        events = tracker.evaluate(
            {7: FakeSnapshot(id=7, hash_string="hash-7", progress=12.8, rate_download=50000)},
            now=1060.0,
        )
        self.assertEqual(events, [])

        # Larger progress change (>= 1%) emits update
        events = tracker.evaluate(
            {7: FakeSnapshot(id=7, hash_string="hash-7", progress=25.0, rate_download=50000)},
            now=1090.0,
        )
        self.assertEqual([e.kind for e in events], ["progress"])

        # Completion emits completed and untracks the download
        events = tracker.evaluate(
            {
                7: FakeSnapshot(
                    id=7,
                    hash_string="hash-7",
                    status="seeding",
                    progress=100.0,
                    left_until_done=0,
                )
            },
            now=1200.0,
        )
        self.assertEqual([e.kind for e in events], ["completed"])
        self.assertEqual(events[0].download.title, "Project Hail Mary")
        self.assertFalse(tracker.has_active())

    def test_stalled_alert_and_recovery(self):
        tracker = DownloadTracker(stalled_threshold_seconds=300)
        dl = self._make_download(torrent_id=2, now=1000.0)
        tracker.add(dl)

        # Initial 0% snapshot
        events = tracker.evaluate({2: FakeSnapshot(id=2, hash_string="hash-2", progress=0.0)}, now=1030.0)
        self.assertEqual([e.kind for e in events], ["progress"])

        # After 300s with no progress -> stalled alert once
        events = tracker.evaluate({2: FakeSnapshot(id=2, hash_string="hash-2", progress=0.0)}, now=1305.0)
        self.assertEqual([e.kind for e in events], ["stalled"])

        # Still stalled -> no duplicate alert
        events = tracker.evaluate({2: FakeSnapshot(id=2, hash_string="hash-2", progress=0.0)}, now=1400.0)
        self.assertEqual(events, [])

        # Recovers with progress
        events = tracker.evaluate(
            {2: FakeSnapshot(id=2, hash_string="hash-2", progress=5.0, rate_download=10000)},
            now=1430.0,
        )
        self.assertEqual([e.kind for e in events], ["progress"])
        self.assertFalse(dl.stalled_notified)

    def test_error_alert_deduplication(self):
        tracker = DownloadTracker()
        dl = self._make_download(torrent_id=3, now=1000.0)
        tracker.add(dl)

        snap_err = FakeSnapshot(id=3, hash_string="hash-3", error=3, error_string="No space left on device")
        events = tracker.evaluate({3: snap_err}, now=1030.0)
        self.assertEqual([e.kind for e in events], ["error"])
        self.assertIn("No space left", events[0].detail)

        # Same error does not re-alert
        events = tracker.evaluate({3: snap_err}, now=1060.0)
        self.assertEqual(events, [])

    def test_removed_requires_consecutive_missing_checks(self):
        tracker = DownloadTracker(missing_checks_before_removed=2)
        dl = self._make_download(torrent_id=9, now=1000.0)
        tracker.add(dl)

        self.assertEqual(tracker.evaluate({}, now=1030.0), [])
        self.assertTrue(tracker.has_active())

        events = tracker.evaluate({}, now=1060.0)
        self.assertEqual([e.kind for e in events], ["removed"])
        self.assertFalse(tracker.has_active())

    def test_multiple_torrents_only_notifies_the_finished_one(self):
        tracker = DownloadTracker()
        tracker.add(self._make_download(torrent_id=1, title="Book One", now=1000.0))
        tracker.add(self._make_download(torrent_id=2, title="Book Two", now=1000.0))

        events = tracker.evaluate(
            {
                1: FakeSnapshot(id=1, hash_string="hash-1", status="downloading", progress=40.0, rate_download=1000),
                2: FakeSnapshot(id=2, hash_string="hash-2", status="seeding", progress=100.0, left_until_done=0),
                99: FakeSnapshot(id=99, hash_string="old", status="seeding", progress=100.0, left_until_done=0),
            },
            now=1030.0,
        )
        completed = [e for e in events if e.kind == "completed"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0].download.title, "Book Two")
        self.assertEqual([d.torrent_id for d in tracker.active_downloads()], [1])


class TestSearchSessionStore(unittest.TestCase):
    def test_concurrent_sessions_and_expiry(self):
        store = SearchSessionStore(ttl_seconds=60)
        store.put(
            100,
            SearchSession(requester_id=1, query="dune", results={"1": {"title": "Dune", "url": "u1"}}, created_at=1000.0),
            now=1000.0,
        )
        store.put(
            200,
            SearchSession(requester_id=2, query="mistborn", results={"1": {"title": "Mistborn", "url": "u2"}}, created_at=1010.0),
            now=1010.0,
        )

        self.assertEqual(store.get(100, now=1020.0).results["1"]["title"], "Dune")
        self.assertEqual(store.get(200, now=1020.0).results["1"]["title"], "Mistborn")

        store.prune(now=1065.0)
        self.assertIsNone(store.get(100, now=1065.0))
        self.assertIsNotNone(store.get(200, now=1065.0))


class TestRPASingleShotDownload(unittest.TestCase):
    def test_fetch_book_download_returns_metadata_and_magnet_in_one_call(self):
        fake_requests = types.ModuleType("requests")
        fake_requests.RequestException = Exception
        with patch.dict(sys.modules, {"requests": fake_requests}):
            import importlib
            import rpa as rpa_mod

            importlib.reload(rpa_mod)
            client = rpa_mod.WebsiteNavigationRPA(base_url="https://audiobookbay.lu")

            script = client._build_script("download", url="https://audiobookbay.lu/abss/test")
            self.assertIn("export default async", script)
            self.assertNotIn("module.exports", script)
            self.assertNotIn("page.$x", script)
            self.assertIn('#magnetIcon[href^="magnet:"]', script)
            self.assertIn("info hash", script)
            self.assertIn("Torrent Free Downloads", script)

            with patch.object(
                client,
                "_execute_browserless",
                return_value={
                    "title": "The Way of Kings",
                    "author": "Brandon Sanderson",
                    "magnet_link": "magnet:?xt=urn:btih:abcdef",
                    "torrent_url": None,
                    "current_url": "https://audiobookbay.lu/abss/test",
                },
            ) as mock_exec:
                details = client.fetch_book_download("https://audiobookbay.lu/abss/test")

            mock_exec.assert_called_once()
            self.assertEqual(details["title"], "The Way of Kings")
            self.assertEqual(details["author"], "Brandon Sanderson")
            self.assertEqual(details["download_target"], "magnet:?xt=urn:btih:abcdef")

    def test_fetch_book_download_falls_back_to_torrent_url(self):
        fake_requests = types.ModuleType("requests")
        fake_requests.RequestException = Exception
        with patch.dict(sys.modules, {"requests": fake_requests}):
            import importlib
            import rpa as rpa_mod

            importlib.reload(rpa_mod)
            client = rpa_mod.WebsiteNavigationRPA(base_url="https://audiobookbay.lu")

            with patch.object(
                client,
                "_execute_browserless",
                return_value={
                    "title": "Mistborn",
                    "author": "Brandon Sanderson",
                    "magnet_link": None,
                    "torrent_url": "/download/mistborn.torrent",
                    "current_url": "https://audiobookbay.lu/abss/mistborn",
                },
            ):
                details = client.fetch_book_download("https://audiobookbay.lu/abss/mistborn")

            self.assertEqual(details["download_target"], "https://audiobookbay.lu/download/mistborn.torrent")
            self.assertEqual(details["torrent_url"], "https://audiobookbay.lu/download/mistborn.torrent")

    def test_search_retries_on_empty_transient_response(self):
        fake_requests = types.ModuleType("requests")
        fake_requests.RequestException = Exception
        with patch.dict(sys.modules, {"requests": fake_requests}):
            import importlib
            import rpa as rpa_mod

            importlib.reload(rpa_mod)
            client = rpa_mod.WebsiteNavigationRPA(base_url="https://audiobookbay.lu")

            script = client._build_script("search", query="  Dune   Messiah  ")
            self.assertIn("URLSearchParams", script)
            self.assertIn("cat: 'undefined,undefined'", script)
            self.assertIn("verifySearchApplied", script)
            self.assertIn("extractSearchResults", script)

            with patch.object(
                client,
                "_execute_browserless",
                side_effect=[
                    {"results": [], "not_found": False, "http_status": 200, "current_url": "https://audiobookbay.lu/?s=Dune+Messiah"},
                    {
                        "results": [{"title": "Dune Messiah", "url": "https://audiobookbay.lu/abss/dune-messiah"}],
                        "not_found": False,
                        "http_status": 200,
                        "current_url": "https://audiobookbay.lu/?s=Dune+Messiah",
                    },
                ],
            ) as mock_exec:
                results = client.get_search_result_titles("  Dune   Messiah  ")

            self.assertEqual(mock_exec.call_count, 2)
            self.assertEqual(results, [("Dune Messiah", "https://audiobookbay.lu/abss/dune-messiah")])

    def test_search_does_not_retry_when_page_indicates_not_found(self):
        fake_requests = types.ModuleType("requests")
        fake_requests.RequestException = Exception
        with patch.dict(sys.modules, {"requests": fake_requests}):
            import importlib
            import rpa as rpa_mod

            importlib.reload(rpa_mod)
            client = rpa_mod.WebsiteNavigationRPA(base_url="https://audiobookbay.lu")

            with patch.object(
                client,
                "_execute_browserless",
                return_value={"results": [], "not_found": True, "http_status": 200, "current_url": "https://audiobookbay.lu/?s=nonexistent"},
            ) as mock_exec:
                results = client.get_search_result_titles("nonexistent")

            mock_exec.assert_called_once()
            self.assertEqual(results, [])


class TestTorrentSnapshotMinimalFields(unittest.TestCase):
    def test_from_torrent_handles_missing_fields_raising_keyerror(self):
        fake_tx_rpc = types.ModuleType("transmission_rpc")
        fake_tx_rpc.Client = object
        fake_tx_rpc.error = types.SimpleNamespace(TransmissionError=Exception)
        fake_dotenv = types.ModuleType("dotenv")
        fake_dotenv.load_dotenv = lambda: None

        class MinimalAddTorrentResult:
            id = 42
            name = "The Perfect Run 3"
            hashString = "36cf95aa742631cb85ce73f252dbc512713e7576"

            @property
            def progress(self):
                raise KeyError("sizeWhenDone")

            @property
            def percent_done(self):
                raise KeyError("percentDone")

            @property
            def status(self):
                raise KeyError("status")

            @property
            def eta(self):
                raise KeyError("eta")

            @property
            def total_size(self):
                raise KeyError("totalSize")

            @property
            def left_until_done(self):
                raise KeyError("leftUntilDone")

            @property
            def rate_download(self):
                raise KeyError("rateDownload")

        with patch.dict(sys.modules, {"transmission_rpc": fake_tx_rpc, "dotenv": fake_dotenv}):
            import importlib
            import transmission as tx_mod

            importlib.reload(tx_mod)
            snap = tx_mod.TorrentSnapshot.from_torrent(MinimalAddTorrentResult())

        self.assertEqual(snap.id, 42)
        self.assertEqual(snap.hash_string, "36cf95aa742631cb85ce73f252dbc512713e7576")
        self.assertEqual(snap.name, "The Perfect Run 3")
        self.assertEqual(snap.progress, 0.0)
        self.assertEqual(snap.status, "download pending")
        self.assertIsNone(snap.eta_seconds)


if __name__ == "__main__":
    unittest.main()
