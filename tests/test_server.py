from http.client import HTTPConnection
from pathlib import Path
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

from backchannel import server
from backchannel.config import Config

TOKEN = "test-token"


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = Config(
            share_root=self.root,
            token_file=self.root / "token",
            title="Night Shift",
            you_label="ME",
            agent_label="BOT",
            max_pending_uploads=3,
            max_upload_bytes=1024,
        )
        self.inbox = self.config.inbox
        self.inbox.mkdir(parents=True)

        # Keep a stalled upload from holding the suite for the real deadline.
        self.addCleanup(setattr, server.BridgeHandler, "timeout", server.BridgeHandler.timeout)
        server.BridgeHandler.timeout = 1

        self.server = server.build_server(self.config, token=TOKEN, port=0)
        self.addCleanup(self.server.server_close)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response, response.read().decode("utf-8", "replace")
        finally:
            connection.close()

    def get(self, path):
        response, body = self.request("GET", path)
        return response.status, body


class AuthTests(ServerCase):
    def test_session_routes_require_authorization(self):
        for method, path in (
            ("GET", "/transcript.txt"),
            ("POST", "/send?name=note.txt"),
        ):
            with self.subTest(path=path):
                response, _ = self.request(method, path, body=b"x")
                self.assertEqual(response.status, 404)

    def test_page_accessible_without_token(self):
        response, body = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn('id="auth-modal"', body)
        self.assertIn('id="body"', body)

    def test_a_wrong_token_is_refused(self):
        self.assertEqual(self.get("/transcript.txt?k=wrong")[0], 404)
        self.assertEqual(self.get(f"/transcript.txt?k={TOKEN}x")[0], 404)

    def test_a_non_ascii_token_is_refused_without_dropping_the_connection(self):
        self.assertEqual(self.get("/transcript.txt?k=%C3%A9")[0], 404)

    def test_authorization_header_accepted(self):
        headers = {"Authorization": f"Bearer {TOKEN}"}
        response, body = self.request("GET", "/transcript.txt", headers=headers)
        self.assertEqual(response.status, 200)

    def test_invalid_authorization_header_refused(self):
        headers = {"Authorization": "Bearer bad-token"}
        response, _ = self.request("GET", "/transcript.txt", headers=headers)
        self.assertEqual(response.status, 404)

    def test_an_unknown_route_is_refused_even_with_the_token(self):
        self.assertEqual(self.get(f"/etc/passwd?k={TOKEN}")[0], 404)
        self.assertEqual(self.get(f"/../token?k={TOKEN}")[0], 404)

    def test_the_token_file_is_created_private(self):
        path = self.root / "generated-token"
        token = server.load_token(path)

        self.assertTrue(token)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(server.load_token(path), token)

    def test_query_token_fallback_allowed_when_strict_auth_disabled(self):
        status, _ = self.get(f"/transcript.txt?k={TOKEN}")
        self.assertEqual(status, 200)

        response, _ = self.request("POST", f"/send?k={TOKEN}&name=query_auth.txt", body=b"test")
        self.assertEqual(response.status, 200)
        self.assertTrue((self.inbox / "query_auth.txt").exists())


class PageTests(ServerCase):
    def test_serves_the_composer_and_the_transcript_view(self):
        status, body = self.get(f"/?k={TOKEN}")

        self.assertEqual(status, 200)
        self.assertIn('id="body"', body)
        self.assertIn('id="text"', body)
        self.assertIn('id="files"', body)
        self.assertIn("/transcript.txt", body)

    def test_injects_the_configured_title_and_labels(self):
        _, body = self.get(f"/?k={TOKEN}")

        self.assertIn("Night Shift", body)
        self.assertIn('const YOU = "ME"', body)
        self.assertIn('const AGENT = "BOT"', body)

    def test_never_writes_the_token_into_the_page(self):
        _, body = self.get(f"/?k={TOKEN}")

        self.assertNotIn(TOKEN, body)

    def test_sends_the_privacy_headers(self):
        response, _ = self.request("GET", f"/?k={TOKEN}")

        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")


class TranscriptTests(ServerCase):
    def test_serves_the_mirrored_file(self):
        self.config.transcript_file.write_text("### ME  10:00", encoding="utf-8")

        status, body = self.get(f"/transcript.txt?k={TOKEN}")

        self.assertEqual(status, 200)
        self.assertIn("### ME  10:00", body)

    def test_survives_a_missing_mirror(self):
        status, body = self.get(f"/transcript.txt?k={TOKEN}")

        self.assertEqual(status, 200)
        self.assertIn("has not written", body)


class UploadTests(ServerCase):
    def send(self, name, body=b"payload", headers=None):
        return self.request("POST", f"/send?k={TOKEN}&name={name}", body, headers)

    def test_stores_the_body_in_the_inbox(self):
        response, _ = self.send("note.txt", b"what I sent")

        self.assertEqual(response.status, 200)
        self.assertEqual((self.inbox / "note.txt").read_text(encoding="utf-8"), "what I sent")

    def test_the_stored_file_is_private(self):
        self.send("note.txt")

        self.assertEqual((self.inbox / "note.txt").stat().st_mode & 0o777, 0o600)

    def test_repeated_names_do_not_replace_a_pending_file(self):
        self.send("note.txt", b"first message")

        response, _ = self.send("note.txt", b"replacement")

        self.assertEqual(response.status, 409)
        self.assertEqual((self.inbox / "note.txt").read_bytes(), b"first message")
        self.assertEqual([p.name for p in self.inbox.iterdir()], ["note.txt"])

    def test_an_existing_directory_is_a_conflict_without_a_partial_file(self):
        (self.inbox / "folder").mkdir()

        pending = []
        report = server.BridgeHandler._error

        def record_error(handler, status, message):
            pending.extend(p.name for p in self.inbox.iterdir())
            return report(handler, status, message)

        with patch.object(server.BridgeHandler, "_error", record_error):
            response, _ = self.send("folder")

        self.assertEqual(response.status, 409)
        self.assertEqual(pending, ["folder"])

    def test_in_flight_upload_reserves_capacity_before_reading_the_body(self):
        for index in range(2):
            self.send(f"existing-{index}.txt")
        started, release = Event(), Event()
        drain = server.BridgeHandler._drain

        def held_drain(handler, declared, target):
            started.set()
            release.wait(3)
            return drain(handler, declared, target)

        with patch.object(server.BridgeHandler, "_drain", held_drain):
            first = Thread(target=self.send, args=("first.txt",), daemon=True)
            first.start()
            try:
                self.assertTrue(started.wait(2))
                response, _ = self.send("second.txt")
                self.assertEqual(response.status, 429)
            finally:
                release.set()
                first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual((self.inbox / "first.txt").read_bytes(), b"payload")
        self.assertEqual(len(list(self.inbox.iterdir())), 3)

    def test_refuses_an_unsafe_name(self):
        for name in ("../escape.txt", "%2e%2e%2fescape", ".hidden", ""):
            with self.subTest(name=name):
                response, _ = self.send(name)

                self.assertEqual(response.status, 400)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_refuses_a_body_over_the_limit(self):
        response, _ = self.request(
            "POST",
            f"/send?k={TOKEN}&name=big.bin",
            body=b"",
            headers={"Content-Length": str(4096)},
        )

        self.assertEqual(response.status, 413)
        self.assertFalse((self.inbox / "big.bin").exists())

    def test_refuses_a_malformed_content_length(self):
        response, _ = self.request(
            "POST",
            f"/send?k={TOKEN}&name=note.txt",
            body=b"x",
            headers={"Content-Length": "twelve"},
        )

        self.assertEqual(response.status, 411)

    def test_refuses_an_empty_body(self):
        response, _ = self.request(
            "POST", f"/send?k={TOKEN}&name=empty.txt", body=b"", headers={}
        )

        self.assertEqual(response.status, 400)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_refuses_once_the_inbox_is_full(self):
        for index in range(3):
            self.send(f"note{index}.txt")

        response, _ = self.send("one-too-many.txt")

        self.assertEqual(response.status, 429)
        self.assertFalse((self.inbox / "one-too-many.txt").exists())

    def test_leaves_no_partial_file_behind_when_the_body_never_arrives(self):
        response, _ = self.request(
            "POST",
            f"/send?k={TOKEN}&name=short.bin",
            body=b"ab",
            headers={"Content-Length": "64"},
        )

        self.assertEqual(response.status, 408)
        self.assertEqual(list(self.inbox.iterdir()), [])


class StrictAuthTests(ServerCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = Config(
            share_root=self.root,
            token_file=self.root / "token",
            title="Night Shift",
            you_label="ME",
            agent_label="BOT",
            max_pending_uploads=3,
            max_upload_bytes=1024,
            strict_auth=True,
        )
        self.inbox = self.config.inbox
        self.inbox.mkdir(parents=True)

        self.addCleanup(setattr, server.BridgeHandler, "timeout", server.BridgeHandler.timeout)
        server.BridgeHandler.timeout = 1

        self.server = server.build_server(self.config, token=TOKEN, port=0)
        self.addCleanup(self.server.server_close)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def test_strict_auth_rejects_query_tokens_on_protected_endpoints(self):
        for method, path in (
            ("GET", f"/transcript.txt?k={TOKEN}"),
            ("POST", f"/send?k={TOKEN}&name=note.txt"),
        ):
            with self.subTest(path=path):
                response, _ = self.request(method, path, body=b"hello")
                self.assertEqual(response.status, 404)

    def test_strict_auth_browser_flow(self):
        # 1. Fresh browser navigation to GET / loads the login page without credentials
        response, body = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn('id="auth-modal"', body)
        self.assertIn('id="body"', body)

        # 2. Protected transcript endpoint refuses unauthenticated and query-string attempts
        response, _ = self.request("GET", "/transcript.txt")
        self.assertEqual(response.status, 404)
        response, _ = self.request("GET", f"/transcript.txt?k={TOKEN}")
        self.assertEqual(response.status, 404)

        # 3. Supplying Bearer authorization unlocks reading transcript and sending uploads
        headers = {"Authorization": f"Bearer {TOKEN}"}
        response, _ = self.request("GET", "/transcript.txt", headers=headers)
        self.assertEqual(response.status, 200)

        response, _ = self.request(
            "POST", "/send?name=browser.txt", body=b"hello from browser", headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertTrue((self.inbox / "browser.txt").exists())

    def test_strict_auth_accepts_bearer_header_on_all_endpoints(self):
        headers = {"Authorization": f"Bearer {TOKEN}"}

        response, body = self.request("GET", "/", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertIn('id="body"', body)

        response, _ = self.request("GET", "/transcript.txt", headers=headers)
        self.assertEqual(response.status, 200)

        response, _ = self.request(
            "POST", "/send?name=note.txt", body=b"payload", headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertTrue((self.inbox / "note.txt").exists())


if __name__ == "__main__":
    unittest.main()
