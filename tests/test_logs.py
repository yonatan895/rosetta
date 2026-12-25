"""One logging config: single-line JSON objects."""

import importlib
import json
import logging
import socket
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
import uvicorn

from rosetta.agent import app as app_mod
from rosetta.feedback import service as feedback_service
from rosetta.logs import JsonFormatter, configure_logging
from tests.helpers_agent_local import set_agent_env


def _record(msg: str, exc_info=None) -> logging.LogRecord:
    return logging.LogRecord(
        name="ingest", level=logging.INFO, pathname=__file__, lineno=1,
        msg=msg, args=(), exc_info=exc_info,
    )


def test_json_and_plain_messages_become_one_payload_and_envelope_wins():
    payload = json.loads(
        JsonFormatter().format(_record('{"action": "upsert", "doc_id": "SA22-0000-00"}'))
    )
    assert payload["action"] == "upsert" and payload["doc_id"] == "SA22-0000-00"
    assert payload["level"] == "INFO" and payload["logger"] == "ingest" and "ts" in payload

    assert json.loads(JsonFormatter().format(_record("plain text")))["message"] == "plain text"

    clash = json.loads(
        JsonFormatter().format(_record('{"ts": "fake", "level": "BOGUS", "doc_id": "d"}'))
    )
    assert clash["ts"] != "fake" and clash["level"] == "INFO" and clash["doc_id"] == "d"


def test_invalid_level_fails_with_clear_message():
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        configure_logging("bogus")


def test_exception_goes_into_payload_one_line():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        line = JsonFormatter().format(_record("failed", exc_info=sys.exc_info()))
    assert "\n" not in line
    payload = json.loads(line)
    assert payload["error_type"] == "ValueError"
    # The exception body never enters telemetry: only type and frame locations.
    assert "boom" not in line
    assert "trace" in payload and "test_logs.py" in payload["trace"]


def test_rendered_traceback_in_a_plain_message_keeps_type_and_frames_only():
    # Uvicorn logs a failed lifespan as Starlette's format_exc() text with no exc_info.
    import traceback

    try:
        raise RuntimeError("SECRET-CANARY-989 rendered")
    except RuntimeError:
        rendered = traceback.format_exc()
    line = JsonFormatter().format(_record(rendered))
    payload = json.loads(line)
    assert "SECRET-CANARY-989" not in line and 'raise RuntimeError("' not in line
    assert payload["error_type"] == "RuntimeError"
    assert "test_logs.py:test_rendered_traceback" in payload["trace"]
    assert payload["message"] == "rendered traceback withheld"
    assert json.loads(JsonFormatter().format(_record("plain text")))["message"] == "plain text"


def test_server_logger_disabled_by_uvicorn_stays_disabled(monkeypatch):
    # --no-access-log leaves uvicorn.access with no handlers and no propagation.
    access = logging.getLogger("uvicorn.access")
    error = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setattr(access, "handlers", [])
    monkeypatch.setattr(access, "propagate", False)
    monkeypatch.setattr(error, "handlers", [logging.StreamHandler()])
    monkeypatch.setattr(error, "propagate", False)
    configure_logging("INFO")
    assert (access.handlers, access.propagate) == ([], False)
    assert (error.handlers, error.propagate) == ([], True)


def test_a_tests_logging_setup_never_outlives_the_stream_it_was_bound_to(monkeypatch):
    import io
    import sys

    from rosetta.logs import _SERVER_LOGGERS
    from tests.helpers_logging import SERVER_LOGGERS, restored_logging

    assert SERVER_LOGGERS == _SERVER_LOGGERS
    root = logging.getLogger()
    servers = [logging.getLogger(name) for name in SERVER_LOGGERS]
    before = (root.handlers[:], root.level, [(s.handlers[:], s.propagate) for s in servers])
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    with restored_logging():
        configure_logging("DEBUG")
        assert [h.stream for h in root.handlers] == [stream]
    stream.close()
    assert (root.handlers, root.level, [(s.handlers, s.propagate) for s in servers]) == before
    assert not any(getattr(h, "stream", None) is stream for h in root.handlers)


def test_configure_logging_is_idempotent(monkeypatch):
    root = logging.getLogger()
    # Swap the handler list so pytest's capture handler is restored afterwards.
    monkeypatch.setattr(root, "handlers", [])
    configure_logging("INFO")
    configure_logging("INFO")
    assert len(root.handlers) == 1
    assert isinstance(root.handlers[0].formatter, JsonFormatter)


_MCP_CANARY = "SECRET-CANARY-588 manual excerpt text"


@pytest.mark.parametrize("service", ["ftp", "knowledge"])
def test_mcp_http_launch_routes_uvicorn_crashes_through_the_json_handler(
    service, monkeypatch, tmp_path, capsys
):
    # Seeding uvicorn's default plain-text handler makes the counterexample real: a log
    # config installed after ours, or none adopted, prints the rendered traceback.
    import traceback

    from rosetta.mcp import __main__ as ftp_main
    from rosetta.mcp import knowledge as knowledge_main

    plain = logging.StreamHandler()
    plain.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "handlers", [plain])
        monkeypatch.setattr(logger, "propagate", False)
        monkeypatch.setattr(logger, "level", logging.INFO)

    def fake_run(self, sockets=None):
        try:
            raise RuntimeError(_MCP_CANARY)
        except RuntimeError:
            # Starlette's failed-lifespan path: rendered text, no exc_info.
            logging.getLogger("uvicorn.error").error(traceback.format_exc())
        logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /mcp HTTP/1.1" 200')
        self.started = True

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    if service == "ftp":
        status = ftp_main.main(["--transport", "http", "--mock", str(tmp_path)])
    else:
        monkeypatch.setenv("KNOWLEDGE_API_BASE_URL", "http://127.0.0.1:1")
        status = knowledge_main.main(["--transport", "http"])
    assert status == 0
    captured = capsys.readouterr().err
    assert _MCP_CANARY not in captured and 'raise RuntimeError("' not in captured
    lines = [line for line in captured.splitlines() if line.strip()]
    if service == "ftp":
        assert lines[0].startswith("mcp bridge: MOCK MODE")
        lines = lines[1:]
    payloads = [json.loads(line) for line in lines]
    crashes = [p for p in payloads if p.get("logger") == "uvicorn.error"]
    assert [p["error_type"] for p in crashes] == ["RuntimeError"]
    assert crashes[0]["message"] == "rendered traceback withheld" and crashes[0]["trace"]
    # The requested warning level suppresses INFO access lines, and uvicorn's
    # loggers reach root with no handlers of their own.
    assert not [p for p in payloads if p.get("logger") == "uvicorn.access"]
    error = logging.getLogger("uvicorn.error")
    assert (error.handlers, error.propagate) == ([], True)
    assert (error.level, logging.getLogger("uvicorn.access").level) == (
        logging.WARNING, logging.WARNING
    )


def test_trace_ids_follow_the_active_span_and_caller_values_win():
    # Joins logs to traces; an explicit caller value is never overwritten by the span.
    from opentelemetry import trace as trace_api
    from opentelemetry.sdk.trace import TracerProvider

    from rosetta import tracing as tracing_mod

    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("op") as span:
        stamped = json.loads(JsonFormatter().format(_record('{"request_id": "abc"}')))
        caller = json.loads(
            JsonFormatter().format(_record('{"trace_id": "caller", "span_id": "s"}'))
        )
    ctx = span.get_span_context()
    assert stamped["trace_id"] == trace_api.format_trace_id(ctx.trace_id)
    assert stamped["span_id"] == trace_api.format_span_id(ctx.span_id)
    assert caller["trace_id"] == "caller" and caller["span_id"] == "s"
    assert tracing_mod.current_trace_ids() == {}

    bare = json.loads(JsonFormatter().format(_record('{"request_id": "abc"}')))
    assert "trace_id" not in bare and "span_id" not in bare


# Uvicorn's default LOGGING_CONFIG gives its loggers plain-text handlers and Starlette
# re-raises after the 500, so each service is run by uvicorn as in its image, with a canary fault.
_CANARY = "SECRET-CANARY-989 manual excerpt text"


def _fault(*_args, **_kwargs):
    raise RuntimeError(_CANARY)


def _served(monkeypatch, capfd, app, ask=None, **config):
    """`uvicorn.run(app)` with uvicorn's own log config until `ask(client)` has its response:
    (exit code, response, the service's JSON lines). No canary may be in its output, and nothing
    but JSON from the first such line on."""
    servers, responses, code = [], [], 0

    class Server(uvicorn.Server):
        def run(self, sockets=None):
            servers.append(self)
            super().run(sockets=[listening])

    def client(port):
        try:
            with httpx2.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as http:
                responses.append(ask(http))
        finally:
            servers[0].should_exit = True

    # By name, "uvicorn.main" is the command of that name in the package, not the module.
    monkeypatch.setattr(importlib.import_module("uvicorn.main"), "Server", Server)
    capfd.readouterr()
    with socket.create_server(("127.0.0.1", 0)) as listening, ThreadPoolExecutor(1) as beside:
        if ask is not None:
            beside.submit(client, listening.getsockname()[1])
        try:
            uvicorn.run(app, **config)
        except SystemExit as ended:
            code = ended.code
    output = "".join(capfd.readouterr())
    assert _CANARY not in output, "exception text reached the service output"
    lines = [line for line in output.splitlines() if line.strip()]
    first = next(n for n, line in enumerate(lines) if line.startswith("{"))
    return code, *(responses or [None]), [json.loads(line) for line in lines[first:]]


def _crashes(lines):
    return [line for line in lines if line.get("logger") == "uvicorn.error" and "error_type" in line]


@pytest.mark.parametrize("service", ["agent", "feedback"])
def test_unhandled_fault_under_uvicorn_defaults_logs_json_without_exception_text(
    monkeypatch, capfd, tmp_path, service
):
    if service == "agent":
        set_agent_env(monkeypatch)
        monkeypatch.setattr(app_mod, "_require_message", _fault)  # first call on /v1/answer
        code, response, lines = _served(monkeypatch, capfd, app_mod.app,
                                        lambda http: http.post("/v1/answer", json={"query": "IEA500I"}))
        assert response.json() == {"code": "internal", "message": "internal error"}
    else:
        for name, value in {"FEEDBACK_STORE_PATH": str(tmp_path / "feedback.sqlite3"),
                            "FEEDBACK_SERVICE_TOKEN": "probe-token", "METRICS_ENABLED": "true"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(feedback_service, "generate_latest", _fault)  # /metrics renders through it
        code, response, lines = _served(
            monkeypatch, capfd, feedback_service.app_from_env,
            lambda http: http.get("/metrics", headers={"Authorization": "Bearer probe-token"}), factory=True)
        assert response.json()["code"] == "internal_error"
    assert (code, response.status_code) == (0, 500)
    (crash,) = _crashes(lines)
    assert crash["error_type"] == "RuntimeError" and crash["trace"], "frame locations stay for triage"


def test_lifespan_failure_after_logging_is_configured_withholds_the_traceback(monkeypatch, capfd):
    """Starlette hands uvicorn rendered traceback text; the process still exits non-zero."""
    configure = app_mod.configure_logging

    def configure_then_fail(level):
        configure(level)
        _fault()  # the first start-up step after logging

    set_agent_env(monkeypatch)
    monkeypatch.setattr(app_mod, "configure_logging", configure_then_fail)
    code, _, lines = _served(monkeypatch, capfd, app_mod.app)
    assert code not in (0, None), "a failed startup must not keep serving"
    (crash,) = _crashes(lines)
    assert crash["error_type"] == "RuntimeError" and "configure_then_fail" in crash["trace"]
    assert any(line.get("message") == "Application startup failed. Exiting." for line in lines)
