"""Every log line is redacted JSON and names its trace; the exported copy carries no free text."""

import json

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from repolace_shared import telemetry
from repolace_shared.logging import configure_logging

TOKEN = "ghs_" + "a" * 36
KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"


@pytest.fixture
def log():
    before = structlog.get_config()
    configure_logging("test")
    yield structlog.get_logger()
    structlog.configure(**before)
    structlog.contextvars.clear_contextvars()


@pytest.fixture
def exported(monkeypatch):
    lines = []
    monkeypatch.setattr(telemetry, "export_log", lambda level, line: lines.append((level, line)))
    return lines


class Opaque:
    def __repr__(self):
        return f"<Opaque {TOKEN}>"


def test_a_credential_is_redacted_wherever_it_sits(log, capsys):
    try:
        raise RuntimeError(f"push failed: {TOKEN}")
    except RuntimeError:
        log.exception("x", a=TOKEN, nested={"k": [TOKEN, (TOKEN,)]}, other=Opaque(), first=KEY[:31], last=KEY)

    line = capsys.readouterr().out.strip()
    assert TOKEN not in line and "MIIabc" not in line
    event = json.loads(line)
    assert event["event"] == "x" and event["last"] == "<redacted-secret>" and "RuntimeError" in event["exception"]


def test_values_that_are_not_text_keep_their_type(log, capsys):
    log.info("x", n=3, f=0.5, b=True, none=None, items=[1, 2])

    event = json.loads(capsys.readouterr().out)
    assert (event["n"], event["f"], event["b"], event["none"], event["items"]) == (3, 0.5, True, None, [1, 2])


def test_the_exported_copy_keeps_numbers_and_identifiers_and_no_text(log, exported, capsys):
    try:
        raise RuntimeError("SECRETTEXT")
    except RuntimeError:
        log.exception(
            "pipeline.x", n=3, status="failed", model="vendor/model-1", path="src/a.py", error="ValueError: SECRETTEXT",
            reason="it said SECRETTEXT", failed=["tests/a.py::SECRETTEXT"], detail={"k": "SECRETTEXT"},
        )

    assert "SECRETTEXT" in capsys.readouterr().out, "the printed line keeps it"
    ((level, line),) = exported
    event = json.loads(line)
    assert level == "error" and "SECRETTEXT" not in line
    assert (event["event"], event["n"], event["status"], event["model"]) == ("pipeline.x", 3, "failed", "vendor/model-1")
    assert (event["error"], event["failed"], event["detail"]) == ("ValueError", 1, 1)
    assert event["path"] == event["reason"] == event["exception"] == "<withheld>"
    assert event["timestamp"].startswith("20")


def test_a_line_inside_a_span_names_it_and_one_outside_does_not(log, exported):
    telemetry.install_provider(TracerProvider(shutdown_on_exit=False))
    try:
        with telemetry.span("x"):
            log.info("inside")
        log.info("outside")
    finally:
        telemetry.install_provider(None)

    inside, outside = (json.loads(line) for _, line in exported)
    assert len(inside["trace_id"]) == 32 and len(inside["span_id"]) == 16
    assert "trace_id" not in outside
