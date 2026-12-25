"""scripts/airgap/smoke.sh fail-close and operability tests.

Hermetic: dry-run preview, empty-collection skip (exit 3), search success and
failure, degraded /healthz, a Qdrant pod that answers without a key, oc and KC selection, and trace arrival.
"""

import contextlib
import os
import sys
from pathlib import Path

import pytest

from tests.helpers_airgap import make_bin_tree, run_sh, system_path, write_stub

STUB_KC_TEMPLATE = """#!/bin/sh
# Check if this is the healthz probe, search query, or OpenObserve trace poll.
# The trace arm comes first: the trace-poll script mentions v1.search, so a
# search arm would swallow it.
for arg in "$@"; do
    case "$arg" in
        *healthz*)
            exit {health_exit}
            ;;
        *trace_arrival*)
            exit {trace_exit}
            ;;
        *search*)
            exit {search_exit}
            ;;
    esac
done
# If python script passed via stdin
content="$(cat)"
case "$content" in
    *healthz*) exit {health_exit} ;;
    *trace_arrival*) exit {trace_exit} ;;
    *search*) exit {search_exit} ;;
esac
exit {default_exit}
"""


@pytest.fixture
def smoke_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "smoke.sh"])
    return tmp_path


def _setup_stub(tmp_path, health_exit=0, search_exit=0, default_exit=0, trace_exit=0):
    script = STUB_KC_TEMPLATE.format(
        health_exit=health_exit, search_exit=search_exit, default_exit=default_exit,
        trace_exit=trace_exit,
    )
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, script)


def _run_smoke(tmp_path, *extra_env):
    env = {
        "PATH": system_path(tmp_path / 'bin'),
        "NAMESPACE": "test-ns",
        "QUERY": "IEA500I test",
        "TRACE_QUERY_URL": "http://o2:5080",
        "TRACE_QUERY_USER": "ops@example.invalid",
        "TRACE_QUERY_PASSWORD": "stub-secret",
    }
    for k, v in extra_env:
        env[k] = v
    return run_sh(tmp_path / "scripts" / "airgap" / "smoke.sh", env, tmp_path)


def test_smoke_dryrun_succeeds(smoke_tree):
    r = _run_smoke(smoke_tree, ("AIRGAP_DRYRUN", "1"))
    assert r.returncode == 0, r.stderr
    assert "[dryrun]" in r.stdout
    assert "healthz" in r.stdout
    assert "IEA500I test" in r.stdout


def _clean_sysbin(tmp_path):
    clean_bin = tmp_path / "clean_sysbin"
    if not clean_bin.exists():
        clean_bin.mkdir(exist_ok=True)
        for bin_dir in system_path().split(os.pathsep):
            p_dir = Path(bin_dir)
            if not p_dir.is_dir():
                continue
            for item in p_dir.iterdir():
                if item.name not in ("kubectl", "oc") and not (clean_bin / item.name).exists():
                    with contextlib.suppress(OSError):
                        (clean_bin / item.name).symlink_to(item)
    return clean_bin


def test_smoke_uses_oc_when_kubectl_missing(smoke_tree):
    script = STUB_KC_TEMPLATE.format(health_exit=0, search_exit=0, default_exit=0, trace_exit=0)
    write_stub(smoke_tree / "bin" / "oc", script)
    sysbin = _clean_sysbin(smoke_tree)
    r = _run_smoke(smoke_tree, ("PATH", f"{smoke_tree / 'bin'}:{sysbin}"))
    assert r.returncode == 0, r.stderr
    assert "Smoke query returned hits" in r.stdout


def test_smoke_clean_skip_on_empty_collection(smoke_tree):
    # Exit 3 from python container indicates empty collection -> skip
    _setup_stub(smoke_tree, health_exit=0, search_exit=3)
    r = _run_smoke(smoke_tree)
    assert r.returncode == 0, r.stderr
    assert "SKIP: nothing ingested yet" in r.stdout
    assert "INFRASTRUCTURE READY (Corpus not yet ingested)" in r.stdout


def test_smoke_fails_on_search_error(smoke_tree):
    _setup_stub(smoke_tree, health_exit=0, search_exit=1)
    r = _run_smoke(smoke_tree)
    assert r.returncode == 1
    assert "search request failed" in r.stderr


@pytest.mark.parametrize(("status", "body"), [
    (503, {"status": "degraded", "embed": False}),
    # Ready on the word search alone, which a wrong port of the embedding endpoint gives too.
    (200, {"status": "ok", "embed": False}),
    # Ready on the fused order alone: a wrong rerank address gives that too.
    (200, {"status": "ok", "embed": True, "rerank": False}),
], ids=["degraded", "ready-without-the-embedder", "ready-without-the-reranker"])
def test_smoke_fails_on_degraded_healthz(smoke_tree, status, body):
    # The probe itself runs, against a client that gives this reply.
    (smoke_tree / "pod").mkdir()
    (smoke_tree / "pod" / "httpx2.py").write_text(
        "from types import SimpleNamespace\n"
        f"def get(*_, **__): return SimpleNamespace(status_code={status}, json=lambda: {body})\n")
    for name in ("kubectl", "oc"):
        write_stub(smoke_tree / "bin" / name,
                   f"#!/bin/sh\nPYTHONPATH={smoke_tree / 'pod'} exec {sys.executable} -\n")
    r = _run_smoke(smoke_tree)
    assert r.returncode == 1
    assert f"healthz status={status}" in r.stderr
    assert "FAIL: /healthz probe did not report ok" in r.stderr


def test_smoke_kc_env_override_respected(smoke_tree):
    script = STUB_KC_TEMPLATE.format(health_exit=0, search_exit=0, default_exit=0, trace_exit=0)
    p = write_stub(smoke_tree / "bin" / "custom-kc", script)
    r = _run_smoke(smoke_tree, ("KC", str(p)))
    assert r.returncode == 0, r.stderr
    assert "Smoke query returned hits" in r.stdout


def test_smoke_tracing_off_sentinel_skips_trace_check(smoke_tree):
    _setup_stub(smoke_tree, health_exit=0, search_exit=0)
    r = _run_smoke(smoke_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"))
    assert r.returncode == 0, r.stderr
    assert "Tracing:       OFF (disabled)" in r.stdout


def test_smoke_tracing_query_url_reaches_pod(smoke_tree):
    # Prove the configured query URL is what the trace poll passes to the pod.
    url_log = smoke_tree / "trace-url.log"
    script = f"""#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        *obs-ui*) echo "$arg" > {url_log}; exit 0 ;;
    esac
done
while read -r _line; do :; done
exit 0
"""
    for name in ("kubectl", "oc"):
        write_stub(smoke_tree / "bin" / name, script)
    r = _run_smoke(smoke_tree, ("TRACE_QUERY_URL", "http://obs-ui:5080"))
    assert r.returncode == 0, r.stderr
    assert "obs-ui:5080" in url_log.read_text()


def test_smoke_empty_collection_reports_tracing_not_checked(smoke_tree):
    _setup_stub(smoke_tree, health_exit=0, search_exit=3)
    r = _run_smoke(smoke_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otelcol:4318"))
    assert r.returncode == 0, r.stderr
    assert "Tracing:       SKIPPED (nothing ingested — no request traced yet)" in r.stdout


# The stub kubectl runs the real scripts/trace_arrival.py (shipped in the agent image)
# against a loopback fake, so query, auth and exit mapping are real.
import base64
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.helpers_airgap import REPO, FakeHttpServer

OO_USER, OO_PASSWORD = "ops@example.invalid", "p:ss w0rd/+="
OO_BASIC = "Basic " + base64.b64encode(f"{OO_USER}:{OO_PASSWORD}".encode()).decode()


def _stub_running_trace_module(tmp_path):
    script = f"""#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        /app/scripts/trace_arrival.py)
            while [ "$1" != "$arg" ]; do shift; done
            shift
            exec {sys.executable} {REPO / 'scripts' / 'trace_arrival.py'} "$@"
            ;;
    esac
done
while read -r _line; do :; done
exit 0
"""
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, script)


def _oo_server(present=True):
    def respond(request):
        if request["headers"].get("authorization") != OO_BASIC:
            return 401, {}
        return 200, {"hits": [{"trace_id": "t"}] if present else []}
    return FakeHttpServer(respond)


def _oo_env(server, **extra):
    env = {"TRACE_QUERY_URL": server.url, "TRACE_QUERY_USER": OO_USER,
           "TRACE_QUERY_PASSWORD": OO_PASSWORD, "TRACE_TIMEOUT": "1", **extra}
    return list(env.items())


def test_smoke_openobserve_arrival_found(smoke_tree):
    _stub_running_trace_module(smoke_tree)
    server = _oo_server()
    try:
        r = _run_smoke(smoke_tree, *_oo_env(server))
    finally:
        server.close()
    assert r.returncode == 0, r.stderr
    assert "Tracing:       OK (recent v1.search span in OpenObserve)" in r.stdout
    request = server.requests[0]
    assert (request["method"], request["path"], request["query"]) == (
        "POST", "/api/default/_search", {"type": ["traces"]})
    assert request["body"]["query"]["sql"] == (
        "SELECT trace_id FROM \"default\" WHERE operation_name = 'v1.search'"
        " AND service_name = 'rosetta-agent'")
    assert OO_PASSWORD not in r.stdout + r.stderr


def test_smoke_openobserve_arrival_not_found_fails_closed(smoke_tree):
    _stub_running_trace_module(smoke_tree)
    server = _oo_server(present=False)
    try:
        r = _run_smoke(smoke_tree, *_oo_env(server))
    finally:
        server.close()
    assert r.returncode == 1
    assert "no v1.search span landed in OpenObserve within 1s" in r.stderr
    assert "Tracing:       OK" not in r.stdout


def test_smoke_openobserve_auth_failure_is_fixed_message(smoke_tree):
    _stub_running_trace_module(smoke_tree)
    server = _oo_server()
    try:
        r = _run_smoke(smoke_tree, *_oo_env(server, TRACE_QUERY_PASSWORD="wrong-secret"))
    finally:
        server.close()
    assert r.returncode == 1
    assert "trace backend refused the credentials" in r.stderr
    assert "wrong-secret" not in r.stdout + r.stderr and OO_PASSWORD not in r.stdout + r.stderr
    assert len(server.requests) == 1  # no retry loop on a refusal


@pytest.mark.parametrize("env, message", [
    ([("TRACE_QUERY_URL", "")], "tracing is enabled: TRACE_QUERY_URL is required"),
    ([("TRACE_QUERY_USER", "")], "tracing is enabled: TRACE_QUERY_USER and TRACE_QUERY_PASSWORD are required"),
    ([("TRACE_QUERY_PASSWORD", "")], "tracing is enabled: TRACE_QUERY_USER and TRACE_QUERY_PASSWORD are required"),
])
def test_smoke_trace_misconfiguration_fails_closed(smoke_tree, env, message):
    # Smoke's own refusal is reachable with an external collector: on the bundled
    # path an empty value is treated as unset (the task runner exports empty
    # operator keys) and defaulted from OpenObserve's Secret.
    _setup_stub(smoke_tree)
    r = _run_smoke(smoke_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.platform:4318"), *env)
    assert r.returncode == 1
    assert f"FAIL: {message}" in r.stderr


def test_smoke_off_sentinel_needs_no_trace_settings(smoke_tree):
    _setup_stub(smoke_tree)
    r = _run_smoke(smoke_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"), ("TRACE_QUERY_URL", ""))
    assert r.returncode == 0, r.stderr


def test_smoke_dryrun_names_the_trace_check(smoke_tree):
    r = _run_smoke(smoke_tree, ("AIRGAP_DRYRUN", "1"))
    assert "/app/scripts/trace_arrival.py --url http://o2:5080" in r.stdout


def test_smoke_refuses_a_retired_key_before_any_cluster_call(smoke_tree):
    # smoke reads airgap.env too, so a retired key must not pass here either.
    _setup_stub(smoke_tree)
    r = _run_smoke(smoke_tree, ("JAEGER_QUERY_URL", "sentinel-jaeger-query-url"))
    assert r.returncode != 0
    assert "JAEGER_QUERY_URL (retired in d7765dc)" in r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    assert "exec" not in r.stdout


# The health step's in-pod script, run for real against one loopback address per Qdrant pod.
IN_POD = """
import os, socket, sys, types
health = types.SimpleNamespace(status_code=200, json=lambda: {"status": "ok", "representation": os.environ["SERVED"]})
sys.modules["httpx2"] = types.SimpleNamespace(get=lambda *a, **k: health)
def getaddrinfo(host, port, *args, real=socket.getaddrinfo, **kwargs):
    if host != "qdrant-headless":
        return real(host, port, *args, **kwargs)
    return [(2, 1, 6, "", (address, port)) for address in ("127.0.0.2", "127.0.0.3")]
socket.getaddrinfo = getaddrinfo
"""


@pytest.mark.parametrize(("answers", "served", "code"), [
    ({"127.0.0.2": 401, "127.0.0.3": 401}, "compatible", 0),
    ({"127.0.0.2": 401, "127.0.0.3": 200}, "compatible", 1),  # the Service could have picked the other pod
    ({}, "empty", 1),  # nobody answered: nothing is proved
    # Before the first publish the agent is ready and refuses every search: a skip that names the next step.
    ({"127.0.0.2": 401, "127.0.0.3": 401}, "empty", 0),
], ids=["all-refuse", "one-open", "none-answers", "nothing-published"])
def test_smoke_asks_every_qdrant_pod_without_a_key(smoke_tree, answers, served, code):
    port, servers = 0, []
    for address, status in answers.items():
        class Handler(BaseHTTPRequestHandler):
            reply = status

            def do_GET(self):
                self.send_response(self.reply if "api-key" not in self.headers else 403)
                self.end_headers()

            def log_message(self, *_args):
                pass

        servers.append(ThreadingHTTPServer((address, port), Handler))
        port = servers[-1].server_port
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
    (smoke_tree / "in_pod.py").write_text(IN_POD)
    for name in ("kubectl", "oc"):
        write_stub(smoke_tree / "bin" / name, f"""#!/bin/sh
content=$(cat)
case "$content" in
    *healthz*) {{ cat {smoke_tree}/in_pod.py; printf '%s\\n' "$content"; }} |
        SERVED={served} QDRANT_URL=http://qdrant:{port or 9} exec {sys.executable} - ;;
    *) exit {int(served == "empty")} ;;
esac
""")
    try:
        r = _run_smoke(smoke_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"))
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert r.returncode == code, r.stderr
    assert ("FAIL: E_QDRANT_OPEN: " in r.stderr) == (code == 1)
    assert ("refused by 2 of 2 pods" in r.stdout) == (code == 0)
    assert ("SKIP: nothing ingested yet" in r.stdout) == (served == "empty" and code == 0)
    assert ("ACCEPTANCE CRITERIA PASSED" in r.stdout) == (served != "empty" and code == 0)
