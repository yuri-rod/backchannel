"""Read one operator-selected external run from the local Hexagon control plane."""

from pathlib import Path
from uuid import UUID

from ..models import AGENT, YOU, Message, TranscriptError

NAME = "hexagon"

# Producers opt in to sharing text. Tool payloads, receipts and errors stay private.
SPEAKERS = {"backchannel.user": YOU, "backchannel.assistant": AGENT}
STATUS = {
    "run.started": "Run started.",
    "runner.review": "Waiting for review.",
    "run.completed": "Run completed.",
    "run.failed": "Run failed.",
    "run.cancelled": "Run cancelled.",
}


def sessions(workspace):
    path = Path(workspace).expanduser()
    return [path] if path.is_file() and not path.is_symlink() else []


def _local_client():
    try:
        from hexagon import Hexagon
    except ImportError:
        raise TranscriptError(
            "install the optional Hexagon Python SDK to mirror a run"
        ) from None
    return Hexagon.local(timeout=5)


def parse(path):
    with Path(path).open("rb") as source:
        raw = source.read(128)
    try:
        run_id = str(UUID(raw.strip().decode("ascii")))
    except ValueError:
        raise TranscriptError("expected a Hexagon run UUID") from None
    if len(raw) == 128:
        raise TranscriptError("expected a Hexagon run UUID")

    messages = []
    try:
        client = _local_client()
        # Pin the high-water mark so an active worker cannot keep a poll open.
        end = int(client.external_run(run_id)["last_id"])
        cursor = 0
        while cursor < end:
            events = client.external_events(run_id, after=str(cursor))["events"]
            if not events:
                raise TranscriptError("incomplete Hexagon timeline")
            for event in events:
                if event["id"] != str(cursor + 1):
                    raise TranscriptError("incomplete Hexagon timeline")
                kind = event["type"]
                text = STATUS.get(kind)
                if kind in SPEAKERS:
                    text = event["data"].get("text")
                if isinstance(text, str) and text.strip():
                    messages.append(
                        Message(SPEAKERS.get(kind, AGENT), text, event["created_at"])
                    )
                cursor += 1
                if cursor == end:
                    break
    except TranscriptError:
        raise
    except Exception:
        # Never log credentials, request details or a response body from the SDK.
        raise TranscriptError("cannot read the selected local Hexagon run") from None
    return messages
