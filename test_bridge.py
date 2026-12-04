import time
import os, json, tempfile, unittest
from unittest.mock import patch
import bridge

class TestBridgeP0(unittest.TestCase):
    def test_short_ambiguous_titles_no_substring(self):
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1000,
             "files": [{"filename": "Shared\\Downloads\\upload_file_its_whereabouts_2009.mkv", "size": 900*1024*1024}]},
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1000,
             "files": [{"filename": "Movies\\Up (2009)\\Up.2009.1080p.mkv", "size": 1200*1024*1024}]},
        ]
        res = bridge.pick_candidates(peers, 350*1024*1024, ["Up"], year=2009)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["username"], "u2")

    def test_title_cam_does_not_reject_itself(self):
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1000,
             "files": [{"filename": "Movies\\Cam (2018)\\Cam.2018.1080p.WEB.mkv", "size": 1500*1024*1024}]},
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1000,
             "files": [{"filename": "Movies\\movie_sample_x\\Up.2009.1080p.mkv", "size": 900*1024*1024}]},
        ]
        res_cam = bridge.pick_candidates(peers, 350*1024*1024, ["Cam"], year=2018)
        self.assertEqual(len(res_cam), 1)
        res_sample = bridge.pick_candidates(peers, 350*1024*1024, ["Up"], year=2009)
        self.assertEqual(len(res_sample), 0)

    def test_accents_punctuation_year_tolerance(self):
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 500,
             "files": [{"filename": "Movies/Amelie (2002)/Amelie.2002.1080p.mkv", "size": 2000*1024*1024}]},
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 500,
             "files": [{"filename": "Movies/WALL·E/WALL-E.2008.720p.mp4", "size": 1000*1024*1024}]},
        ]
        self.assertEqual(len(bridge.pick_candidates(peers, 350*1024*1024, ["Amélie"], year=2001)), 1)
        self.assertEqual(len(bridge.pick_candidates(peers, 350*1024*1024, ["WALL·E"], year=2008)), 1)

    def test_null_fields_and_queue_limit(self):
        peers = [
            {"username": "u_null", "hasFreeUploadSlot": None, "queueLength": None, "uploadSpeed": None,
             "files": [{"filename": "Movies\\Heat.1995.1080p.mkv", "size": None}]},
            {"username": "u_q", "hasFreeUploadSlot": False, "queueLength": 20, "uploadSpeed": 9999,
             "files": [{"filename": "Movies\\Heat.1995.1080p.mkv", "size": 2000*1024*1024}]},
        ]
        res = bridge.pick_candidates(peers, 350*1024*1024, ["Heat"], year=1995)
        self.assertEqual(len(res), 0)

    def test_episode_regex_no_prefix_collision(self):
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 500,
             "files": [{"filename": "TV/Show/Show.S01E022.1080p.mkv", "size": 500*1024*1024}]},
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 500,
             "files": [{"filename": "TV/Show/Show.1x02.720p.mkv", "size": 500*1024*1024}]},
            {"username": "u3", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 500,
             "files": [{"filename": "TV/Show/Show.S01E01-E02.1080p.mkv", "size": 500*1024*1024}]},
        ]
        res = bridge.pick_candidates(peers, 80*1024*1024, ["Show"], season=1, episode=2)
        self.assertEqual({c["username"] for c in res}, {"u2", "u3"})

    def test_corrupt_state_backs_up_and_aborts(self):
        with tempfile.TemporaryDirectory() as d:
            orig = bridge.STATE_FILE
            bridge.STATE_FILE = os.path.join(d, "state.json")
            with open(bridge.STATE_FILE, "w") as f:
                f.write("{corrupt")
            with self.assertRaises(Exception):
                bridge.load_state()
            self.assertTrue(any(fn.startswith("state.json.corrupt-") for fn in os.listdir(d)))
            bridge.STATE_FILE = orig


import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta

class MockState:
    def __init__(self):
        self.requests = []
        self.radarr_missing = []
        self.sonarr_missing = []
        self.radarr_queue = []
        self.sonarr_queue = []
        self.slskd_search_resp = []
        self.enqueue_mode = "ok"
        self.transfers = []
        self.manualimport_resp = []
        self.cmd_statuses = ["completed"]
        self.cmd_idx = 0
        self.movie_has_file = True
        self.sonarr_episodes = []
        self.sonarr_manualimport_resp = []
        self.force_error = {}
        self.radarr_tags = [{"id": 1, "label": "soulseek"}]
        self.sonarr_tags = [{"id": 1, "label": "soulseek"}]
        self.radarr_diskspace = [{"path": "/data", "freeSpace": 500 * 1024 * 1024 * 1024}]

class MockHandler(BaseHTTPRequestHandler):
    server_version = "MockArr/1.0"
    def log_message(self, fmt, *args):
        pass
    def _send(self, code, obj):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if obj is not None:
            self.wfile.write(obj.encode() if isinstance(obj, str) else json.dumps(obj).encode())
    def _handle(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        st = self.server.mock
        st.requests.append((method, self.path, raw))

        for pref, (code, body) in st.force_error.items():
            if self.path.startswith(pref):
                if code == "timeout":
                    import time as _t; _t.sleep(2)
                    return self._send(200, {})
                return self._send(code, body)

        if self.path.startswith("/slskd/api/v0/server"):
            return self._send(200, {"state": "Connected, LoggedIn"})
        if self.path.startswith("/slskd/api/v0/application"):
            return self._send(200, {"version": "0.26.1"})
        if self.path.startswith("/radarr/api/v3/system/status") or self.path.startswith("/sonarr/api/v3/system/status"):
            return self._send(200, {"version": "5.0"})
        if self.path.startswith("/radarr/api/v3/filesystem") or self.path.startswith("/sonarr/api/v3/filesystem"):
            return self._send(200, {"directories": []})
        if self.path.startswith("/radarr/api/v3/wanted/missing"):
            return self._send(200, {"totalRecords": len(st.radarr_missing), "records": st.radarr_missing})
        if self.path.startswith("/sonarr/api/v3/wanted/missing"):
            return self._send(200, {"totalRecords": len(st.sonarr_missing), "records": st.sonarr_missing})
        if self.path.startswith("/radarr/api/v3/queue"):
            return self._send(200, {"records": st.radarr_queue})
        if self.path.startswith("/sonarr/api/v3/queue"):
            return self._send(200, {"records": st.sonarr_queue})
        if self.path == "/slskd/api/v0/searches" and method == "POST":
            return self._send(200, {"id": "s1"})
        if self.path == "/slskd/api/v0/searches/s1" and method == "GET":
            return self._send(200, {"id": "s1", "state": "Completed, TimedOut"})
        if self.path == "/slskd/api/v0/searches/s1/responses":
            return self._send(200, st.slskd_search_resp)
        if self.path == "/slskd/api/v0/searches/s1" and method == "DELETE":
            return self._send(204, None)
        if self.path.startswith("/slskd/api/v0/transfers/downloads/") and method == "POST":
            if st.enqueue_mode == "ok":
                return self._send(200, {"enqueued": [{"id": "t1"}], "failed": []})
            if st.enqueue_mode == "failed":
                return self._send(200, {"enqueued": [], "failed": [{"filename": "x"}]})
            if st.enqueue_mode == "empty":
                return self._send(200, "")
            if st.enqueue_mode == "500":
                return self._send(500, "boom")
        if self.path == "/slskd/api/v0/transfers/downloads" and method == "GET":
            return self._send(200, st.transfers)
        if self.path.startswith("/slskd/api/v0/transfers/downloads/") and method == "DELETE":
            return self._send(204, None)
        if self.path.startswith("/radarr/api/v3/manualimport"):
            return self._send(200, st.manualimport_resp)
        if self.path == "/radarr/api/v3/command" and method == "POST":
            return self._send(200, {"id": 99})
        if self.path == "/radarr/api/v3/command/99":
            idx = min(st.cmd_idx, len(st.cmd_statuses) - 1)
            st.cmd_idx += 1
            return self._send(200, {"id": 99, "status": st.cmd_statuses[idx]})
        if self.path.startswith("/radarr/api/v3/tag"):
            return self._send(200, st.radarr_tags)
        if self.path.startswith("/sonarr/api/v3/tag"):
            return self._send(200, st.sonarr_tags)
        if self.path.startswith("/radarr/api/v3/diskspace"):
            return self._send(200, st.radarr_diskspace)
        if self.path.startswith("/radarr/api/v3/movie/"):
            return self._send(200, {"id": 1, "hasFile": st.movie_has_file})
        if self.path.startswith("/sonarr/api/v3/manualimport"):
            return self._send(200, st.sonarr_manualimport_resp)
        if self.path == "/sonarr/api/v3/command" and method == "POST":
            for ep in st.sonarr_episodes:
                ep["hasFile"] = True
            return self._send(200, {"id": 100})
        if self.path == "/sonarr/api/v3/command/100":
            idx = min(st.cmd_idx, len(st.cmd_statuses) - 1)
            st.cmd_idx += 1
            return self._send(200, {"id": 100, "status": st.cmd_statuses[idx]})
        if self.path.startswith("/sonarr/api/v3/episode?seriesId="):
            return self._send(200, st.sonarr_episodes)
        if self.path.startswith("/sonarr/api/v3/episode/"):
            eid = int(self.path.split("/")[-1].split("?")[0])
            for ep in st.sonarr_episodes:
                if ep.get("id") == eid:
                    return self._send(200, ep)
            return self._send(200, {"id": eid, "hasFile": st.movie_has_file})
        return self._send(404, {"error": "not found"})
    def do_GET(self): self._handle("GET")
    def do_POST(self): self._handle("POST")
    def do_DELETE(self): self._handle("DELETE")

class TestBridgeContracts(unittest.TestCase):
    def setUp(self):
        self.mock = MockState()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.srv.mock = self.mock
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.port = self.srv.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = (bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE, bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC)
        bridge.RADARR_URL = f"http://127.0.0.1:{self.port}/radarr"
        bridge.SONARR_URL = f"http://127.0.0.1:{self.port}/sonarr"
        bridge.SLSKD_URL  = f"http://127.0.0.1:{self.port}/slskd"
        bridge.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        bridge.HEARTBEAT_FILE = os.path.join(self.tmp.name, "heartbeat")
        bridge.POLL_INTERVAL_SEC = 0.05
        bridge.SEARCH_MIN_INTERVAL_SEC = 0
        bridge._consecutive_empty_searches = 0
        bridge._search_timestamps = []
        bridge.DRY_RUN = False
        bridge.ALLOWLIST_IDS = {"movie:10", "movie:11", "movie:12"}
        bridge.TAG_OPT_IN = ""
        bridge.MIN_FREE_GB = 0
        bridge.SEARCHES_PER_HOUR = 100
        bridge.PAUSE_FILE = os.path.join(self.tmp.name, "PAUSE")
        bridge._search_timestamps = []

    def tearDown(self):
        bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE, bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC = self.orig
        bridge.TAG_OPT_IN = "soulseek"
        bridge.MIN_FREE_GB = 200.0
        bridge.SEARCHES_PER_HOUR = 20
        bridge.PAUSE_FILE = "/data/PAUSE"
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_legacy_state_migration_and_dryrun_isolation(self):
        with open(bridge.STATE_FILE, "w") as f:
            json.dump({"queued": {"u:f": {"type": "movie"}}}, f)
        st = bridge.load_state()
        self.assertEqual(st["items"], {})
        self.assertEqual(st["legacy_queued_count"], 1)

    def test_enqueue_responses_and_no_duplicate_across_two_cycles(self):
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        self.mock.slskd_search_resp = [{"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
                                        "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}]}]
        for mode in ("failed", "empty"):
            bridge.save_state({"items": {}})
            self.mock.enqueue_mode = mode
            bridge.run_cycle()
            st = bridge.load_state()["items"]["movie:10"]
            self.assertEqual(st["status"], "no_match")
            self.assertTrue(st["bad_candidates"])
        bridge.save_state({"items": {}})
        self.mock.enqueue_mode = "500"
        bridge.run_cycle()
        st = bridge.load_state()["items"]["movie:10"]
        self.assertEqual(st["status"], "searching")
        self.assertEqual(st["bad_candidates"], [])
        bridge.save_state({"items": {}})
        self.mock.requests.clear()
        self.mock.enqueue_mode = "ok"
        bridge.run_cycle()
        bridge.run_cycle()
        posts = [r for r in self.mock.requests if r[0] == "POST" and "/transfers/downloads/" in r[1]]
        self.assertEqual(len(posts), 1)

    def test_check_imports_completed_rejections_hasfile_false(self):
        self.mock.movie_has_file = False
        cand = {"username": "u1", "filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024, "enqueued_at": bridge.now_iso()}
        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/Ponyo (2008)", "files": [{"filename": cand["filename"], "state": "Completed, Succeeded"}]}]}]
        self.mock.manualimport_resp = [{"name": "Ponyo.2008.1080p.mkv", "path": "/data/downloads/slskd/Ponyo (2008)/Ponyo.2008.1080p.mkv", "quality": {}, "languages": [], "rejections": [{"reason": "Sample"}]}]
        bridge.check_imports(bridge.load_state())
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "failed")
        self.assertFalse(any("/command" in r[1] for r in self.mock.requests))

        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.manualimport_resp[0]["rejections"] = []
        self.mock.cmd_statuses = ["queued", "started", "completed"]
        self.mock.cmd_idx = 0
        self.mock.movie_has_file = False
        bridge.check_imports(bridge.load_state())
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "failed")

        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.cmd_idx = 0
        self.mock.movie_has_file = True
        bridge.check_imports(bridge.load_state())
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "imported")
        cmd_post = [r for r in self.mock.requests if r[0] == "POST" and r[1] == "/radarr/api/v3/command"][-1]
        self.assertEqual(json.loads(cmd_post[2])["importMode"], "Copy")
        mi_gets = [r[1] for r in self.mock.requests if r[0] == "GET" and "/manualimport" in r[1]]
        self.assertTrue(mi_gets and "filterExistingFiles=false" in mi_gets[-1] and "movieId=" not in mi_gets[-1])

    def test_transfer_failures_and_queue_timeout(self):
        self.mock.movie_has_file = False
        c1 = {"username": "u1", "filename": "Movies\\A.mkv", "size": 1000, "enqueued_at": bridge.now_iso()}
        c2 = {"username": "u2", "filename": "Movies\\B.mkv", "size": 1000}
        for bad_state in ("Completed, Errored", "Completed, Cancelled", "Completed, TimedOut", "Completed, Rejected"):
            bridge.save_state({"items": {"movie:2": {"status": "queued", "chosen": c1, "candidates": [c1, c2], "bad_candidates": []}}})
            self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/A", "files": [{"filename": "Movies\\A.mkv", "state": bad_state}]}]}]
            bridge.check_imports(bridge.load_state())
            self.assertEqual(bridge.load_state()["items"]["movie:2"]["chosen"]["username"], "u2")

        old_ts = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
        c1_old = {**c1, "enqueued_at": old_ts}
        bridge.save_state({"items": {"movie:3": {"status": "queued", "chosen": c1_old, "candidates": [c1_old, c2], "bad_candidates": [], "slskd_transfer_id": "tid99"}}})
        self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/A", "files": [{"filename": "Movies\\A.mkv", "id": "tid99", "state": "Queued, Remotely"}]}]}]
        self.mock.requests.clear()
        bridge.check_imports(bridge.load_state())
        self.assertTrue(any(r[0] == "DELETE" and "tid99" in r[1] for r in self.mock.requests))
        self.assertEqual(bridge.load_state()["items"]["movie:3"]["chosen"]["username"], "u2")

    def test_api_errors_401_404_500_invalid_json_do_not_corrupt_state(self):
        bridge.save_state({"items": {"movie:99": {"status": "imported"}}})
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        for err in ((401, "unauth"), (404, "missing"), (500, "err"), (200, "{bad json")):
            self.mock.force_error = {"/slskd/api/v0/searches": err}
            bridge.run_cycle()
            st = bridge.load_state()
            self.assertEqual(st["items"]["movie:99"]["status"], "imported")

class TestBridgeP06(unittest.TestCase):
    def setUp(self):
        self.mock = MockState()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.srv.mock = self.mock
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.port = self.srv.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = (bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
                     bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.HTTP_TIMEOUT,
                     bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC, bridge.ARR_PREFIX, bridge.MAX_ACTIVE_DOWNLOADS)
        bridge.RADARR_URL = f"http://127.0.0.1:{self.port}/radarr"
        bridge.SONARR_URL = f"http://127.0.0.1:{self.port}/sonarr"
        bridge.SLSKD_URL  = f"http://127.0.0.1:{self.port}/slskd"
        bridge.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        bridge.HEARTBEAT_FILE = os.path.join(self.tmp.name, "heartbeat")
        bridge.DRY_RUN = False
        bridge.ALLOWLIST_IDS = {"movie:10", "movie:11", "movie:12"}
        bridge.TAG_OPT_IN = ""
        bridge.MIN_FREE_GB = 0
        bridge.SEARCHES_PER_HOUR = 100
        bridge.PAUSE_FILE = os.path.join(self.tmp.name, "PAUSE")
        bridge._search_timestamps = []
        bridge.HTTP_TIMEOUT = 0.5
        bridge.POLL_INTERVAL_SEC = 0.05
        bridge.SEARCH_MIN_INTERVAL_SEC = 0
        bridge._consecutive_empty_searches = 0
        bridge._search_timestamps = []
        bridge.ARR_PREFIX = "/slskd-downloads"
        bridge.MAX_ACTIVE_DOWNLOADS = 1

    def tearDown(self):
        (bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
         bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.HTTP_TIMEOUT,
         bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC, bridge.ARR_PREFIX, bridge.MAX_ACTIVE_DOWNLOADS) = self.orig
        bridge.TAG_OPT_IN = "soulseek"
        bridge.MIN_FREE_GB = 200.0
        bridge.SEARCHES_PER_HOUR = 20
        bridge.PAUSE_FILE = "/data/PAUSE"
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_transient_503_and_timeout_adopt_vs_failed(self):
        c1 = {"username": "u1", "filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}
        c2 = {"username": "u2", "filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 9000, "files": [{"filename": c1["filename"], "size": c1["size"]}]},
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000, "files": [{"filename": c2["filename"], "size": c2["size"]}]},
        ]
        self.mock.force_error = {"/slskd/api/v0/transfers/downloads/u1": (503, "busy")}
        bridge.run_cycle()
        st = bridge.load_state()["items"]["movie:10"]
        self.assertEqual(st["status"], "searching")
        self.assertEqual(st["attempts"], 0)
        self.assertEqual(st["bad_candidates"], [])

        self.mock.force_error = {"/slskd/api/v0/transfers/downloads/u1": ("timeout", None)}
        bridge.save_state({"items": {}})
        with patch.object(bridge, "find_existing_user_transfer", return_value={"id": "adopted1"}):
            bridge.run_cycle()
        st = bridge.load_state()["items"]["movie:10"]
        self.assertEqual(st["status"], "queued")
        self.assertEqual(st["chosen"]["username"], "u1")
        self.assertEqual(st["slskd_transfer_id"], "adopted1")

        self.mock.force_error = {}
        self.mock.enqueue_mode = "failed"
        entry = {"status": "searching", "attempts": 0, "bad_candidates": [], "candidates": [c1, c2]}
        res1 = bridge.enqueue_candidate("movie:10", entry, c1, {"items": {}})
        self.assertEqual(res1, "definitive")
        self.assertIn(f"u1:{c1['filename']}", entry["bad_candidates"])
        self.mock.enqueue_mode = "ok"
        res2 = bridge.enqueue_candidate("movie:10", entry, c2, {"items": {}})
        self.assertEqual(res2, "ok")
        self.assertEqual(entry["chosen"]["username"], "u2")

    def test_real_http_timeout_in_search_does_not_corrupt(self):
        bridge.save_state({"items": {"movie:99": {"status": "imported"}}})
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        self.mock.force_error = {"/slskd/api/v0/searches": ("timeout", None)}
        bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"]["movie:99"]["status"], "imported")

    def test_size_mismatch_rejected_by_manualimport(self):
        cand = {"username": "u1", "filename": "Movies\\Ponyo.mkv", "size": 2000*1024*1024, "enqueued_at": bridge.now_iso()}
        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.movie_has_file = False
        self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/P", "files": [{"filename": cand["filename"], "state": "Completed, Succeeded"}]}]}]
        self.mock.manualimport_resp = [{"name": "Ponyo.mkv", "path": "/data/downloads/slskd/P/Ponyo.mkv", "size": 500*1024*1024, "quality": {}, "languages": [], "rejections": []}]
        bridge.check_imports(bridge.load_state())
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "failed")

    def test_external_hasfile_and_deleted_movie_cleanup(self):
        cand = {"username": "u1", "filename": "Movies\\A.mkv", "size": 1000, "enqueued_at": bridge.now_iso()}
        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "slskd_transfer_id": "t1", "candidates": [cand], "bad_candidates": []}}})
        self.mock.movie_has_file = True
        self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/A", "files": [{"filename": "Movies\\A.mkv", "id": "t1", "state": "InProgress"}]}]}]
        self.mock.requests.clear()
        bridge.check_imports(bridge.load_state())
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "imported")
        self.assertTrue(any(r[0] == "DELETE" and "t1" in r[1] for r in self.mock.requests))

        bridge.save_state({"items": {"movie:404": {"status": "queued", "chosen": cand, "slskd_transfer_id": "t2", "candidates": [cand], "bad_candidates": []}}})
        self.mock.force_error = {"/radarr/api/v3/movie/404": (404, "not found")}
        bridge.check_imports(bridge.load_state())
        self.assertNotIn("movie:404", bridge.load_state()["items"])

    def test_utc_tz_in_timestamps(self):
        e = {"attempts": 0}
        bridge.set_no_match(e)
        dt = bridge.parse_iso(e["next_try"])
        self.assertIsNotNone(dt.tzinfo)
        self.assertEqual(dt.utcoffset(), timedelta(0))

class TestBridgeScopeUpdate(unittest.TestCase):
    def setUp(self):
        self.mock = MockState()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.srv.mock = self.mock
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.port = self.srv.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = (bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
                     bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.HTTP_TIMEOUT,
                     bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC, bridge.ARR_PREFIX, bridge.MAX_ACTIVE_DOWNLOADS)
        bridge.RADARR_URL = f"http://127.0.0.1:{self.port}/radarr"
        bridge.SONARR_URL = f"http://127.0.0.1:{self.port}/sonarr"
        bridge.SLSKD_URL  = f"http://127.0.0.1:{self.port}/slskd"
        bridge.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        bridge.HEARTBEAT_FILE = os.path.join(self.tmp.name, "heartbeat")
        bridge.DRY_RUN = False
        bridge.ALLOWLIST_IDS = {"movie:10", "movie:11", "movie:12"}
        bridge.TAG_OPT_IN = ""
        bridge.MIN_FREE_GB = 0
        bridge.SEARCHES_PER_HOUR = 100
        bridge.PAUSE_FILE = os.path.join(self.tmp.name, "PAUSE")
        bridge._search_timestamps = []
        bridge.HTTP_TIMEOUT = 0.5
        bridge.POLL_INTERVAL_SEC = 0.05
        bridge.SEARCH_MIN_INTERVAL_SEC = 0
        bridge._consecutive_empty_searches = 0
        bridge._search_timestamps = []
        bridge.ARR_PREFIX = "/slskd-downloads"
        bridge.MAX_ACTIVE_DOWNLOADS = 1

    def tearDown(self):
        (bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
         bridge.HEARTBEAT_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS, bridge.HTTP_TIMEOUT,
         bridge.POLL_INTERVAL_SEC, bridge.SEARCH_MIN_INTERVAL_SEC, bridge.ARR_PREFIX, bridge.MAX_ACTIVE_DOWNLOADS) = self.orig
        bridge.TAG_OPT_IN = "soulseek"
        bridge.MIN_FREE_GB = 200.0
        bridge.SEARCHES_PER_HOUR = 20
        bridge.PAUSE_FILE = "/data/PAUSE"
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_to_arr_folder_slskd_downloads_prefix(self):
        self.assertEqual(bridge.to_arr_folder("/downloads/The Wind Rises (2013)"), "/slskd-downloads/The Wind Rises (2013)")

    def test_unwritable_data_aborts_cycle_without_enqueue(self):
        bridge.STATE_FILE = "/nonexistent_ro_dir/state.json"
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        self.mock.requests.clear()
        bridge.run_cycle()
        self.assertEqual(self.mock.requests, [])

    def test_enqueuing_persisted_before_post_and_resolved_after_restart(self):
        cand = {"username": "u1", "filename": "Movies\\Ponyo.mkv", "size": 2000*1024*1024, "enqueued_at": bridge.now_iso()}
        bridge.save_state({"items": {"movie:10": {"status": "enqueuing", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        with patch.object(bridge, "find_existing_user_transfer", side_effect=lambda u, fn: {"id": "t_recovered"} if u == "u1" else None):
            bridge.check_imports(bridge.load_state())
        st = bridge.load_state()["items"]["movie:10"]
        self.assertEqual(st["status"], "queued")
        self.assertEqual(st["slskd_transfer_id"], "t_recovered")

    def test_max_active_downloads_limit(self):
        self.mock.radarr_missing = [
            {"id": 10, "title": "Ponyo", "year": 2008},
            {"id": 11, "title": "Up", "year": 2009},
        ]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [
                 {"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024},
                 {"filename": "Movies\\Up (2009)\\Up.2009.1080p.mkv", "size": 2000*1024*1024},
             ]}
        ]
        bridge.save_state({"items": {}})
        self.mock.slskd_search_resp[0]["files"][0]["filename"] = "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv"
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
        posts = [r for r in self.mock.requests if r[0] == "POST" and "/transfers/downloads/" in r[1]]
        self.assertEqual(len(posts), 1)

    def test_normalize_words_hyphens_and_commas(self):
        self.assertEqual(bridge.normalize_words("WALL-E.2008.1080p.x264-GRP"), ["wall", "e", "2008", "1080p", "x264", "grp"])
        self.assertEqual(bridge.normalize_words("Yes, Madam! (1985)"), ["yes", "madam", "1985"])

    def test_pending_saved_before_post_and_crash_recovery(self):
        c1 = {"username": "u1", "filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}
        c_old = {"username": "u0", "filename": "Movies\\Old.mkv", "size": 2000*1024*1024}
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008}]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": c1["filename"], "size": c1["size"]}]},
        ]
        # Simulate crash right after enqueue_candidate POST succeeds (before run_cycle's final save_state)
        orig_save = bridge.save_state
        save_calls = []
        def crash_on_second_save(st):
            save_calls.append(json.loads(json.dumps(st)))
            orig_save(st)
            if len(save_calls) == 1:
                pass
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.save_state({"items": {"movie:10": {"status": "searching", "chosen": c_old, "attempts": 0, "bad_candidates": []}}})
            entry = bridge.load_state()["items"]["movie:10"]
            state = {"items": {"movie:10": entry}}
            res = bridge.enqueue_candidate("movie:10", entry, c1, state)
            self.assertEqual(res, "ok")
            # First save (inside enqueue_candidate before POST) must have pending=c1 and chosen still c_old
            disk_before_post = bridge.load_state()["items"]["movie:10"]
            self.assertEqual(disk_before_post["status"], "enqueuing")
            self.assertEqual(disk_before_post["pending"]["username"], "u1")
            self.assertEqual(disk_before_post["chosen"]["username"], "u0")
            # After restart, check_imports adopts pending -> chosen when transfer exists in slskd
            with patch.object(bridge, "find_existing_user_transfer", side_effect=lambda u, fn: {"id": "t_pend"} if u == "u1" else None):
                bridge.check_imports(bridge.load_state())
            recovered = bridge.load_state()["items"]["movie:10"]
            self.assertEqual(recovered["status"], "queued")
            self.assertEqual(recovered["chosen"]["username"], "u1")
            self.assertNotIn("pending", recovered)

    def test_400_during_manual_import_does_not_burn_candidate(self):
        cand = {"username": "u1", "filename": "Movies\\Ponyo.mkv", "size": 2000*1024*1024, "enqueued_at": bridge.now_iso()}
        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.movie_has_file = False
        self.mock.transfers = [{"username": "u1", "directories": [{"directory": "/downloads/P", "files": [{"filename": cand["filename"], "state": "Completed, Succeeded"}]}]}]
        self.mock.manualimport_resp = [{"name": "Ponyo.mkv", "path": "/slskd-downloads/P/Ponyo.mkv", "size": 2000*1024*1024, "quality": {}, "languages": [], "rejections": []}]
        self.mock.force_error = {"/radarr/api/v3/command": (400, "Bad Request")}
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
        st = bridge.load_state()["items"]["movie:1"]
        self.assertEqual(st["status"], "queued")
        self.assertEqual(st["bad_candidates"], [])
        # Clearing 400 allows next cycle to import cleanly
        self.mock.force_error = {}
        self.mock.movie_has_file = True
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "imported")

    def test_missing_transfer_persists_and_importing_checks_command(self):
        cand = {"username": "u1", "filename": "Movies\\Ponyo.mkv", "size": 2000*1024*1024, "enqueued_at": bridge.now_iso()}
        # Case A: queued transfer missing for 3 separate run_cycle calls -> persists 1, 2, then resets to searching
        bridge.save_state({"items": {"movie:1": {"status": "queued", "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.movie_has_file = False
        self.mock.transfers = []
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
            self.assertEqual(bridge.load_state()["items"]["movie:1"]["missing_transfer_cycles"], 1)
            bridge.run_cycle()
            self.assertEqual(bridge.load_state()["items"]["movie:1"]["missing_transfer_cycles"], 2)
            bridge.run_cycle()
            st = bridge.load_state()["items"]["movie:1"]
            self.assertEqual(st["status"], "searching")
            self.assertEqual(st["missing_transfer_cycles"], 0)

        # Case B: importing + transfer missing 3 cycles + command completed & hasFile=True -> imported
        bridge.save_state({"items": {"movie:1": {"status": "importing", "radarr_command_id": 99, "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.cmd_statuses = ["completed"]
        self.mock.cmd_idx = 0
        self.mock.movie_has_file = True
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
            bridge.run_cycle()
            bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "imported")

        # Case C: importing + transfer missing 3 cycles + command running -> stays importing
        bridge.save_state({"items": {"movie:1": {"status": "importing", "radarr_command_id": 99, "chosen": cand, "candidates": [cand], "bad_candidates": []}}})
        self.mock.cmd_statuses = ["running"]
        self.mock.cmd_idx = 0
        self.mock.movie_has_file = False
        bridge.POLL_INTERVAL_SEC = 0.01
        with patch.object(bridge, "slskd_is_connected", return_value=True), patch.object(bridge, "poll_command", return_value="running"):
            bridge.run_cycle()
            bridge.run_cycle()
            bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "importing")

        # Case D: importing + transfer missing 3 cycles + command failed -> failed (not stuck)
        with patch.object(bridge, "slskd_is_connected", return_value=True), patch.object(bridge, "poll_command", return_value="failed"):
            bridge.run_cycle()
            bridge.run_cycle()
            bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"]["movie:1"]["status"], "failed")

    def test_consecutive_empty_searches_skip_backoff(self):
        self.mock.radarr_missing = [
            {"id": 10, "title": "Ponyo", "year": 2008},
            {"id": 11, "title": "Up", "year": 2009},
            {"id": 12, "title": "Heat", "year": 1995},
        ]
        self.mock.slskd_search_resp = []
        bridge.save_state({"items": {}})
        with patch.object(bridge, "slskd_is_connected", return_value=True):
            bridge.run_cycle()
        st = bridge.load_state()["items"]["movie:12"]
        self.assertEqual(st["status"], "searching")
        self.assertNotIn("next_try", st)


class TestBridgeEntrega1(unittest.TestCase):
    def setUp(self):
        self.mock = MockState()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.srv.mock = self.mock
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.port = self.srv.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = (
            bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
            bridge.HEARTBEAT_FILE, bridge.PAUSE_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS,
            bridge.TAG_OPT_IN, bridge.HTTP_TIMEOUT, bridge.POLL_INTERVAL_SEC,
            bridge.SEARCH_MIN_INTERVAL_SEC, bridge.SEARCHES_PER_HOUR,
            bridge.MAX_ACTIVE_DOWNLOADS, bridge.MIN_FREE_GB, bridge.MAX_QUEUE_LEN,
            bridge.MAX_MOVIE_BYTES, bridge.MAX_EPISODE_BYTES, bridge.EXTRA_BAD_WORDS,
        )
        bridge.RADARR_URL = f"http://127.0.0.1:{self.port}/radarr"
        bridge.SONARR_URL = f"http://127.0.0.1:{self.port}/sonarr"
        bridge.SLSKD_URL = f"http://127.0.0.1:{self.port}/slskd"
        bridge.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        bridge.HEARTBEAT_FILE = os.path.join(self.tmp.name, "heartbeat")
        bridge.PAUSE_FILE = os.path.join(self.tmp.name, "PAUSE")
        bridge.DRY_RUN = False
        bridge.ALLOWLIST_IDS = set()
        bridge.TAG_OPT_IN = "soulseek"
        bridge.HTTP_TIMEOUT = 1.0
        bridge.POLL_INTERVAL_SEC = 0.01
        bridge.SEARCH_MIN_INTERVAL_SEC = 0
        bridge.SEARCHES_PER_HOUR = 20
        bridge.MAX_ACTIVE_DOWNLOADS = 2
        bridge.MIN_FREE_GB = 200.0
        bridge.MAX_QUEUE_LEN = 15
        bridge.MAX_MOVIE_BYTES = 6000 * 1024 * 1024
        bridge.MAX_EPISODE_BYTES = 3000 * 1024 * 1024
        bridge.EXTRA_BAD_WORDS = ()
        bridge._search_timestamps = []
        bridge._consecutive_empty_searches = 0

    def tearDown(self):
        (
            bridge.RADARR_URL, bridge.SONARR_URL, bridge.SLSKD_URL, bridge.STATE_FILE,
            bridge.HEARTBEAT_FILE, bridge.PAUSE_FILE, bridge.DRY_RUN, bridge.ALLOWLIST_IDS,
            bridge.TAG_OPT_IN, bridge.HTTP_TIMEOUT, bridge.POLL_INTERVAL_SEC,
            bridge.SEARCH_MIN_INTERVAL_SEC, bridge.SEARCHES_PER_HOUR,
            bridge.MAX_ACTIVE_DOWNLOADS, bridge.MIN_FREE_GB, bridge.MAX_QUEUE_LEN,
            bridge.MAX_MOVIE_BYTES, bridge.MAX_EPISODE_BYTES, bridge.EXTRA_BAD_WORDS,
        ) = self.orig
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_closed_default_empty_tag_and_allowlist_does_nothing(self):
        bridge.TAG_OPT_IN = ""
        bridge.ALLOWLIST_IDS = set()
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]}]
        bridge.save_state({"items": {}})
        self.mock.requests.clear()
        bridge.run_cycle()
        self.assertFalse(any("/searches" in r[1] for r in self.mock.requests))
        self.assertFalse(any("/transfers/downloads/" in r[1] and r[0] == "POST" for r in self.mock.requests))

    def test_tag_opt_in_and_allowlist_additional_filter(self):
        self.mock.radarr_missing = [
            {"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]},
            {"id": 11, "title": "Up", "year": 2009, "tags": []},
        ]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}]},
        ]
        bridge.save_state({"items": {}})
        bridge.run_cycle()
        st = bridge.load_state()["items"]
        self.assertIn("movie:10", st)
        self.assertNotIn("movie:11", st)

        # ALLOWLIST_IDS acts as an additional filter on top of TAG_OPT_IN
        bridge.save_state({"items": {}})
        bridge.ALLOWLIST_IDS = {"movie:11"}  # movie:11 lacks tag 1; movie:10 not in allowlist
        self.mock.requests.clear()
        bridge.run_cycle()
        self.assertEqual(bridge.load_state()["items"], {})

    def test_full_path_match_year_in_parent_folder(self):
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Archive\\2008\\Ghibli\\Subfolder\\Ponyo.1080p.mkv", "size": 2000*1024*1024}]},
        ]
        cands, expl = bridge.evaluate_candidates(peers, 350*1024*1024, ["Ponyo"], year=2008)
        self.assertEqual(len(cands), 1)
        self.assertEqual(expl[0]["matched_variant"], "Ponyo")
        self.assertEqual(expl[0]["matched_year"], "2008")

    def test_rejects_locked_no_free_slot_and_long_queue(self):
        peers = [
            {"username": "u_locked_list", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [], "lockedFiles": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.mkv", "size": 2000*1024*1024}]},
            {"username": "u_locked_flag", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.mkv", "size": 2000*1024*1024, "isLocked": True}]},
            {"username": "u_noslot", "hasFreeUploadSlot": False, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.mkv", "size": 2000*1024*1024}]},
            {"username": "u_longq", "hasFreeUploadSlot": True, "queueLength": 20, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.mkv", "size": 2000*1024*1024}]},
        ]
        cands, expl = bridge.evaluate_candidates(peers, 350*1024*1024, ["Ponyo"], year=2008)
        self.assertEqual(cands, [])
        reasons = {e["username"]: e["reason"] for e in expl}
        self.assertEqual(reasons["u_locked_list"], "locked")
        self.assertEqual(reasons["u_locked_flag"], "locked")
        self.assertEqual(reasons["u_noslot"], "no free upload slot")
        self.assertIn("queue too long", reasons["u_longq"])

    def test_explain_mode_strictly_read_only_and_respects_pause_and_rate_limit(self):
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]}]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}]},
        ]
        initial_state = {"items": {"movie:99": {"status": "imported"}}}
        bridge.save_state(initial_state)
        with open(bridge.STATE_FILE, "rb") as _bf:
            before_bytes = _bf.read()
        self.mock.requests.clear()

        with patch.object(bridge, "save_state", side_effect=AssertionError("save_state must not be called in --explain")):
            with self.assertLogs("soulbridge", level="INFO") as cm:
                bridge.run_explain()

        self.assertTrue(any(r[0] == "POST" and r[1] == "/slskd/api/v0/searches" for r in self.mock.requests))
        logs_joined = "\n".join(cm.output)
        self.assertIn("[EXPLAIN PICK #1]", logs_joined)
        self.assertIn("[EXPLAIN SUMMARY]", logs_joined)

        # Fail if any write endpoint (other than temporary search POST/DELETE) was called
        write_reqs = [
            r for r in self.mock.requests
            if r[0] in ("POST", "PUT", "PATCH", "DELETE")
            and not r[1].startswith("/slskd/api/v0/searches")
        ]
        self.assertEqual(write_reqs, [])
        self.assertFalse(any("/manualimport" in r[1] for r in self.mock.requests))
        self.assertFalse(any("/command" in r[1] for r in self.mock.requests))
        with open(bridge.STATE_FILE, "rb") as _af:
            self.assertEqual(_af.read(), before_bytes)

        # --explain respects PAUSE_FILE
        with open(bridge.PAUSE_FILE, "w") as f:
            f.write("1")
        self.mock.requests.clear()
        bridge.run_explain()
        self.assertEqual(self.mock.requests, [])
        os.remove(bridge.PAUSE_FILE)

        # --explain respects SEARCHES_PER_HOUR
        bridge.SEARCHES_PER_HOUR = 1
        bridge._search_timestamps = [time.time()]
        self.mock.requests.clear()
        bridge.run_explain()
        self.assertFalse(any(r[0] == "POST" and "/searches" in r[1] for r in self.mock.requests))

    def test_pause_kill_switch_skips_cycle(self):
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]}]
        with open(bridge.PAUSE_FILE, "w") as f:
            f.write("paused")
        self.mock.requests.clear()
        bridge.run_cycle()
        self.assertEqual(self.mock.requests, [])

    def test_searches_per_hour_stops_without_backoff(self):
        bridge.SEARCHES_PER_HOUR = 2
        self.mock.radarr_missing = [
            {"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]},
            {"id": 11, "title": "Up", "year": 2009, "tags": [1]},
            {"id": 12, "title": "Heat", "year": 1995, "tags": [1]},
        ]
        self.mock.slskd_search_resp = []
        bridge.save_state({"items": {}})
        bridge.run_cycle()
        search_posts = [r for r in self.mock.requests if r[0] == "POST" and r[1] == "/slskd/api/v0/searches"]
        self.assertEqual(len(search_posts), 2)
        st = bridge.load_state()["items"]
        self.assertNotIn("next_try", st.get("movie:12", {}))

    def test_min_free_gb_blocks_enqueue(self):
        bridge.MIN_FREE_GB = 200.0
        self.mock.radarr_diskspace = [{"path": "/data", "freeSpace": 150 * 1024 * 1024 * 1024}]
        self.mock.radarr_missing = [{"id": 10, "title": "Ponyo", "year": 2008, "tags": [1]}]
        self.mock.slskd_search_resp = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies\\Ponyo (2008)\\Ponyo.2008.1080p.mkv", "size": 2000*1024*1024}]},
        ]
        bridge.save_state({"items": {}})
        bridge.run_cycle()
        posts = [r for r in self.mock.requests if r[0] == "POST" and "/transfers/downloads/" in r[1]]
        self.assertEqual(posts, [])

    def test_rejects_extras_storyboards_and_extra_bad_words(self):
        p1 = "movies/The Wind Rises (2013) (hevc 1080p)/extras/Complete Storyboards.mkv"
        p2 = "movies/The Wind Rises (2013) (hevc 1080p)/extras/Press Conference for the Announcement of the Completion of the Film.mkv"
        peers = [
            {"username": "u1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [
                 {"filename": p1, "size": 894 * 1024 * 1024},
                 {"filename": p2, "size": 900 * 1024 * 1024},
             ]},
        ]
        cands, expl = bridge.evaluate_candidates(peers, 350 * 1024 * 1024, ["The Wind Rises"], year=2013)
        self.assertEqual(cands, [])
        self.assertEqual([e["reason"] for e in expl], ["bad word 'extras'", "bad word 'extras'"])

        bridge.EXTRA_BAD_WORDS = ("dubbed",)
        peers2 = [
            {"username": "u2", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5000,
             "files": [{"filename": "Movies/Ponyo (2008)/Ponyo.2008.Dubbed.1080p.mkv", "size": 1500 * 1024 * 1024}]},
        ]
        cands2, expl2 = bridge.evaluate_candidates(peers2, 350 * 1024 * 1024, ["Ponyo"], year=2008)
        self.assertEqual(cands2, [])
        self.assertEqual(expl2[0]["reason"], "bad word 'dubbed'")

    def test_max_movie_mb_cap_prefers_smaller_valid_release(self):
        bridge.MAX_MOVIE_BYTES = 6000 * 1024 * 1024
        peers = [
            {"username": "u_huge", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 20 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.mkv", "size": int(8108.9 * 1024 * 1024)}]},
            {"username": "u_fit", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 2 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.mkv", "size": int(2132.8 * 1024 * 1024)}]},
        ]
        cands, expl = bridge.evaluate_candidates(peers, 350 * 1024 * 1024, ["The Wind Rises"], year=2013, max_bytes=bridge.MAX_MOVIE_BYTES)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["username"], "u_fit")
        self.assertEqual(cands[0]["size_mb"], 2132.8)
        rejected = [e for e in expl if not e["accepted"]]
        self.assertEqual(rejected[0]["reason"], "size out of range (8108.9 MB)")

    def test_diskspace_fail_closed_on_error_empty_or_no_applicable_disk(self):
        # 1. Empty list
        self.mock.radarr_diskspace = []
        self.assertFalse(bridge.has_enough_diskspace(1000))
        # 2. No applicable disk
        self.mock.radarr_diskspace = [{"path": "/unrelated", "freeSpace": 999 * 1024 ** 3}]
        self.assertFalse(bridge.has_enough_diskspace(1000))
        # 3. HTTP 500 error
        self.mock.force_error = {"/radarr/api/v3/diskspace": (500, "err")}
        self.assertFalse(bridge.has_enough_diskspace(1000))


    def test_build_title_variants_dedup_and_cap(self):
        item = {
            "title": "The Wind Rises",
            "originalTitle": "風立ちぬ",
            "alternateTitles": [
                {"title": "The Wind Rises"},
                {"title": "Kaze Tachinu"},
                {"title": "Extra Ignored Title"},
            ],
        }
        self.assertEqual(
            bridge.build_title_variants(item),
            ["The Wind Rises", "風立ちぬ", "Kaze Tachinu"],
        )

    def test_audio_preference_score_and_ranking(self):
        peers = [
            {"username": "u_dub", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 10 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.English.Dub.mkv", "size": 1500 * 1024 * 1024}]},
            {"username": "u_neutral", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 8 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.mkv", "size": 1500 * 1024 * 1024}]},
            {"username": "u_jp", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 4 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.Japanese.mkv", "size": 1500 * 1024 * 1024}]},
            {"username": "u_dual", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1 * 1024 * 1024,
             "files": [{"filename": "Movies/The Wind Rises (2013)/The.Wind.Rises.2013.1080p.Dual.Audio.mkv", "size": 1500 * 1024 * 1024}]},
        ]
        cands, _ = bridge.evaluate_candidates(
            peers, 350 * 1024 * 1024, ["The Wind Rises"], year=2013,
            max_bytes=6000 * 1024 * 1024, orig_lang="Japanese",
        )
        self.assertEqual([c["username"] for c in cands], ["u_dual", "u_jp", "u_neutral", "u_dub"])
        self.assertEqual([c["audio_score"] for c in cands], [3, 2, 1, 0])


class TestBridgeEntrega2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mock = MockState()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.srv.mock = self.mock
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        port = self.srv.server_address[1]
        bridge.RADARR_URL = f"http://127.0.0.1:{port}/radarr"
        bridge.SONARR_URL = f"http://127.0.0.1:{port}/sonarr"
        bridge.SLSKD_URL = f"http://127.0.0.1:{port}/slskd"
        bridge.DATA_DIR = self.tmp.name
        bridge.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        bridge.HEARTBEAT_FILE = os.path.join(self.tmp.name, "heartbeat")
        bridge.PAUSE_FILE = os.path.join(self.tmp.name, "PAUSE")
        bridge.DRY_RUN = False
        bridge.TAG_OPT_IN = "soulseek"
        bridge.ALLOWLIST_IDS = set()
        bridge.MAX_ITEMS = 5
        bridge.MAX_ACTIVE_DOWNLOADS = 2
        bridge.SEARCH_MIN_INTERVAL = 0
        bridge.POLL_INTERVAL_SEC = 0.01
        bridge.SEARCHES_PER_HOUR = 50
        bridge._search_timestamps.clear()
        bridge._consecutive_empty_searches = 0
        bridge.MIN_FREE_GB = 200
        bridge.MAX_EPISODE_BYTES = 3000 * 1024 * 1024

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_evaluate_season_packs_groups_maps_and_ranks(self):
        episodes = [
            {"id": 101, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 1},
            {"id": 102, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2},
        ]
        peers = [
            {"username": "u_jp", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 5 * 1024 * 1024,
             "files": [
                 {"filename": "Anime/Frieren/S01/Frieren.S01E01.1080p.Japanese.mkv", "size": 400 * 1024 * 1024},
                 {"filename": "Anime/Frieren/S01/Frieren.S01E02.1080p.Japanese.mkv", "size": 400 * 1024 * 1024},
                 {"filename": "Anime/Frieren/S01/extras/Frieren.S01E01.Interview.mkv", "size": 200 * 1024 * 1024},
             ]},
            {"username": "u_dual", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 2 * 1024 * 1024,
             "files": [
                 {"filename": "Anime/Frieren/Season 01/Frieren.S01E01.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
                 {"filename": "Anime/Frieren/Season 01/Frieren.S01E02.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
             ]},
        ]
        cands, _ = bridge.evaluate_season_packs(
            peers, 80 * 1024 * 1024, ["Frieren"], season=1, episodes=episodes, orig_lang="Japanese"
        )
        self.assertEqual([c["username"] for c in cands], ["u_dual", "u_jp"])
        self.assertEqual(cands[0]["matched_episodes"], [1, 2])
        self.assertEqual([f["episode_ids"] for f in cands[0]["files"]], [[101], [102]])

    def test_season_pack_enqueue_and_manual_import_e2e(self):
        series = {"id": 5, "title": "Frieren", "tags": [1], "originalLanguage": {"name": "Japanese"}}
        self.mock.sonarr_missing = [
            {"id": 101, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 1, "series": series},
            {"id": 102, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2, "series": series},
        ]
        self.mock.slskd_search_resp = [
            {"username": "u_dual", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 2 * 1024 * 1024,
             "files": [
                 {"filename": "Anime\\Frieren\\S01\\Frieren.S01E01.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
                 {"filename": "Anime\\Frieren\\S01\\Frieren.S01E02.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
             ]},
        ]
        bridge.run_cycle()
        st = bridge.load_state()
        self.assertIn("season:5:1", st["items"])
        self.assertEqual(st["items"]["season:5:1"]["status"], "queued")
        self.assertNotIn("episode:101", st["items"])

        # Complete transfers and verify multi-file ManualImport
        self.mock.transfers = [{
            "username": "u_dual",
            "directories": [{
                "directory": "/downloads/S01",
                "files": [
                    {"id": "t1", "filename": "Anime\\Frieren\\S01\\Frieren.S01E01.1080p.Dual.Audio.mkv", "state": "Completed, Succeeded"},
                    {"id": "t2", "filename": "Anime\\Frieren\\S01\\Frieren.S01E02.1080p.Dual.Audio.mkv", "state": "Completed, Succeeded"},
                ],
            }],
        }]
        self.mock.sonarr_manualimport_resp = [
            {"path": "/slskd-downloads/S01/Frieren.S01E01.1080p.Dual.Audio.mkv", "name": "Frieren.S01E01.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024, "quality": {"quality": {"id": 7}}, "languages": []},
            {"path": "/slskd-downloads/S01/Frieren.S01E02.1080p.Dual.Audio.mkv", "name": "Frieren.S01E02.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024, "quality": {"quality": {"id": 7}}, "languages": []},
        ]
        self.mock.sonarr_episodes = [
            {"id": 101, "hasFile": False},
            {"id": 102, "hasFile": False},
        ]
        bridge.run_cycle()
        st2 = bridge.load_state()
        self.assertEqual(st2["items"]["season:5:1"]["status"], "imported")
        cmd_reqs = [json.loads(r[2]) for r in self.mock.requests if r[0] == "POST" and r[1] == "/sonarr/api/v3/command"]
        self.assertEqual(len(cmd_reqs), 1)
        self.assertEqual([f["episodeIds"] for f in cmd_reqs[0]["files"]], [[101], [102]])

    def test_season_pack_no_match_falls_back_to_single_episode(self):
        series = {"id": 5, "title": "Frieren", "tags": [1], "originalLanguage": {"name": "Japanese"}}
        self.mock.sonarr_missing = [
            {"id": 101, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 1, "series": series},
            {"id": 102, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2, "series": series},
        ]
        # Only E01 exists -> not a season pack, should fall back to single episode
        self.mock.slskd_search_resp = [
            {"username": "u_ep1", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 2 * 1024 * 1024,
             "files": [
                 {"filename": "Anime/Frieren/Frieren.S01E01.1080p.mkv", "size": 400 * 1024 * 1024},
             ]},
        ]
        bridge.run_cycle()
        st = bridge.load_state()
        self.assertEqual(st["items"]["season:5:1"]["status"], "no_match")
        self.assertEqual(st["items"]["episode:101"]["status"], "queued")


    def test_preflight_validates_season_and_series_formats(self):
        bridge.RADARR_KEY = "k1"
        bridge.SONARR_KEY = "k2"
        bridge.SLSKD_KEY = "k3"
        old_allow = bridge.ALLOWLIST_IDS
        try:
            bridge.ALLOWLIST_IDS = {"season:77:1", "series:77", "movie:5", "episode:10"}
            bridge.preflight(read_only=True)
            bridge.ALLOWLIST_IDS = {"season:bad"}
            with self.assertRaises(RuntimeError):
                bridge.preflight(read_only=True)
        finally:
            bridge.ALLOWLIST_IDS = old_allow


    def test_season_pack_waits_while_any_file_not_completed(self):
        series = {"id": 5, "title": "Frieren", "tags": [1], "originalLanguage": {"name": "Japanese"}}
        self.mock.sonarr_missing = [
            {"id": 101, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 1, "series": series},
            {"id": 102, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2, "series": series},
        ]
        self.mock.slskd_search_resp = [
            {"username": "u_dual", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 2 * 1024 * 1024,
             "files": [
                 {"filename": "Anime\\Frieren\\S01\\Frieren.S01E01.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
                 {"filename": "Anime\\Frieren\\S01\\Frieren.S01E02.1080p.Dual.Audio.mkv", "size": 500 * 1024 * 1024},
             ]},
        ]
        bridge.run_cycle()
        # File 1 completed, File 2 is Queued, Locally -> must wait, NOT import early
        self.mock.transfers = [{
            "username": "u_dual",
            "directories": [{
                "directory": "/downloads/S01",
                "files": [
                    {"id": "t1", "filename": "Anime\\Frieren\\S01\\Frieren.S01E01.1080p.Dual.Audio.mkv", "state": "Completed, Succeeded"},
                    {"id": "t2", "filename": "Anime\\Frieren\\S01\\Frieren.S01E02.1080p.Dual.Audio.mkv", "state": "Queued, Locally"},
                ],
            }],
        }]
        self.mock.sonarr_episodes = [{"id": 101, "hasFile": False}, {"id": 102, "hasFile": False}]
        bridge.run_cycle()
        st = bridge.load_state()
        self.assertEqual(st["items"]["season:5:1"]["status"], "queued")
        cmd_reqs = [r for r in self.mock.requests if r[0] == "POST" and r[1] == "/sonarr/api/v3/command"]
        self.assertEqual(len(cmd_reqs), 0)


    def test_diskspace_custom_prefixes_and_windows_drive(self):
        old_pref = bridge.DISKSPACE_PREFIXES
        try:
            bridge.DISKSPACE_PREFIXES = ("/mnt/user",)
            self.mock.radarr_diskspace = [{"path": "/mnt/user/media", "freeSpace": 500 * 1024 ** 3}]
            self.assertTrue(bridge.has_enough_diskspace(1000))
            bridge.DISKSPACE_PREFIXES = ()
            self.mock.radarr_diskspace = [{"path": "D:\\Media", "freeSpace": 500 * 1024 ** 3}]
            self.assertTrue(bridge.has_enough_diskspace(1000))
        finally:
            bridge.DISKSPACE_PREFIXES = old_pref

if __name__ == "__main__":
    unittest.main(verbosity=2)
