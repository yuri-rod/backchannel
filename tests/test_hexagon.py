import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from backchannel import mirror, transcript
from backchannel.config import Config
from backchannel.models import AGENT, YOU, TranscriptError
from backchannel.transcript import hexagon


def event(index, kind, text="not for the phone"):
    return {
        "id": str(index),
        "type": kind,
        "created_at": "2026-08-28T20:05:00Z",
        "data": {"text": text, "result": "private result"},
    }


class HexagonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_id = str(uuid4())
        self.path = self.root / "selected.run"
        self.path.write_text(self.run_id + "\n", encoding="ascii")
        self.config = Config(
            agent="hexagon", workspace=self.path, share_root=self.root / "share"
        )
        self.client = Mock(spec=["external_run", "external_events"])

    def test_only_an_explicit_file_selects_a_run(self):
        self.assertEqual(transcript.newest_session("hexagon", self.path), self.path)
        link = self.root / "link"
        link.symlink_to(self.path)
        for path in (self.root, link):
            with self.assertRaises(TranscriptError):
                transcript.newest_session("hexagon", path)
        self.path.write_text("bad ID", encoding="ascii")
        with self.assertRaisesRegex(TranscriptError, "UUID"):
            transcript.read("hexagon", self.path)

    def test_pages_only_show_opted_in_text_and_fixed_status(self):
        self.client.external_run.return_value = {"last_id": "8"}
        self.client.external_events.side_effect = [
            {
                "events": [
                    event(1, "run.started"),
                    event(2, "backchannel.user", "Any news?"),
                    event(3, "agent.tool_result"),
                    event(4, "agent.reasoning"),
                ]
            },
            {
                "events": [
                    event(5, "runner.review"),
                    event(6, "backchannel.assistant", "Check failed"),
                    event(7, "unknown"),
                    event(8, "run.failed"),
                    event(9, "backchannel.user"),
                ]
            },
        ]
        with patch.object(hexagon, "_local_client", return_value=self.client):
            rows = transcript.read("hexagon", self.path)
        self.client.external_run.assert_called_once_with(self.run_id)
        self.client.external_events.assert_called_with(self.run_id, after="4")
        self.assertEqual(
            [(r.speaker, r.text) for r in rows],
            [
                (AGENT, "Run started."),
                (YOU, "Any news?"),
                (AGENT, "Waiting for review."),
                (AGENT, "Check failed"),
                (AGENT, "Run failed."),
            ],
        )

    def test_fixed_selector_can_advance_without_touching_the_file(self):
        self.client.external_run.side_effect = [{"last_id": "1"}, {"last_id": "2"}]
        self.client.external_events.return_value = {
            "events": [event(1, "run.started"), event(2, "run.completed")]
        }
        with (
            patch.object(hexagon, "_local_client", return_value=self.client),
            patch.object(mirror.time, "sleep", side_effect=[None, KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):
            mirror.run(self.config)
        self.assertIn("Run completed.", self.config.transcript_file.read_text())

    def test_no_partial_or_sensitive_snapshot_on_failure(self):
        self.client.external_run.return_value = {"last_id": "2"}
        self.client.external_events.side_effect = [
            {"events": [event(1, "run.started")]},
            {"events": []},
            {"events": [event(2, "run.completed")]},
            RuntimeError("private error"),
        ]
        with patch.object(hexagon, "_local_client", return_value=self.client):
            for _ in range(3):
                log = io.StringIO()
                self.assertEqual(mirror.run(self.config, once=True, log=log), 1)
                self.assertNotIn("private", log.getvalue())
                self.assertFalse(self.config.transcript_file.exists())

    def test_missing_optional_sdk(self):
        with (
            patch.dict(sys.modules, {"hexagon": None}),
            self.assertRaisesRegex(TranscriptError, "optional Hexagon"),
        ):
            transcript.read("hexagon", self.path)
