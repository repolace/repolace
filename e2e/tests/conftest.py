"""A broker, a collector and worker processes for the end-to-end tests.

The broker and Redis have settings of their own and no default. `CELERY_BROKER_URL` may be the one a developer's
real worker listens on, and a test message there would run as a real task.
"""

import gzip
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SUPPORT = [str(ROOT / "pipeline" / "tests"), str(ROOT / "api" / "tests")]
sys.path[:0] = [p for p in SUPPORT if p not in sys.path]
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from pipeline_support import make_bare_origin, make_source_repo  # noqa: E402 -- needs the sys.path entry above

REQUIRED = "REPOLACE_TEST_E2E_REQUIRED"
TOKEN = "e2e-token"


@pytest.fixture(scope="session")
def services() -> dict[str, str]:
    found = {k: os.environ.get(f"REPOLACE_E2E_{k}", "") for k in ("BROKER_URL", "REDIS_URL")}
    if not all(found.values()):
        reason = "REPOLACE_E2E_BROKER_URL and REPOLACE_E2E_REDIS_URL are not both set"
        if os.environ.get(REQUIRED):
            pytest.fail(f"{reason} (and {REQUIRED} is set)")
        pytest.skip(reason)
    return found


@pytest.fixture
def broker_url(services) -> str:
    """The test broker, with nothing left on it by an earlier test."""
    from kombu import Connection

    with Connection(services["BROKER_URL"], connect_timeout=5) as connection:
        channel = connection.channel()
        for queue in ("celery", "repolace.maintenance"):
            # Emptied, not deleted: a pooled publisher connection remembers having declared the queue, and would
            # go on publishing to one that is gone.
            channel.queue_declare(queue, durable=True, auto_delete=False)
            channel.queue_purge(queue)
    return services["BROKER_URL"]


@dataclass
class Collector:
    """An OTLP/HTTP endpoint that keeps every body. Refuses a request without the token, as the real one does."""

    url: str
    bodies: dict[str, list[bytes]] = field(default_factory=lambda: {"traces": [], "metrics": [], "logs": []})

    def spans(self):
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

        return [
            (next(a.value.string_value for a in r.resource.attributes if a.key == "service.name"), span)
            for body in list(self.bodies["traces"])
            for r in ExportTraceServiceRequest.FromString(body).resource_spans
            for s in r.scope_spans
            for span in s.spans
        ]


@pytest.fixture
def collector():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            ok = self.headers.get("Authorization") == f"Bearer {TOKEN}"
            if ok:
                body = gzip.decompress(body) if self.headers.get("Content-Encoding") == "gzip" else body
                found.bodies[self.path.rsplit("/", 1)[-1]].append(body)
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    found = Collector(f"http://127.0.0.1:{server.server_port}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield found
    server.shutdown()
    server.server_close()


@dataclass
class Worker:
    process: subprocess.Popen
    log_path: Path

    def log(self) -> str:
        return self.log_path.read_text()

    def wait_for(self, text: str, seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while text not in self.log():
            assert self.process.poll() is None, f"the worker exited:\n{self.log()[-4000:]}"
            assert time.monotonic() < deadline, f"no {text!r} after {seconds} s:\n{self.log()[-4000:]}"
            time.sleep(0.1)

    def stop(self) -> None:
        """A warm shutdown, which is also when a child sends the spans it still holds."""
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                # Celery can wait forever here if a job was running: its embedded beat holds the result pipe open.
                self.process.wait(15)
        # The group, whatever happened: a pool child outlives a parent that was killed.
        with suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait()


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def start_worker(tmp_path, state, broker_url, services, postgres_url, collector):
    """Start a worker process: `start_worker("task")` or `start_worker("maintenance", ...)`, returned when ready."""
    source = make_source_repo(tmp_path / "source")
    origin = make_bare_origin(source, tmp_path / "origin.git")
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    started: list[Worker] = []

    def start(role: str, **overrides: str) -> Worker:
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(Path(__file__).parent), *SUPPORT]),
            "DATABASE_URL": postgres_url,
            "CELERY_BROKER_URL": broker_url,
            "REDIS_URL": services["REDIS_URL"],
            "WORKER_ROLE": role,
            "WORKER_CONCURRENCY": "1",
            "WORKSPACE_PARENT_DIR": str(workspaces),
            "TELEMETRY_OTLP_ENDPOINT": collector.url,
            "TELEMETRY_OTLP_TOKEN": TOKEN,
            "E2E_STATE": str(state),
            "E2E_ORIGIN_URL": f"file://{origin}",
            # No test here may reach a developer's daemon; the one that runs real containers passes its own.
            "DOCKER_HOST": "unix:///nonexistent/docker.sock",
            **overrides,
        }
        log_path = tmp_path / f"{role}-{len(started)}.log"
        # The maintenance worker calls none of the faked services, so it is the shipped one.
        module, queue = ("e2e_worker", "celery") if role == "task" else ("repolace_worker.celery_app", "repolace.maintenance")
        command = [sys.executable, "-m", "celery", "-A", module, "worker", "-l", "INFO", "-Q", queue, "-n", f"{role}@e2e"]
        if role == "maintenance":
            command += ["-B", "-s", str(tmp_path / "beat")]
        with log_path.open("wb") as out:
            process = subprocess.Popen(
                command, cwd=tmp_path, env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )
        worker = Worker(process, log_path)
        started.append(worker)
        worker.wait_for("worker.child.ready" if role == "task" else " ready.")
        return worker

    yield start
    for worker in started:
        worker.stop()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    return tmp_path / "origin.git"
