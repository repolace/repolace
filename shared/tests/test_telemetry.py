"""The tracing wrapper: off by default, an allowlist for attributes, and never in the task's way."""

import ast
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from repolace_shared import telemetry

ROOT = Path(__file__).resolve().parents[2]
SOURCES = [
    p
    for package in ("agents", "api", "eval", "gateway", "pipeline", "rag", "shared", "verify", "worker")
    for p in (ROOT / package).rglob("*.py")
    if not {"tests", ".venv", "cache", "runs"} & set(p.relative_to(ROOT).parts)
]


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry.install_provider(provider)
    yield exporter
    telemetry.install_provider(None)


class TestOff:
    def test_no_endpoint_starts_nothing(self, monkeypatch):
        monkeypatch.delenv(telemetry.ENDPOINT_ENV, raising=False)

        assert telemetry.configure_telemetry("test") is False
        with telemetry.span("x", {"stage.name": "clone"}) as span:
            assert span.traceparent is None, "an unrecorded trace must not be written to a row"
            assert telemetry.current_ids() is None

    def test_the_standard_variables_do_not_turn_it_on(self, monkeypatch):
        """The Docker CLI reads those, so an operator may have set them for it."""
        monkeypatch.delenv(telemetry.ENDPOINT_ENV, raising=False)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")

        assert telemetry.configure_telemetry("test") is False

    def test_importing_it_does_not_load_the_sdk_or_the_exporter(self):
        code = (
            "import sys, repolace_shared.telemetry as t\n"
            "with t.span('x'): pass\n"
            "print([m for m in sys.modules if m.startswith(('opentelemetry.sdk', 'opentelemetry.exporter', 'google.protobuf'))])"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
        assert done.stdout.strip() == "[]"


class TestAttributes:
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("issue.title", "crash"),  # not on the list
            ("stage.name", "the parser crashes"),  # prose
            ("stage.name", "tests/test_a.py::test_b"),  # a test id
            ("tool.name", "src/app.py"),  # a path
            ("task.outcome", "x" * 121),
            ("llm.model", "/etc/passwd"),
            ("sandbox.passed", True),  # a bool is an int to isinstance
            ("sandbox.passed", "3"),
            ("sandbox.error", "Traceback"),
        ],
    )
    def test_anything_else_is_dropped_and_the_block_still_runs(self, spans, name, value):
        ran = False
        with telemetry.span("x", {name: value}):
            ran = True

        (span,) = spans.get_finished_spans()
        assert ran and dict(span.attributes) == {}

    def test_the_values_the_code_records_are_kept(self, spans):
        kept = {
            "task.id": "0f8b2c1e-5a55-4f0e-9d8e-0a1b2c3d4e5f",
            "llm.model": "openrouter/vendor/model-1:free",
            "task.cost_usd": 0.25,
            "sandbox.error": False,
        }
        with telemetry.span("x", {**kept, "task.outcome": None}):
            pass

        (span,) = spans.get_finished_spans()
        assert dict(span.attributes) == kept, "None means not known, and is left out"

    def test_every_attribute_written_in_the_code_is_on_the_list(self):
        """A misspelt name would be dropped at run time, which no other test would notice."""
        prefixes = {name.split(".")[0] for name in telemetry.ATTRIBUTES}
        used = set()
        for path in SOURCES:
            text = path.read_text()
            # `traces.py` only reads spans back; `test_ui_timeline_db.py` holds what it reads to the same list.
            if "telemetry" not in text or path.name in ("telemetry.py", "traces.py"):
                continue
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Dict):
                    used |= {
                        k.value for k in node.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.split(".")[0] in prefixes and "." in k.value
                    }
        assert "stage.name" in used and "sandbox.kind" in used, "the scan found the call sites"
        assert used <= telemetry.ATTRIBUTES.keys()


class TestFailures:
    def test_an_exception_passes_through_and_leaves_only_its_type(self, spans):
        with pytest.raises(ValueError, match="SENTINEL"), telemetry.span("x"):
            raise ValueError("SENTINEL /home/someone/secret.py")

        (span,) = spans.get_finished_spans()
        assert span.status.status_code is StatusCode.ERROR
        assert dict(span.attributes) == {"error.type": "ValueError"}
        assert "SENTINEL" not in span.to_json()


class TestParent:
    def test_a_stored_traceparent_joins_the_trace(self, spans):
        with telemetry.span("first") as first:
            stored = first.traceparent
        with telemetry.span("second", parent=stored):
            pass

        one, two = spans.get_finished_spans()
        assert two.context.trace_id == one.context.trace_id
        assert two.parent.span_id == one.context.span_id

    @pytest.mark.parametrize("bad", ["", "nonsense", "00-0-0-01"])
    def test_a_malformed_one_starts_a_new_trace(self, spans, bad):
        with telemetry.span("x", parent=bad):
            pass
        (span,) = spans.get_finished_spans()
        assert span.parent is None


class Collector(BaseHTTPRequestHandler):
    seen: list

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.seen.append((self.path, self.headers.get("Authorization"), body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


class TestExport:
    @pytest.fixture(autouse=True)
    def clean(self):
        yield
        telemetry.shutdown()

    def test_a_span_a_log_line_and_a_gauge_reach_the_collector_with_the_token(self, monkeypatch):
        handler = type("Handler", (Collector,), {"seen": []})
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            monkeypatch.setenv(telemetry.ENDPOINT_ENV, f"http://127.0.0.1:{server.server_port}/")
            monkeypatch.setenv(telemetry.TOKEN_ENV, "ingest-token")
            assert telemetry.configure_telemetry("test")
            with telemetry.span("stage.clone"):
                telemetry.export_log("info", "the-log-line")
            telemetry.record_gauges({"tasks.queued": 3, "tasks.unknown": 1})
            telemetry.shutdown()
        finally:
            server.shutdown()

        assert {authorization for _, authorization, _ in handler.seen} == {"Bearer ingest-token"}
        bodies = {path: body for path, _, body in handler.seen}
        assert bodies.keys() == {"/v1/traces", "/v1/logs", "/v1/metrics"}
        assert all(b"repolace-test" in body for body in bodies.values())
        assert b"stage.clone" in bodies["/v1/traces"] and b"the-log-line" in bodies["/v1/logs"]
        assert b"tasks.queued" in bodies["/v1/metrics"] and b"tasks.unknown" not in bodies["/v1/metrics"]

    def test_an_unreachable_collector_delays_nothing_and_shutdown_is_bounded(self, monkeypatch):
        monkeypatch.setenv(telemetry.ENDPOINT_ENV, "http://127.0.0.1:1")
        monkeypatch.setattr(telemetry, "SHUTDOWN_TIMEOUT_SECONDS", 1.0)
        telemetry.configure_telemetry("test")

        worst = 0.0
        for _ in range(3000):  # more than the queue holds
            started = time.monotonic()
            with telemetry.span("x"):
                pass
            worst = max(worst, time.monotonic() - started)
        # The slowest one, not the total: the total measures how busy the machine is.
        assert worst < 1, "a span waited on the export"
        started = time.monotonic()
        telemetry.shutdown()
        assert time.monotonic() - started < 3
