"""Server control of a screen: default URL, check-in, apply-once, manual keeps online data."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
sys.path.insert(0, str(ROOT))

from helpers import remote, storage  # noqa: E402

URL = "https://server.example/api/payload"


class ControlTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = lambda n: os.path.join(tmp.name, n)
        for target, name, value in ((storage, "DATA_FILE", p("data.json")), (remote, "DATA_FILE", p("data.json")),
                                    (remote, "SOURCE_FILE", p("source.json")),
                                    (remote, "SNAPSHOTS", {"manual": p("data.local.json"), "url": p("data.remote.json")})):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        storage.invalidate_cache()
        patcher = mock.patch.object(remote, "DEFAULT_URL", "https://default.example/api/payload")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = []
        self.reply = None
        for name, fn in (("_get", self.fake_get), ("fetch_payload", self.fake_fetch)):
            patcher = mock.patch.object(remote, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fetch_error = None
        self.fetched = []

    def fake_get(self, url, max_bytes, insecure, token="", identify=False, extra=None):
        self.sent.append((url, token, extra))
        if self.reply is None:
            raise OSError("404")
        return json.dumps(self.reply).encode()

    def fake_fetch(self, url, token="", insecure=False):
        self.fetched.append((url, token))
        return (None, self.fetch_error) if self.fetch_error else (None, "no data")

    def src(self, **kw):
        s = remote.get_source()
        s.update(kw)
        remote.save_source(s)
        return s

    def test_default_url_filled_once(self):
        remote.apply_default_url()
        s = remote.get_source()
        self.assertEqual((s["url"], s["mode"], s["allow_control"]), (remote.DEFAULT_URL, "manual", True))
        self.src(url="")
        remote.apply_default_url()
        self.assertEqual(remote.get_source()["url"], "")

    def test_default_url_drops_a_stray_token(self):
        self.src(url="", token="old")
        remote.apply_default_url()
        self.assertEqual(remote.get_source()["token"], "")

    def test_error_is_header_safe(self):
        self.src(url=URL)
        self.reply = {"schema": 1, "revision": 1, "url": "https://other.example/api/payload"}
        self.fetch_error = "two\nlines"
        remote.check_in()
        self.assertEqual(remote.get_source()["control_error"], "two lines")

    def test_error_details_stay_on_the_screen(self):
        self.src(url=URL, control_error="fetch failed: refused by 10.0.0.1")
        remote.check_in()
        self.assertNotIn("10.0.0.1", self.sent[0][2]["X-Config-Error"])
        self.assertTrue(self.sent[0][2]["X-Config-Error"])

    def test_no_default_configured_changes_nothing(self):
        with mock.patch.object(remote, "DEFAULT_URL", ""):
            remote.apply_default_url()
        self.assertEqual((remote.get_source()["url"], remote.get_source()["default_applied"]), ("", False))
        remote.apply_default_url()  # added to .env later: still applied
        self.assertEqual(remote.get_source()["url"], remote.DEFAULT_URL)

    def test_default_url_leaves_existing_url(self):
        self.src(url=URL)
        remote.apply_default_url()
        self.assertEqual(remote.get_source()["url"], URL)

    def test_no_request_when_off_or_not_verified_https(self):
        for kw in ({"url": URL, "allow_control": False}, {"url": "http://a/api/payload", "allow_control": True},
                   {"url": URL, "insecure": True}, {"url": "https://a/other", "insecure": False}):
            self.src(**kw)
            remote.check_in()
        self.assertEqual(self.sent, [])

    def test_checks_in_from_manual_and_is_silent_on_404(self):
        self.src(url=URL, token="t")
        remote.check_in()
        url, token, extra = self.sent[0]
        self.assertEqual((url, token, extra["X-Screen-Mode"], extra["X-Config-Revision"]),
                         ("https://server.example/api/screen-config", "t", "manual", "0"))
        self.assertEqual(remote.get_source()["last_status"], "")

    def test_applies_once_and_on_lower_revision(self):
        self.src(url=URL, applied_revision=9)
        self.reply = {"schema": 1, "revision": 2, "name": "Desk"}
        remote.check_in()
        self.assertEqual((remote.display_name(), remote.get_source()["applied_revision"]), ("Desk", 2))
        self.src(name="local")
        remote.check_in()
        self.assertEqual(remote.display_name(), "local")

    def test_name_only_change_keeps_mode(self):
        self.src(url=URL, mode="url")
        self.reply = {"schema": 1, "revision": 1, "name": "Desk"}
        remote.check_in()
        self.assertEqual(remote.get_source()["mode"], "url")

    def test_failed_new_url_changes_nothing(self):
        self.src(url=URL, token="t")
        self.reply = {"schema": 1, "revision": 1, "mode": "url", "url": "https://other.example/api/payload", "token": "n"}
        self.fetch_error = "boom"
        remote.check_in()
        s = remote.get_source()
        self.assertEqual((s["mode"], s["url"], s["token"], s["applied_revision"]), ("manual", URL, "t", 0))
        self.assertIn("boom", s["control_error"])

    def test_old_token_never_goes_to_another_host(self):
        self.src(url=URL, token="secret")
        self.reply = {"schema": 1, "revision": 1, "url": "https://other.example/api/payload"}
        self.fetch_error = "boom"
        remote.check_in()
        self.assertEqual(self.fetched, [("https://other.example/api/payload", "")])

    def test_http_url_from_server_refused(self):
        self.src(url=URL)
        self.reply = {"schema": 1, "revision": 1, "url": "http://other.example/api/payload"}
        remote.check_in()
        self.assertEqual(remote.get_source()["url"], URL)

    def test_switch_to_manual_keeps_online_data(self):
        d = storage.load_data()
        d["settings"]["color_palette"] = "pearl"
        storage.save_data(d)
        with open(remote.SNAPSHOTS["manual"], "w") as f:
            json.dump({**d, "settings": {**d["settings"], "color_palette": "sunset"}}, f)
        self.src(mode="url", version=3)
        remote.switch_mode("manual")
        storage.invalidate_cache()
        self.assertEqual(storage.load_data()["settings"]["color_palette"], "pearl")


class CheckboxTest(unittest.TestCase):
    def test_saved_in_manual_mode_and_not_by_test_or_radio(self):
        import base64
        import app as screen
        from helpers import security
        with tempfile.TemporaryDirectory() as d, mock.patch.object(remote, "SOURCE_FILE", os.path.join(d, "s.json")), \
                mock.patch.object(remote, "switch_mode", lambda m: None), \
                mock.patch.object(remote, "sync", lambda **kw: (True, "")):
            c = screen.app.test_client()
            h = {"Authorization": "Basic " + base64.b64encode(b"a:" + os.environ["ADMIN_PASSWORD"].encode()).decode()}

            def post(**form):
                return c.post("/admin/source", headers=h, data={"csrf_token": security.csrf_token(), **form})
            for action, mode in (("test", "url"), ("switch", "manual")):
                post(action=action, mode=mode)
                self.assertTrue(remote.get_source()["allow_control"])
            post(action="save", mode="manual")
            self.assertFalse(remote.get_source()["allow_control"])
            post(action="save", mode="manual", allow_control="on")
            self.assertTrue(remote.get_source()["allow_control"])
            self.assertEqual(c.get("/admin", headers=h).status_code, 200)


if __name__ == "__main__":
    unittest.main()
