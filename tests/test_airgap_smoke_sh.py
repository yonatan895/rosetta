"""scripts/airgap/smoke.sh fail-close and operability tests.

Hermetic: dry-run preview, empty-collection skip (exit 3), search success and
failure, degraded /healthz, a Qdrant pod that answers without a key, oc and KC selection, and trace arrival.
"""

import base64
import contextlib
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    REPO,
    FakeHttpServer,
    make_bin_tree,
    run_sh,
    system_path,
    write_stub,
)

# The agent's pod: the health probe and the search come on stdin, the trace poll by its path. The real
# scripts/trace_arrival.py (shipped in the agent image) runs, so query, auth and exit mapping are real.
POD = rf"""#!/bin/sh
case "$*" in
    *' get pods '*) echo pod/rag-agent-1; exit 0 ;;
    *' deploy/rag-openwebui '*' date +%s') date +%s; exit 0 ;;
    *' date +%s') echo $(($(date +%s) + ${{AHEAD:-0}})); exit 0 ;;
    *' /app/scripts/trace_arrival.py '*)
        while [ "$1" != /app/scripts/trace_arrival.py ]; do shift; done
        shift
        exec {sys.executable} {REPO / 'scripts/trace_arrival.py'} "$@" ;;
esac
case "$(cat)" in
    *healthz*) exit 0 ;;
    *search*) exit "${{SEARCH:-0}}" ;;
esac
exit 64
"""


@pytest.fixture
def smoke_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "smoke.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, POD)
    return tmp_path


TRACED = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otelcol:4318", "TRACE_QUERY_URL": "http://o2:5080", "TRACE_QUERY_USER": "ops@example.invalid",
          "TRACE_QUERY_PASSWORD": "stub-secret", "TRACE_TIMEOUT": "0"}


def _run_smoke(tree, **env):
    """It passes as it is, so whatever a test changes is what makes it fail."""
    return run_sh(tree / "scripts" / "airgap" / "smoke.sh", {
        "PATH": system_path(tree / 'bin'), "NAMESPACE": "test-ns", "QUERY": "IEA500I test", "OTEL_EXPORTER_OTLP_ENDPOINT": "off", **env}, tree)


def test_smoke_dryrun_succeeds(smoke_tree):
    r = _run_smoke(smoke_tree, AIRGAP_DRYRUN="1", **TRACED)
    assert r.returncode == 0, r.stderr
    assert "[dryrun]" in r.stdout
    assert "healthz" in r.stdout
    assert "IEA500I test" in r.stdout
    assert "/app/scripts/trace_arrival.py --url http://o2:5080" in r.stdout


def _host_tools(tree):
    """The system's tool directories, without the cluster clients that a host may keep there."""
    for number, directory in enumerate(system_path().split(os.pathsep)):
        if any((Path(directory) / name).exists() for name in ("kubectl", "oc")):
            links = tree / f"tools-{number}"
            links.mkdir()
            for item in Path(directory).iterdir():
                if item.name not in ("kubectl", "oc"):
                    (links / item.name).symlink_to(item)
            directory = str(links)
        yield directory


def test_smoke_uses_oc_when_kubectl_missing(smoke_tree):
    """With tracing off, so no trace is looked for and no setting of a trace backend is needed."""
    (smoke_tree / "bin" / "kubectl").unlink()
    r = _run_smoke(smoke_tree, PATH=os.pathsep.join([str(smoke_tree / "bin"), *_host_tools(smoke_tree)]))
    assert r.returncode == 0, r.stderr
    assert "Smoke query returned hits" in r.stdout
    assert "Tracing:       OFF (disabled)" in r.stdout


def test_smoke_clean_skip_on_empty_collection(smoke_tree):
    # Exit 3 from python container indicates empty collection -> skip
    r = _run_smoke(smoke_tree, SEARCH="3", **TRACED)
    assert r.returncode == 0, r.stderr
    assert "SKIP: nothing ingested yet" in r.stdout
    assert "INFRASTRUCTURE READY (Corpus not yet ingested)" in r.stdout
    assert "Tracing:       SKIPPED (nothing ingested — no request traced yet)" in r.stdout


def test_the_clocks_are_compared_only_while_rights_rest_on_them(smoke_tree):
    for ahead, limited, refused in (("-40", "", False), ("10", "manual-access.yaml", False), ("-40", "manual-access.yaml", True)):
        r = _run_smoke(smoke_tree, AHEAD=ahead, MANUAL_ACCESS_FILE=limited)
        assert ((r.returncode != 0), "E_CLOCKS: the clocks of Open WebUI and of pod/rag-agent-1" in r.stderr) == (refused, refused), r.stderr


def test_smoke_fails_on_search_error(smoke_tree):
    r = _run_smoke(smoke_tree, SEARCH="1")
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


OO_USER, OO_PASSWORD = "ops@example.invalid", "p:ss w0rd/+="
OO_BASIC = "Basic " + base64.b64encode(f"{OO_USER}:{OO_PASSWORD}".encode()).decode()


def _smoke_against_openobserve(tree, *, present=True, **env):
    """The result, and every request that OpenObserve got."""
    def respond(request):
        if request["headers"].get("authorization") != OO_BASIC:
            return 401, {}
        return 200, {"hits": [{"trace_id": "t"}] if present else []}
    with contextlib.closing(FakeHttpServer(respond)) as server:
        r = _run_smoke(tree, **{**TRACED, "OTEL_EXPORTER_OTLP_ENDPOINT": "", "TRACE_QUERY_URL": server.url, "TRACE_QUERY_USER": OO_USER,
                                "TRACE_QUERY_PASSWORD": OO_PASSWORD, **env})
        return r, server.requests


def test_smoke_openobserve_arrival_found(smoke_tree):
    """Through the client that KC names, not one of the PATH."""
    client = write_stub(smoke_tree / "custom-kc", POD)
    for name in ("kubectl", "oc"):
        write_stub(smoke_tree / "bin" / name, "#!/bin/sh\nexit 99\n")
    r, requests = _smoke_against_openobserve(smoke_tree, KC=str(client))
    assert r.returncode == 0, r.stderr
    assert "Tracing:       OK (recent v1.search span in OpenObserve)" in r.stdout
    [request] = requests
    assert (request["method"], request["path"], request["query"]) == (
        "POST", "/api/default/_search", {"type": ["traces"]})
    assert request["body"]["query"]["sql"] == (
        "SELECT trace_id FROM \"default\" WHERE operation_name = 'v1.search'"
        " AND service_name = 'rosetta-agent'")
    assert OO_PASSWORD not in r.stdout + r.stderr


def test_smoke_openobserve_arrival_not_found_fails_closed(smoke_tree):
    r, requests = _smoke_against_openobserve(smoke_tree, present=False)
    assert r.returncode == 1
    assert "no v1.search span landed in OpenObserve within 0s" in r.stderr
    assert "Tracing:       OK" not in r.stdout
    assert len(requests) == 1  # TRACE_TIMEOUT ends the poll, not its own 60 seconds


def test_smoke_openobserve_auth_failure_is_fixed_message(smoke_tree):
    r, requests = _smoke_against_openobserve(smoke_tree, TRACE_QUERY_PASSWORD="wrong-secret", TRACE_TIMEOUT="60")
    assert r.returncode == 1
    assert "trace backend refused the credentials" in r.stderr
    assert "wrong-secret" not in r.stdout + r.stderr and OO_PASSWORD not in r.stdout + r.stderr
    assert len(requests) == 1  # no retry loop on a refusal


@pytest.mark.parametrize("env, message", [
    pytest.param({"TRACE_QUERY_URL": ""}, "TRACE_QUERY_URL is required", id="no-url"),
    pytest.param({"TRACE_QUERY_USER": ""}, "TRACE_QUERY_USER and TRACE_QUERY_PASSWORD are required", id="no-user"),
    pytest.param({"TRACE_QUERY_PASSWORD": ""}, "TRACE_QUERY_USER and TRACE_QUERY_PASSWORD are required", id="no-password"),
])
def test_smoke_trace_misconfiguration_fails_closed(smoke_tree, env, message):
    # Smoke's own refusal is reachable with an external collector: on the bundled
    # path an empty value is treated as unset (the task runner exports empty
    # operator keys) and defaulted from OpenObserve's Secret.
    r = _run_smoke(smoke_tree, **{**TRACED, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.platform:4318", **env})
    assert r.returncode == 1
    assert f"FAIL: tracing is enabled: {message}" in r.stderr


def test_smoke_refuses_a_retired_key_before_any_cluster_call(smoke_tree):
    # smoke reads airgap.env too, so a retired key must not pass here either.
    r = _run_smoke(smoke_tree, JAEGER_QUERY_URL="sentinel-jaeger-query-url")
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
        r = _run_smoke(smoke_tree)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert r.returncode == code, r.stderr
    assert ("FAIL: E_QDRANT_OPEN: " in r.stderr) == (code == 1)
    assert ("refused by 2 of 2 pods" in r.stdout) == (code == 0)
    assert ("SKIP: nothing ingested yet" in r.stdout) == (served == "empty" and code == 0)
    assert ("ACCEPTANCE CRITERIA PASSED" in r.stdout) == (served != "empty" and code == 0)
