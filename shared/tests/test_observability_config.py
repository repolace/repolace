"""The files under infra/observability agree with what the code sends."""

import json
import re
from pathlib import Path

import pytest
import yaml
from repolace_shared import telemetry

STACK = Path(__file__).resolve().parents[2] / "infra" / "observability"
COLLECTOR = yaml.safe_load((STACK / "collector.yaml").read_text())
SERVICES = yaml.safe_load((STACK / "compose.yml").read_text())["services"]
SUMS = COLLECTOR["connectors"]["signal_to_metrics"]["spans"]
DIMENSIONS = {d["name"] for d in COLLECTOR["connectors"]["span_metrics"]["dimensions"]}


def label(name):
    return re.sub(r"[^a-zA-Z0-9]", "_", name)


def expressions():
    for path in sorted((STACK / "grafana").rglob("*")):
        if path.suffix == ".json":
            for panel in json.loads(path.read_text())["panels"]:
                for target in panel["targets"]:
                    if target["datasource"]["type"] == "prometheus":
                        yield pytest.param(target["expr"], id=f"{path.stem}: {panel['title']}")
        elif path.parent.name == "alerting":
            for rule in yaml.safe_load(path.read_text())["groups"][0]["rules"]:
                yield pytest.param(rule["data"][0]["model"]["expr"], id=f"alert: {rule['title']}")


def test_the_collector_reads_only_attributes_the_code_sends():
    summed = {name for s in SUMS for name in re.findall(r'attributes\["([^"]+)"\]', json.dumps(s).replace('\\"', '"'))}
    grouped = {a["key"] for s in SUMS for a in s["attributes"]}
    assert "llm.cost_usd" in summed
    assert DIMENSIONS | summed | grouped <= telemetry.ATTRIBUTES.keys()


def test_no_metric_has_a_series_per_task():
    assert "task.id" not in DIMENSIONS | {a["key"] for s in SUMS for a in s["attributes"]}


@pytest.mark.parametrize("expr", expressions())
def test_every_panel_and_alert_reads_a_metric_and_labels_that_exist(expr):
    spans = {f"traces_span_metrics_{m}" for m in ("calls_total", "duration_seconds_bucket", "duration_seconds_sum")}
    sums = {f"{label(s['name'])}_total" for s in SUMS if "sum" in s}
    gauges = {label(g) for g in telemetry.GAUGES}
    used = set(re.findall(r"\b(?:traces|llm|tasks?)_\w+(?=[{)\[])", re.sub(r"by \([^)]*\)", "", expr)))
    assert used and used <= spans | sums | gauges
    labels = set(re.findall(r'(\w+)(?:=|!=|=~)"', expr)) | {
        x.strip() for group in re.findall(r"by \(([^)]*)\)", expr) for x in group.split(",")
    }
    assert labels <= {"le", "span_name"} | {label(d) for d in DIMENSIONS | {"llm.model"}}


def test_ports_are_on_localhost_and_images_are_pinned():
    for name, service in SERVICES.items():
        # The collector's address is a variable for the AWS host; unset, it is localhost like the rest.
        assert all(port.startswith(("127.0.0.1:", "${OTLP_BIND:-127.0.0.1}:")) for port in service["ports"]), name
        assert re.search(r":v?\d+\.\d+\.\d+$", service["image"]), name
        assert service["mem_limit"] and service["profiles"] == ["observability"], name


def test_ingest_needs_a_token():
    assert COLLECTOR["receivers"]["otlp"]["protocols"]["http"]["auth"] == {"authenticator": "bearertokenauth"}
