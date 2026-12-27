"""The observability host's files (compose overlay, trace proxy, deploy script), checked statically. Nothing here
starts a container or touches AWS."""

import re
from pathlib import Path

import yaml

AWS = Path(__file__).resolve().parents[1]
OBSERVABILITY = AWS.parent / "observability"
DEPLOY = (AWS / "deploy-obs.sh").read_text()


def test_only_the_collector_and_the_proxy_listen_beyond_localhost():
    base = yaml.safe_load((OBSERVABILITY / "compose.yml").read_text())["services"]
    added = yaml.safe_load((OBSERVABILITY / "compose.aws.yml").read_text())["services"]
    assert not set(base) & set(added), "the server runs the laptop's services unchanged"
    open_ports = {n for n, s in (base | added).items() if any(not p.startswith("127.0.0.1:") for p in s.get("ports", []))}
    assert open_ports == {"otel-collector", "trace-proxy"}
    assert base["otel-collector"]["ports"] == ["${OTLP_BIND:-127.0.0.1}:4318:4318"], "localhost unless a host says otherwise"
    assert all("mem_limit" in s for s in (base | added).values())


def test_the_proxy_passes_one_request_shape_and_not_the_token():
    caddy = (OBSERVABILITY / "Caddyfile").read_text()
    assert caddy.count("reverse_proxy") == 1 and "handle @trace" in caddy
    for line in ("admin off", "method GET", 'header Authorization "Bearer {$TEMPO_READ_TOKEN}"', "header_up -Authorization", "respond 401"):
        assert line in caddy, line
    pattern = re.compile(re.search(r"path_regexp (\S+)", caddy).group(1))
    assert pattern.search("/api/v2/traces/" + "0" * 32)
    for path in ("/api/search", "/api/v2/traces/" + "0" * 32 + "/x", "/api/v2/traces/", "/x/api/v2/traces/" + "0" * 32):
        assert not pattern.search(path), path


def test_deploy_checks_the_secret_and_proves_both_tokens():
    assert "A-Za-z0-9]{32,}" in DEPLOY and "must differ" in DEPLOY
    assert DEPLOY.index("must differ") < DEPLOY.index("compose up")
    assert '== 401 ]]' in DEPLOY and "compose stop" in DEPLOY
    assert "-H \"Authorization" not in DEPLOY, "a token in argv is readable by any process on the host"
