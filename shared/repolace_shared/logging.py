import json
import logging
import re
import sys
from typing import Any

import structlog

from repolace_shared import telemetry
from repolace_shared.git.repo import redact


def _add_trace_ids(_logger: Any, _method: str, event: dict[str, Any]) -> dict[str, Any]:
    ids = telemetry.current_ids()
    if ids is not None:
        event["trace_id"], event["span_id"] = ids
    return event


def _redacted(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {_redacted(k): _redacted(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redacted(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # What the JSON renderer would do with it, done here so that its text is redacted too.
    return redact(repr(value))


def _redact_event(_logger: Any, _method: str, event: dict[str, Any]) -> dict[str, Any]:
    """Before rendering, not after: a pattern run over the JSON could match across two fields and break it."""
    return _redacted(event)


WITHHELD = "<withheld>"
_ERROR_TYPE = re.compile(r"[A-Z]\w*(?:Error|Exception|Exceeded|Timeout)(?=:|$)")


def _exportable(key: str, value: Any) -> Any:
    """What of a field may leave the host: numbers, identifiers, how long a list is, an error's type.

    The printed line keeps everything. An error message, a path or a list of test ids is what a repository
    or a model wrote, and helps only someone who can already read this host's logs.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, dict)):
        return len(value)
    if telemetry.is_identifier(key, value):
        return value
    error = _ERROR_TYPE.match(value)
    return error.group() if error else WITHHELD


def _export(_logger: Any, method: str, event: dict[str, Any]) -> dict[str, Any]:
    telemetry.export_log(method, json.dumps({k: _exportable(k, v) for k, v in event.items()}))
    return event


def configure_logging(service_name: str) -> None:
    """JSON lines on stdout, each one redacted, and a reduced copy exported when telemetry is on.

    Exported from here and never read back from Docker's log files: those also hold the sandbox
    containers' output, which can name a benchmark's hidden tests.
    """
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=logging.INFO)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            _add_trace_ids,
            _redact_event,
            _export,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )

    structlog.contextvars.bind_contextvars(service=service_name)
