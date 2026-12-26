"""scripts/run_local_gateway.sh (local-dev only): what it renders, what it refuses, and which networks and
containers it owns.

Hermetic: dummy sk-test-* keys, a container runtime and a curl made of files, loopback HTTP servers; no
daemon, external network, GPU, gateway or model service.
"""

from __future__ import annotations

import http.server
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest
import yaml

from tests.helpers_airgap import write_stub

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_local_gateway.sh"
HOOKS = SCRIPT.parent / "gateway"

KEYS = {"GATEWAY_MASTER_KEY": "sk-test-master", "GATEWAY_LLM_KEY": "sk-test-llm",
        "GATEWAY_EMBED_KEY": "sk-test-embed", "GATEWAY_RERANK_KEY": "sk-test-rerank"}
# No setting of the caller's shell and no OpenObserve credential of this host reaches a run.
ENV = {key: value for key, value in os.environ.items()
       if not key.startswith(("GATEWAY_", "PG_", "LITELLM_", "LOCAL_", "O2_")) and not key.lower().endswith("_proxy")}
ENV |= {**KEYS, "O2_ENV_FILE": "/nonexistent", "XDG_STATE_HOME": "/state"}


def _rendered(root: Path, **env: str) -> dict[str, str]:
    """The files of one render by name; "env" is the handoff that the local stack sources."""
    handoff = root / "gateway.env"
    proc = subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, check=False,
                          env={**ENV, "GATEWAY_DRYRUN": "1", "GATEWAY_ENV_FILE": str(handoff), "TMPDIR": str(root), **env})
    assert proc.returncode == 0, proc.stderr
    assert handoff.stat().st_mode & 0o777 == 0o600
    directory = Path(proc.stdout.splitlines()[-1])
    return {"env": handoff.read_text(), **{path.name: path.read_text() for path in directory.iterdir()}}


def _exports(files: dict[str, str]) -> list[str]:
    return [line.removeprefix("export ") for line in files["env"].splitlines() if not line.startswith("#")]


@pytest.fixture(scope="module")
def default(tmp_path_factory) -> dict[str, str]:
    return _rendered(tmp_path_factory.mktemp("default"))


HOST = "http://host.docker.internal"
GEMMA, EMBED, RERANK = "google/gemma-4-E4B-it-qat-mobile-ct", "Qwen/Qwen3-Embedding-0.6B", "BAAI/bge-reranker-v2-m3"


def _leg(name: str, provider: str, url: str, **more) -> dict:
    return {"model_name": name, "litellm_params": {"model": f"{provider}/{name}", "api_base": url, "api_key": "dummy", **more}}


def _route(path: str, target: str) -> dict:
    return {"path": path, "target": target, "methods": ["POST"]}


def test_the_default_render_routes_every_leg_and_hands_over_its_own_key(default):
    assert yaml.safe_load(default["config.yaml"]) == {
        # reasoning_effort must reach vLLM (the agent's control); native /rerank needs the hosted_vllm provider.
        "model_list": [_leg(GEMMA, "strict_openai", f"{HOST}:8000/v1", allowed_openai_params=["reasoning_effort"]),
                       _leg(EMBED, "openai", f"{HOST}:8001/v1"), _leg(RERANK, "hosted_vllm", f"{HOST}:8002/v1")],
        # LiteLLM has no /v1/score of its own.
        "general_settings": {"master_key": "sk-test-master", "pass_through_endpoints": [
            _route("/tokenize", f"{HOST}:8000/tokenize"), _route("/v1/score", f"{HOST}:8002/v1/score")]},
        # No content and no key metadata in any callback; the finish guard is always installed.
        "litellm_settings": {
            "turn_off_message_logging": True, "redact_user_api_key_info": True, "callbacks": ["scoped_passthrough.guard"],
            "custom_provider_map": [{"provider": "strict_openai", "custom_handler": "strict_finish.strict_openai"}]},
    }
    for name in ("strict_finish.py", "scoped_passthrough.py", "trace_privacy.py"):
        assert default[name] == (HOOKS / name).read_text()
    # --detailed_debug logs full request bodies, so it is off. The log is not in /tmp, which is RAM on the host.
    assert default["gateway.args"].splitlines() == [
        "--config /app/gateway/config.yaml", "log /state/mainframe-rag/local-litellm-gateway.log"]
    # The master key never leaves the process.
    assert _exports(default) == [
        "LLM_BASE_URL=http://localhost:4000/v1", f"LLM_MODEL_REASONING={GEMMA}", "LLM_API_KEY=sk-test-llm",
        "EMBED_BASE_URL=http://localhost:4000/v1", f"EMBED_MODEL={EMBED}", "EMBED_API_KEY=sk-test-embed",
        f"EMBED_MODEL_REVISION=local:{EMBED}", "RERANK_ENABLED=true", "RERANK_BASE_URL=http://localhost:4000/v1",
        f"RERANK_MODEL={RERANK}", "RERANK_API_KEY=sk-test-rerank"]


@pytest.mark.parametrize("settings", [
    dict.fromkeys(("GATEWAY_REASONING", "GATEWAY_TOKENIZE", "GATEWAY_SHAPE", "GATEWAY_DEBUG", "GATEWAY_EMBED_MODEL_REVISION"), ""),
    {"GATEWAY_REASONING": "on", "GATEWAY_TOKENIZE": "on", "GATEWAY_SHAPE": "local", "GATEWAY_DEBUG": "0"},
], ids=["empty", "spelled-out"])
def test_an_empty_or_spelled_out_default_changes_nothing(tmp_path, default, settings):
    assert _rendered(tmp_path, **settings) == default


@pytest.mark.parametrize(("settings", "allow_list"), [
    ({"GATEWAY_TOKENIZE": "off"}, True), ({"GATEWAY_SHAPE": "site"}, False),
    ({"GATEWAY_SHAPE": "site", "GATEWAY_TOKENIZE": "off"}, False)], ids=["tokenize-off", "site", "both"])
def test_the_platform_shapes_drop_exactly_the_tokenize_route_and_the_argument_allow_list(tmp_path, default, settings, allow_list):
    expected = yaml.safe_load(default["config.yaml"])
    del expected["general_settings"]["pass_through_endpoints"][0]
    if not allow_list:
        del expected["model_list"][0]["litellm_params"]["allowed_openai_params"]
    assert yaml.safe_load(_rendered(tmp_path, **settings)["config.yaml"]) == expected


@pytest.mark.parametrize("path", ["/v1/", ""])
def test_an_overridden_backend_reaches_every_route_of_its_leg(tmp_path, path):
    files = _rendered(tmp_path, GATEWAY_REASONING_URL=f"http://gpu:8000{path}", GATEWAY_RERANK_URL=f"http://gpu-box:8002{path}",
                      GATEWAY_OTEL_ENDPOINT=f"{HOST}:4318", GATEWAY_LOG="/logs/gw.log", GATEWAY_DEBUG="1")
    config = yaml.safe_load(files["config.yaml"])
    assert [leg["litellm_params"]["api_base"] for leg in config["model_list"]] == [
        f"http://gpu:8000{path}", f"{HOST}:8001/v1", f"http://gpu-box:8002{path}"]
    assert config["general_settings"]["pass_through_endpoints"] == [
        _route("/tokenize", "http://gpu:8000/tokenize"), _route("/v1/score", "http://gpu-box:8002/v1/score")]
    # An endpoint brings the exporter with the allowlist, never the bare "otel" callback.
    assert config["litellm_settings"]["callbacks"] == ["scoped_passthrough.guard", "trace_privacy.otel"]
    assert files["gateway.args"].splitlines() == ["--config /app/gateway/config.yaml --detailed_debug", "log /logs/gw.log"]


def test_render_generates_keys_when_unset(tmp_path):
    files = _rendered(tmp_path, **dict.fromkeys(KEYS, ""))
    keys = re.findall(r"sk-[\w-]+", files["config.yaml"] + files["env"])
    assert len(set(keys)) == 4 and all(re.fullmatch("sk-local-[0-9a-f]{32}", key) for key in keys), keys


# The retrieval-only gateway: embed and rerank legs, no reasoning leg.
RETRIEVAL_ONLY = {"GATEWAY_REASONING": "off", "GATEWAY_EMBED_MODEL": "Qwen/Qwen3-Embedding-8B",
                  "GATEWAY_RERANK_MODEL": "Qwen/Qwen3-Reranker-8B", "GATEWAY_RERANK_URL": "http://172.17.0.1:8000/v1",
                  "GATEWAY_EMBED_URL": "http://172.17.0.1:8001/v1"}


def test_reasoning_off_renders_embed_and_rerank_routes_only(tmp_path):
    files = _rendered(tmp_path, **RETRIEVAL_ONLY, GATEWAY_EMBED_MODEL_REVISION="1d8ad4ca9b3d")
    config = yaml.safe_load(files["config.yaml"])
    assert config["model_list"] == [_leg("Qwen/Qwen3-Embedding-8B", "openai", "http://172.17.0.1:8001/v1"),
                                    _leg("Qwen/Qwen3-Reranker-8B", "hosted_vllm", "http://172.17.0.1:8000/v1")]
    assert config["general_settings"]["pass_through_endpoints"] == [_route("/v1/score", "http://172.17.0.1:8000/v1/score")]
    assert _exports(files) == [
        "EMBED_BASE_URL=http://localhost:4000/v1", "EMBED_MODEL=Qwen/Qwen3-Embedding-8B", "EMBED_API_KEY=sk-test-embed",
        "EMBED_MODEL_REVISION=1d8ad4ca9b3d", "RERANK_ENABLED=true", "RERANK_BASE_URL=http://localhost:4000/v1",
        "RERANK_MODEL=Qwen/Qwen3-Reranker-8B", "RERANK_API_KEY=sk-test-rerank"]


def test_gateway_revision_reaches_stack_ingest_and_serving(tmp_path):
    """The real local stack up to its serving process, which records its environment and ends."""
    # An opaque revision is never executed, and one exported before does not win over it.
    revision = " rev:tag | 'quoted' \"$HOME\" $(touch \"$CANARY\") `touch \"$CANARY\"`\nnext \tend\n"
    scripts, bindir, corpus = tmp_path / "checkout/scripts", tmp_path / "bin", tmp_path / "corpus"
    for directory in (scripts, bindir, corpus):
        directory.mkdir(parents=True)
    for name in ("run_local_gateway.sh", "run_local_stack.sh", "local_lane_budget.sh"):
        shutil.copyfile(REPO / "scripts" / name, scripts / name)
    shutil.copytree(HOOKS, scripts / "gateway")
    credentials = tmp_path / "o2.env"
    credentials.write_text("ZO_ROOT_USER_EMAIL=r@x.invalid\nZO_ROOT_USER_PASSWORD=fixture\nO2_BASIC_AUTH=Zm9v\n")
    credentials.chmod(0o600)
    write_stub(bindir / "docker", "#!/bin/sh\nexit 99\n")
    write_stub(bindir / "curl", '#!/bin/sh\ncase "$*" in */healthz*) printf 503 ;; *) printf 200 ;; esac\n')
    # The stack polls once a second.
    write_stub(bindir / "sleep", f"#!/bin/sh\nexec {shutil.which('sleep')} .2\n")
    write_stub(bindir / "consumer", f"#!{sys.executable}\n" + """import json, os, sys
with open(os.environ["CONSUMER_LOG"], "a") as output:
    print(json.dumps([sys.argv[1:3], *map(os.environ.get, ("EMBED_MODEL_REVISION", "EMBED_MODEL", "DENSE_DIM"))]), file=output)
sys.exit(23 if sys.argv[2] == "uvicorn" else 0)
""")
    log = tmp_path / "consumers.jsonl"
    result = subprocess.run(["sh", str(scripts / "run_local_stack.sh")], capture_output=True, text=True, check=False, timeout=15, env={
        **ENV, "PATH": f"{bindir}:{os.environ['PATH']}", "PY": str(bindir / "consumer"), "CONSUMER_LOG": str(log),
        "LOCAL_STACK_DRYRUN": "0", "GATEWAY_DRYRUN": "1", "GATEWAY_ENV_FILE": str(tmp_path / "gateway.env"),
        "LOCAL_STACK_LOG_DIR": str(tmp_path), "CORPUS_DIR": str(corpus), "O2_ENV_FILE": str(credentials),
        "GATEWAY_EMBED_MODEL": "Qwen/Qwen3-Embedding-8B", "GATEWAY_EMBED_MODEL_REVISION": revision,
        "EMBED_MODEL_REVISION": "stale-preexported-revision", "DENSE_DIM": "4096",
        "CANARY": str(tmp_path / "executed"), "FORCE_START": "1", "TMPDIR": str(tmp_path)})
    assert result.returncode == 1 and "agent exited early" in result.stderr, result.stderr
    consumers = [json.loads(line) for line in log.read_text().splitlines()]
    assert [consumer for consumer in consumers if consumer[0][0] == "-m"] == [
        [["-m", role], revision, "Qwen/Qwen3-Embedding-8B", "4096"] for role in ("rosetta.ingest.run_ingest", "uvicorn")]
    assert not (tmp_path / "executed").exists()
    assert not (tmp_path / "gateway.env").exists(), "stack cleanup owns the private handoff"


def test_trace_export_keeps_only_allowlisted_attributes(monkeypatch):
    # Content, key metadata, exception text, events and status descriptions never reach
    # the exporter; model, operation, usage and status do; unknown attributes drop.
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExportResult
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import SpanContext, Status, StatusCode, TraceFlags

    # Only the LiteLLM logger is stubbed (the pinned image provides it); the OTel SDK is real.
    captured = {}
    logger = types.ModuleType("litellm.integrations.opentelemetry")
    logger.OpenTelemetryConfig = lambda **kwargs: captured.update(kwargs)
    logger.OpenTelemetry = lambda config: config
    for name in ("litellm", "litellm.integrations"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, logger.__name__, logger)
    spec = importlib.util.spec_from_file_location("trace_privacy_under_test", HOOKS / "trace_privacy.py")
    privacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(privacy)
    assert captured["capture_message_content"] == "NO_CONTENT"
    canary = "CANARY-manual-excerpt-and-key-material"
    leaky = dict.fromkeys((
        "gen_ai.input.messages", "gen_ai.output.messages", "llm.strict_openai.messages", "llm.None.input",
        "metadata.user_api_key_hash", "metadata.user_api_key_alias", "hidden_params", "response.token_id",
        "response.key_name", "exception", "error.message", "some.future.attribute"), canary)
    safe = {"gen_ai.request.model": "Qwen/Qwen3-Embedding-0.6B", "llm.request.type": "embedding",
            "gen_ai.usage.input_tokens": 3, "http.response.status_code": 200, "error.type": "Timeout"}
    span = ReadableSpan(
        name="litellm_request", attributes={**leaky, **safe},
        context=SpanContext(trace_id=0x1, span_id=0x2, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED)),
        events=(Event("gen_ai.content.prompt", {"gen_ai.prompt": canary}),),
        status=Status(StatusCode.ERROR, canary), start_time=1, end_time=2,
    )
    sink = InMemorySpanExporter()
    exporter = privacy.AllowlistExporter(sink)
    assert exporter.export([span]) is SpanExportResult.SUCCESS and exporter.force_flush()
    (out,) = sink.get_finished_spans()
    assert dict(out.attributes) == safe
    assert out.events == () and out.links == ()
    assert out.status.status_code is StatusCode.ERROR and not out.status.description
    assert out.name == "litellm_request" and (out.start_time, out.end_time) == (1, 2)
    assert canary not in repr(out.to_json())
    exporter.shutdown()


IMAGE = "example.invalid/gateway@sha256:" + "a" * 64
NETWORK = "rag-owned-model-net"
BRIDGE = {"bridge": "b" * 64 + " bridge"}
OTHER_ID = "d" * 64
OWNER = "rag-" + "a" * 16
SUBNETS = re.search(r'^GATEWAY_NETWORK_SUBNETS="(.*)"$', SCRIPT.read_text(), re.MULTILINE)[1].split()
LIMITS = {"GATEWAY_MEMORY_MIB": "2048", "PG_MEMORY_MIB": "512", "GATEWAY_LOG_MAX_BYTES": "256",
          "GATEWAY_DOCKER_LOG_MAX_BYTES": "8388608", "GATEWAY_DOCKER_LOG_FILES": "2"}

# networks/NAME holds "ID DRIVER SUBNET...", containers/ID holds "NAME NETWORK-ID OWNER".
RUNTIME = r'''#!/bin/sh
cd "$FAKE_ROOT" || exit 97
{ printf '%s\037' "$@"; printf '\036'; } >> calls
network() {
    for net in networks/*; do
        read -r net_id net_driver net_subnets < "$net"
        case "$1" in "$net_id" | "${net#networks/}") return 0 ;; esac
    done
    return 1
}
container() {
    for box in containers/*; do
        [ -e "$box" ] || return 1
        read -r box_name box_network box_owner < "$box"
        case "$1" in "$box_name" | "${box#containers/}") return 0 ;; esac
    done
    return 1
}
next_id() {
    count=$(($(cat "$1.count" 2>/dev/null || echo 0) + 1))
    echo "$count" > "$1.count"
    id=$(printf %064x "$count")
}
case "$*" in
"image inspect "*) [ "$FAKE_SCENARIO" != missing-image ] ;;
"network inspect "*" --format {{.Id}} {{.Driver}}") network "$3" && echo "$net_id $net_driver" ;;
"network inspect "*" --format {{range .IPAM.Config}}{{.Subnet}} {{end}}") network "$3" && echo "$net_subnets" ;;
"network create "*)
    subnet=$FAKE_POOL
    if [ "$3" = --subnet ]; then
        subnet=$4
        case "$FAKE_REFUSES" in all | "$subnet") exit 1 ;; esac
        shift 2
    fi
    ! network "$3" || exit 1
    next_id network
    echo "$id bridge $subnet" > "networks/$3"
    [ "$FAKE_SCENARIO" != replaced-at-once ] || echo "$FAKE_OTHER_ID bridge" > "networks/$3"
    echo "$id" ;;
"network ls --no-trunc --filter id="*" --format {{.ID}}") ! network "${5#id=}" || echo "$net_id" ;;
"network rm "*)
    network "$3" && [ "$FAKE_SCENARIO" != rm-fails ] || exit 1
    [ "$FAKE_SCENARIO" != rm-fails-once ] || [ -e tried ] || { : > tried; exit 1; }
    # The runtime keeps a network that a container is on.
    ! cat containers/* 2>/dev/null | grep -q " $net_id " || exit 1
    rm "$net" ;;
"ps -a --format {{.Names}}") cat containers/* 2>/dev/null | cut -d' ' -f1 ;;
"ps -aq --no-trunc --filter label=io.rosetta.gateway-run="*) grep -l " ${5##*=}\$" containers/* 2>/dev/null | sed 's,.*/,,' ;;
"inspect "*' --format {{.Id}} {{index .Config.Labels "io.rosetta.gateway-run"}}') container "$2" && echo "${box#containers/} $box_owner" ;;
"rm -f "*) container "$3" && rm "$box" ;;
"exec "*" pg_isready -U litellm") container "$2" ;;
"run --rm --pull never --network "*" --add-host=host.docker.internal:host-gateway --entrypoint python $LITELLM_IMAGE -c "*)
    network "$6" && [ "$FAKE_SCENARIO" != network-down ] || exit 7
    shift 11
    program=$(printf '%s' "$1" | sed "s/timeout=5)/timeout=${FAKE_TIMEOUT:-5})/")
    shift
    exec "$FAKE_PYTHON" -c "$program" "$@" ;;
"run "*)
    for word; do
        case "$last" in --name) name=$word ;; --network) on=$word ;; --label) owner=${word#*=} ;; -v) mount=$word ;; esac
        last=$word
    done
    ! container "$name" && network "$on" || exit 1
    next_id container
    echo "$name $net_id $owner" > "containers/$id"
    case "$*" in *" -d "*) echo "$id"; exit 0 ;; esac
    cp "${mount%%:*}/config.yaml" served.yaml
    # The gateway ends by itself, and --rm removes it. One that takes a wrong key runs until it is removed.
    while [ -n "$FAKE_WRONG_KEY" ] && [ -e "containers/$id" ]; do sleep .02; done
    rm -f "containers/$id"
    if [ -n "$FAKE_LOG_BYTES" ]; then
        head -c "$FAKE_LOG_BYTES" /dev/zero | tr '\0' X
        head -c "$FAKE_LOG_BYTES" /dev/zero | tr '\0' Y >&2
    fi
    exit "${FAKE_EXIT:-0}" ;;
*) echo "unsupported by the fake runtime: $*" >&2; exit 97 ;;
esac
'''
CURL = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_ROOT/curl-calls"
until [ -z "$FAKE_WRONG_KEY" ] || [ -e "$FAKE_ROOT/served.yaml" ]; do sleep .02; done
case "$*" in *sk-local-wrong*) printf "${FAKE_WRONG_KEY:-401}" ;; *"-w "*) printf 200 ;; esac
"""
# The process number of the log's reader, to see that it has ended.
PYTHON = """#!/bin/sh
case "$*" in *log_capture.py*) echo $$ > "$FAKE_ROOT/capture-pid" ;; esac
exec "$FAKE_PYTHON" "$@"
"""


class _Backend(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        self.send_response(self.server.status)
        self.end_headers()
        self.wfile.write(b"backend body must not reach the failure line")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def backends():
    """Two healthy model servers and one that answers 503."""
    servers = [http.server.ThreadingHTTPServer(("127.0.0.2", 0), _Backend) for _ in range(3)]
    for server, status in zip(servers, (200, 200, 503), strict=True):
        server.status = status
        server.url = f"http://127.0.0.2:{server.server_port}/v1"
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}).start()
    yield servers
    for server in servers:
        server.shutdown()
        server.server_close()


class Lab:
    """The script's runs against a container runtime made of files."""

    def __init__(self, root: Path, backends) -> None:
        self.root = root
        for name in ("bin", "networks", "containers"):
            (root / name).mkdir()
        # The runtime that the caller chose is used for every operation, not the one on the PATH.
        for name, body in (("owned-docker", RUNTIME), ("docker", "#!/bin/sh\nexit 99\n"), ("curl", CURL), ("python3", PYTHON)):
            write_stub(root / "bin" / name, body)
        for name, line in BRIDGE.items():
            (root / "networks" / name).write_text(line + "\n")
        for server in backends:
            server.hits = []
        self.env = {
            **ENV, "GATEWAY_NAME": "rag-owned-gateway", "PG_NET": NETWORK, "GATEWAY_DOCKER_BIN": str(root / "bin/owned-docker"),
            "LITELLM_IMAGE": IMAGE, "GATEWAY_REASONING_URL": backends[0].url, "GATEWAY_EMBED_URL": backends[1].url,
            "GATEWAY_OTEL_ENDPOINT": "http://unused.invalid:4318", "GATEWAY_ENV_FILE": str(root / "gateway.env"),
            "GATEWAY_LOG": str(root / "gateway.log"), "TMPDIR": str(root), "PATH": f"{root}/bin:{os.environ['PATH']}",
            "FAKE_ROOT": str(root), "FAKE_PYTHON": sys.executable, "FAKE_OTHER_ID": OTHER_ID}

    def run(self, operation: str = "transport-probe", **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(SCRIPT), operation], env={**self.env, **env}, capture_output=True, text=True, timeout=15, check=False)

    def probed(self, **env: str) -> dict:
        result = self.run(**env)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def release(self, network: str, created: str = "1", **env: str) -> None:
        result = self.run("transport-release", GATEWAY_TRANSPORT_NETWORK_ID=network, GATEWAY_TRANSPORT_NETWORK_CREATED=created, **env)
        assert result.returncode == 0, result.stderr

    def calls(self, *start: str) -> list[list[str]]:
        """The arguments of each call of the runtime, or of those that begin with START."""
        path = self.root / "calls"
        calls = [call.split("\x1f")[:-1] for call in path.read_text().split("\x1e")[:-1]] if path.exists() else []
        return [call for call in calls if call[:len(start)] == list(start)]

    def requested(self) -> list[str | None]:
        """The subnet that each created network asked for; None is the runtime's own pool."""
        return [call[3] if "--subnet" in call else None for call in self.calls("network", "create")]

    def _state(self, kind: str) -> dict[str, str]:
        return {path.name: path.read_text().strip() for path in (self.root / kind).iterdir()}

    @property
    def networks(self) -> dict[str, str]:
        return self._state("networks")

    @property
    def containers(self) -> dict[str, str]:
        return self._state("containers")

    def has(self, network: str, subnets: str = "") -> None:
        """The network of the script is there already."""
        (self.root / "networks" / NETWORK).write_text(f"{network} bridge {subnets}\n")

    def left(self, container: str, network: str, owner: str) -> None:
        (self.root / "containers" / ("f" * 64)).write_text(f"{container} {network} {owner}\n")


@pytest.fixture
def lab(tmp_path, backends) -> Lab:
    return Lab(tmp_path, backends)


def _own(number: int) -> str:
    """The id of the script's first, second... network."""
    return f"{number:064x}"


def _option(call: list[str], name: str) -> list[str]:
    return [call[at + 1] for at, word in enumerate(call) if word == name]


BOUNDS = "gateway resource limits require complete positive bounded integers"
PINNED = "transport probe requires a pinned image and numeric IPv4 HTTP backend URLs"


@pytest.mark.parametrize(("operation", "settings", "said"), [
    ("serve", {"GATEWAY_MASTER_KEY": "sk-bad_$key!"}, "GATEWAY_MASTER_KEY must contain only alphanumerics"),
    ("serve", {"GATEWAY_RERANK_KEY": "sk-bad_$key!"}, "GATEWAY_RERANK_KEY must contain only alphanumerics"),
    ("serve", {"GATEWAY_REASONING_URL": "gpu-box:8002"}, "GATEWAY_REASONING_URL must begin with http:// or https://"),
    ("serve", {"GATEWAY_DEBUG": "yes"}, "GATEWAY_DEBUG must be 1/true or 0/false/empty"),
    ("serve", {"GATEWAY_TOKENIZE": "false"}, "GATEWAY_TOKENIZE must be on or off"),
    ("serve", {"GATEWAY_REASONING": "OFF"}, "GATEWAY_REASONING must be on or off"),
    ("serve", {"GATEWAY_SHAPE": "Site"}, "GATEWAY_SHAPE must be local or site"),
    ("serve", {**LIMITS, "PG_MEMORY_MIB": ""}, BOUNDS),
    ("serve", {**LIMITS, "GATEWAY_MEMORY_MIB": "1048577"}, BOUNDS),
    ("serve", {**LIMITS, "GATEWAY_LOG_MAX_BYTES": "67108865"}, BOUNDS),
    ("serve", {**LIMITS, "GATEWAY_DOCKER_LOG_FILES": "9"}, BOUNDS),
    ("serve", {**LIMITS, "GATEWAY_DOCKER_LOG_MAX_BYTES": "-1"}, BOUNDS),
    ("transport-probe", {"GATEWAY_REASONING_URL": f"{HOST}:8000/v1"}, PINNED),
    ("transport-probe", {"LITELLM_IMAGE": "example.invalid/gateway:latest"}, PINNED),
    ("transport-release", {"GATEWAY_TRANSPORT_NETWORK_CREATED": "yes"}, "transport network ownership must be 0 or 1"),
], ids=["master-key", "rerank-key", "url", "debug", "tokenize", "reasoning", "shape", "limit-missing", "memory-above", "log-above",
        "files-above", "limit-no-number", "backend-by-name", "image-by-tag", "ownership"])
def test_a_setting_outside_its_values_is_refused_before_the_runtime_is_asked(lab, operation, settings, said):
    refused = lab.run(operation, **settings)
    assert refused.returncode == 1 and said in refused.stderr, refused.stderr
    assert lab.calls() == []


def test_a_probe_network_lives_until_its_release_and_the_next_probe_gets_another(lab, backends):
    # The runtime's own pool would hold the backends, so the script asks for a subnet.
    reasoning, embedding, _ = backends
    assert lab.probed(FAKE_POOL="127.0.0.0/24") == {
        "network_name": NETWORK, "network_id": _own(1), "created": True, "gateway_image": IMAGE,
        "reasoning_url": reasoning.url, "embedding_url": embedding.url}
    assert lab.networks == {**BRIDGE, NETWORK: f"{_own(1)} bridge {SUBNETS[0]}"}
    # Only a probe in the gateway's image, on that network, to the real addresses.
    assert {call[0] for call in lab.calls()} == {"image", "network", "run"}
    [probe] = lab.calls("run")
    assert _option(probe, "--network") == [_own(1)] and "timeout=5)" in _option(probe, "-c")[0]
    assert (reasoning.hits, embedding.hits) == (["/health"], ["/health"])
    assert not [path.name for path in lab.root.glob("*gateway*")]
    # A launch of this owner was killed: its container goes first, then the network, whatever the limits say now.
    lab.left("original-owned-pg", _own(1), OWNER)
    lab.release(_own(1), GATEWAY_RUN_OWNER=OWNER, GATEWAY_MEMORY_MIB="invalid", GATEWAY_LOG_MAX_BYTES="0")
    assert (lab.networks, lab.containers) == (BRIDGE, {})
    lab.release(_own(1))
    assert lab.probed()["network_id"] == _own(2)


@pytest.mark.parametrize(("env", "requested"), [
    ({"GATEWAY_RERANK_URL": f"http://{SUBNETS[0].removesuffix('0/24')}5:8002/v1"}, SUBNETS[1:2]),
    ({"FAKE_REFUSES": SUBNETS[0]}, SUBNETS[:2]),
    ({"FAKE_REFUSES": "all", "FAKE_POOL": "10.244.0.0/24"}, [*SUBNETS, None]),
], ids=["holds-a-backend", "refused-by-the-runtime", "none-accepted"])
def test_the_created_network_takes_the_first_candidate_that_is_free_and_accepted(lab, env, requested):
    assert all(network.is_private and network.prefixlen == 24 for network in map(ipaddress.ip_network, SUBNETS))
    assert lab.probed(**env)["created"] is True
    assert lab.requested() == requested
    assert lab.networks[NETWORK] == f"{_own(1)} bridge {requested[-1] or '10.244.0.0/24'}"


def _collision(subnet: str, address: str) -> str:
    return f"ERROR: gateway network subnet {subnet} contains backend address {address}; refusing"


POOL = {"FAKE_REFUSES": "all", "FAKE_POOL": "127.0.0.0/24"}
EARLIER = {"GATEWAY_TRANSPORT_NETWORK_ID": OTHER_ID, "GATEWAY_TRANSPORT_NETWORK_CREATED": "1"}


@pytest.mark.parametrize(("operation", "there", "env", "own"), [
    # Only the rerank backend is in the subnet.
    ("transport-probe", None, {**POOL, "FAKE_POOL": "172.17.0.0/24", "GATEWAY_RERANK_URL": "http://172.17.0.1:8002/v1"}, True),
    ("serve", None, POOL, True),
    # An entry that cannot be read, or of another kind, does not hide the last one.
    ("transport-probe", "not-a-subnet fd00:1::/64 1[27]* 10.0.0.0/24 127.0.0.9/24", {}, False),
    ("serve", "127.0.0.0/24", {}, False),
    ("transport-probe", "127.0.0.0/24", EARLIER, True),
    ("transport-probe", "127.0.0.0/24", {**EARLIER, "GATEWAY_TRANSPORT_NETWORK_CREATED": "0"}, False),
], ids=["probe-created", "serve-created", "probe-adopted", "serve-adopted", "created-earlier", "adopted-earlier"])
def test_a_network_that_holds_a_backend_address_is_refused_and_only_an_own_one_removed(lab, operation, there, env, own):
    if there:
        lab.has(OTHER_ID, there)
    refused = lab.run(operation, **env)
    line = _collision("172.17.0.0/24", "172.17.0.1") if "GATEWAY_RERANK_URL" in env else _collision("127.0.0.0/24", "127.0.0.2")
    assert (refused.returncode, refused.stdout, refused.stderr.splitlines()[-1]) == (1, "", line)
    assert "http" not in refused.stderr
    assert lab.calls("run") == [] and bool(lab.requested()) is not bool(there)
    assert lab.calls("network", "rm") == ([["network", "rm", OTHER_ID if there else _own(1)]] if own else [])
    assert (NETWORK in lab.networks) is not own


def test_probe_records_ownership_when_its_colliding_network_cannot_be_removed(lab):
    refused = lab.run(**POOL, FAKE_SCENARIO="rm-fails")
    assert refused.returncode == 1 and _collision("127.0.0.0/24", "127.0.0.2") in refused.stderr
    # The leftover is this run's: the caller gets the record that its release needs.
    identity = json.loads(refused.stdout)
    assert (identity["created"], identity["network_id"]) == (True, _own(1)) and NETWORK in lab.networks
    lab.release(identity["network_id"])
    assert lab.networks == BRIDGE


@pytest.mark.parametrize(("failure", "said"), [
    ("refused", "Connection refused"), ("status", "HTTP 503"), ("timeout", "timed out"), ("network-down", "probe container exit status 7")])
def test_probe_failure_line_names_the_error_class_without_url_or_body(lab, backends, failure, said):
    with socket.socket() as listener:
        listener.bind(("127.0.0.2", 0))  # refuses until it listens
        env = {"GATEWAY_REASONING_URL": f"http://127.0.0.2:{listener.getsockname()[1]}/v1"}
        if failure == "timeout":
            listener.listen(1)  # connects, never answers
            env["FAKE_TIMEOUT"] = ".2"
        elif failure != "refused":
            env = {"GATEWAY_REASONING_URL": backends[2].url, "FAKE_SCENARIO": failure}
        failed = lab.run(**env)
    assert failed.returncode == 1
    assert failed.stderr.splitlines() == [f"ERROR: gateway network transport probe failed: {said}"]
    # The ownership record precedes the failure, and the created network is gone.
    assert json.loads(failed.stdout)["created"] is True and lab.networks == BRIDGE


def test_preexisting_network_survives_probe_failure_and_release(lab):
    # No subnet of it holds a backend, so the probe goes on.
    lab.has(OTHER_ID, "not-a-subnet fd00:1::/64 10.0.0.0/24 192.168.0.0/24")
    before = lab.networks
    failed = lab.run(FAKE_SCENARIO="network-down")
    identity = json.loads(failed.stdout)
    assert failed.returncode == 1 and len(lab.calls("run")) == 1
    assert (identity["created"], identity["network_id"]) == (False, OTHER_ID)
    lab.release(OTHER_ID, created="0")
    assert lab.networks == before and lab.requested() == [] and lab.calls("network", "rm") == []


@pytest.mark.parametrize(("scenario", "said"), [
    ("missing-image", "requires the pinned image already present"), ("owner-in-use", "gateway run owner already exists")])
def test_a_probe_refuses_before_it_creates_a_network(lab, scenario, said):
    lab.left("preexisting-owner-container", "b" * 64, OWNER)
    before = lab.containers
    refused = lab.run(GATEWAY_RUN_OWNER=OWNER, FAKE_SCENARIO=scenario)
    assert refused.returncode == 1 and said in refused.stderr
    assert {call[0] for call in lab.calls()} <= {"image", "ps"} and lab.containers == before


def test_a_container_with_the_name_is_neither_adopted_nor_removed(lab):
    lab.has(_own(1))
    lab.left("rag-owned-gateway-pg", "b" * 64, "rag-" + "b" * 16)
    before = lab.containers
    refused = lab.run("serve", GATEWAY_RUN_OWNER=OWNER, GATEWAY_TRANSPORT_NETWORK_ID=_own(1), GATEWAY_TRANSPORT_NETWORK_CREATED="1")
    assert refused.returncode == 1 and "container 'rag-owned-gateway-pg' already exists" in refused.stderr
    assert lab.calls("run") == [] and NETWORK in lab.networks
    lab.release(_own(1), GATEWAY_RUN_OWNER=OWNER)
    assert (lab.networks, lab.containers, lab.calls("rm")) == (BRIDGE, before, [])


def test_network_name_reuse_refuses_launch_and_preserves_replacement_during_cleanup(lab):
    lab.has(OTHER_ID)
    before = lab.networks
    refused = lab.run("serve", GATEWAY_TRANSPORT_NETWORK_ID=_own(1), GATEWAY_TRANSPORT_NETWORK_CREATED="1", GATEWAY_RESET_KEYS="1")
    assert refused.returncode == 1 and "transport network identity changed" in refused.stderr
    # The old network is gone, which is all that a release wants; its replacement lives.
    lab.release(_own(1))
    assert lab.networks == before and lab.calls("network", "rm") == []
    assert {call[0] for call in lab.calls()} == {"network", "ps"}
    probe = lab.run(GATEWAY_TRANSPORT_NETWORK_ID=_own(1), GATEWAY_TRANSPORT_NETWORK_CREATED="1")
    assert (probe.returncode, probe.stdout) == (1, "") and "transport network identity changed" in probe.stderr


def test_a_release_that_finds_more_containers_than_a_launch_starts_removes_none(lab):
    for number in range(3):
        (lab.root / "containers" / _own(number)).write_text(f"box-{number} {OTHER_ID} {OWNER}\n")
    refused = lab.run("transport-release", GATEWAY_RUN_OWNER=OWNER)
    assert refused.returncode == 1 and len(lab.containers) == 3


def test_network_replacement_after_create_cannot_inherit_cleanup_ownership(lab):
    failed = lab.run(FAKE_SCENARIO="replaced-at-once")
    assert failed.returncode == 1 and "transport network identity is unavailable" in failed.stderr
    assert lab.networks[NETWORK].startswith(OTHER_ID) and lab.calls("run") == []
    assert lab.calls("network", "rm") == [["network", "rm", _own(1)]]


def test_a_launch_uses_the_probed_network_and_bounds_both_containers_without_swap(lab, backends):
    lab.has(_own(1), SUBNETS[0])
    (lab.root / "gateway.log").write_text("of the launch before\n")
    started = lab.run("serve", **LIMITS, GATEWAY_TRANSPORT_NETWORK_ID=_own(1), GATEWAY_TRANSPORT_NETWORK_CREATED="1")
    assert started.returncode == 0, started.stderr
    key_store, gateway = lab.calls("run")
    for call, memory in ((key_store, "512m"), (gateway, "2048m")):
        assert [_option(call, name) for name in ("--network", "--memory", "--memory-swap", "--log-driver", "--log-opt")] == [
            [_own(1)], [memory], [memory], ["json-file"], ["max-size=8388608", "max-file=2"]]
        assert "--rm" in call
    assert _option(key_store, "-v") == ["rag-owned-gateway-pgdata:/var/lib/postgresql/data"]
    assert _option(gateway, "-v")[0].endswith(":/app/gateway:ro") and f"--add-host={HOST[7:]}:host-gateway" in gateway
    served = yaml.safe_load((lab.root / "served.yaml").read_text())
    assert [leg["litellm_params"]["api_base"] for leg in served["model_list"]] == [backends[0].url, backends[1].url, f"{HOST}:8002/v1"]
    # Every leg answered to its own key, and a wrong one was refused.
    asked = (lab.root / "curl-calls").read_text()
    assert all(f"Bearer {key} " in asked for key in (*KEYS.values(), "sk-local-wrong"))
    assert "LLM_API_KEY=sk-test-llm" in (lab.root / "gateway.env").read_text()
    # Nothing was created, and what the probe had created ends with the launch. The log before is kept.
    assert (lab.requested(), lab.networks, lab.containers) == ([], BRIDGE, {})
    assert [(lab.root / name).read_text() for name in ("gateway.log", "gateway.log.1")] == ["", "of the launch before\n"]


def test_a_launch_without_reasoning_checks_two_keys_on_a_network_of_its_own(lab):
    started = lab.run("serve", **RETRIEVAL_ONLY, FAKE_POOL="127.0.0.0/24")
    assert started.returncode == 0, started.stderr
    served = yaml.safe_load((lab.root / "served.yaml").read_text())
    assert [leg["model_name"] for leg in served["model_list"]] == ["Qwen/Qwen3-Embedding-8B", "Qwen/Qwen3-Reranker-8B"]
    asked = (lab.root / "curl-calls").read_text()
    assert "sk-test-llm" not in asked and all(f"Bearer {key} " in asked for key in ("sk-test-embed", "sk-test-rerank"))
    assert "LLM_" not in (lab.root / "gateway.env").read_text()
    assert lab.requested() == SUBNETS[:1]
    assert [_option(call, "--network") for call in lab.calls("run")] == [[_own(1)]] * 2
    assert (lab.networks, lab.containers) == (BRIDGE, {})


def test_a_gateway_that_accepts_a_wrong_key_is_stopped_and_never_handed_over(lab):
    """And the reason is told, although the runtime refuses the first removal."""
    refused = lab.run("serve", FAKE_WRONG_KEY="200", FAKE_SCENARIO="rm-fails-once")
    assert refused.returncode == 1 and "wrong key was accepted" in refused.stderr, refused.stderr
    assert not (lab.root / "gateway.env").exists() and (lab.networks, lab.containers) == (BRIDGE, {})


def test_saturated_gateway_log_preserves_docker_failure_and_reaps(lab):
    failed = lab.run("serve", **LIMITS, FAKE_LOG_BYTES="262144", FAKE_EXIT="37")
    assert failed.returncode == 37 and "excess output was discarded" in failed.stderr, failed.stderr
    log = lab.root / "gateway.log"
    kept = log.read_bytes()
    assert len(kept) == 256 and kept.startswith(b"X" * 64) and kept.endswith(b"\n[gateway log truncated]\n")
    assert log.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ProcessLookupError):
        os.kill(int((lab.root / "capture-pid").read_text()), 0)
    # The keys stay in their volume.
    assert (lab.networks, lab.containers, lab.calls("volume")) == (BRIDGE, {}, [])


@pytest.mark.parametrize("destination", [".", "link"])
def test_failed_gateway_log_destination_still_drains_without_exception_text(tmp_path, destination):
    other = tmp_path / "other"
    other.write_text("of another program\n")
    (tmp_path / "link").symlink_to(other)
    result = subprocess.run(
        [sys.executable, str(HOOKS / "log_capture.py"), str(tmp_path / destination), "256"],
        input=b"original bytes without newlines" * 16384, capture_output=True, timeout=5, check=False,
    )
    assert result.returncode == 1
    assert result.stdout == b"" and result.stderr == b"Gateway host log capture failed.\n"
    assert other.read_text() == "of another program\n"
