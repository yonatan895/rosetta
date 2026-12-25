"""Hermetic cross-process contract-link checks across the four service boundaries.

Each boundary pins producer-to-consumer invariants that single-process validation cannot
observe on its own:
1. Agent <-> z/OS FTP bridge (byte caps, spool stream vs call timeout, tool/error maps,
   plus fail-closed Helm render and air-gap preflight/mapper refusals).
2. Agent <-> Splunk and GitLab gateways (tool timeouts, result/observation byte and row
   caps, concurrency sizing, and rendered chart wiring).
3. Open WebUI Docs Pipe <-> Agent (image/body caps, audit/secret header round-trips,
   timeout ordering, and rendered chart wiring).
4. Knowledge MCP adapter <-> Exact-evidence service (max_bytes/limit ceilings, full-cap
   JSON envelope headroom, and timeout ordering).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, get_args

import httpx
import httpx2
import pytest
import yaml
from scripts.airgap import config_tool, model_config, models_file, tunables
from scripts.airgap.operator_keys import OPERATOR_KEYS_BY_NAME

from rosetta import zos_lines
from rosetta.agent import app as agent_app
from rosetta.agent import (
    caller_key,
    earlier_reads,
    evidence,
    gitlab_tool,
    investigation,
    investigation_log,
    investigation_report,
    live_state,
    prompt_frames,
    splunk_explore,
    splunk_tool,
    turn_record,
    user_groups,
    zowe_mcp,
)
from rosetta.agent import serve as agent_serve
from rosetta.agent.served_models import configured_levels, other_model_settings
from rosetta.agent.tools import TOOLS
from rosetta.config import Settings
from rosetta.gateways import common as gw_common
from rosetta.gateways import gitlab as gw_gitlab
from rosetta.gateways import smf as gw_smf
from rosetta.gateways import splunk as gw_splunk
from rosetta.gateways import splunk_file
from rosetta.mcp import __main__ as mcp_main
from rosetta.mcp import backend, bridge, dataset_lines, knowledge
from tests.helpers_agent_local import write_certificate
from tests.helpers_helm import (
    CHART,
    FAKE_CA,
    IMAGE_SHA,
    REPO,
    base_values,
    env_map,
    merge_values,
    run,
    run_new_template,
)
from tests.helpers_openwebui import docs_pipe, fresh_docs_pipe, rating_action
from tests.test_openwebui_docs_pipe import FakeAgent, run_pipe
from tests.test_openwebui_rating_action import run_action
from tests.test_served_models import model as served_model

VALUES_YAML = CHART / "values.yaml"
MAP_VALUES = REPO / "scripts" / "airgap" / "map_values.py"
VALID_PEM_CA = (REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text(encoding="utf-8")
PIPE_SECRET = "pipe_secret_0123456789abcdef0123456789"
ENTRY_SECRET = "entry_secret_0123456789abcdef012345678"
AUDIT_KEY = "audit_key_0123456789abcdef0123456789ab"


def _field_bound(model_cls: type[Any], field_name: str, attr: str) -> Any:
    for item in model_cls.model_fields[field_name].metadata:
        if hasattr(item, attr):
            return getattr(item, attr)
    raise AssertionError(f"{model_cls.__name__}.{field_name} has no {attr} metadata")


def _query_bound(fn: Any, param_name: str, attr: str) -> Any:
    default = inspect.signature(fn).parameters[param_name].default
    for item in getattr(default, "metadata", ()):
        if hasattr(item, attr):
            return getattr(item, attr)
    raise AssertionError(f"{fn.__name__}({param_name}) has no {attr} metadata")


def _owui_values() -> dict[str, Any]:
    return {
        "openwebui": {
            "enabled": True,
            "secretName": "owui-secret",
            "host": "docs.example.invalid",
            "oidc": {
                "providerUrl": "https://idp.example.invalid/.well-known/openid-configuration",
                "clientId": "rosetta-client",
                "allowedRoles": "team-users",
                "adminRoles": "team-admins",
            },
            "idpEgress": {"cidrs": ["192.0.2.10/32"], "port": 443},
        },
        "route": {"timeoutSeconds": 300, "destinationCA": FAKE_CA},
    }


def _zos_chart_values(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    values = _owui_values()
    values["zosRead"] = {
        "enabled": True,
        "secretName": "zos-read-creds",
        "bridgeToken": {"secretName": "zos-bridge-token"},
        "pipeSecret": {"secretName": "zos-pipe-secret"},
        "auditKey": {"secretName": "zos-audit-key", "key": "audit-key"},
        "datasetAllowlist": ["SYS1.PARMLIB(IEASYS00)"],
        "enabledTools": ["dataset_read"],
        "ftp": {
            "host": "zos.example.invalid",
            "port": 21,
            "hostIp": "192.0.2.44",
            "passivePorts": {"first": 50000, "last": 50100},
            "transportMode": "plain",
            "plainAccepted": True,
            "encoding": "latin-1",
        },
    }
    values["tunables"] = {"agent": {"ZOS_TOOL_GROUPS": "team-users,team-admins"}}
    values["groupStatement"] = {"secretName": "rag-group-statement"}
    if extra:
        merge_values(values, extra)
    return values


def _helm_render(values: dict[str, Any], *, skip_schema: bool = False) -> subprocess.CompletedProcess[str]:
    merged = merge_values(base_values(), values)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
        yaml.safe_dump(merged, handle)
        values_path = Path(handle.name)
    try:
        cmd = ["helm", "template", "test", str(CHART), "--namespace", "ns", "-f", str(values_path)]
        if skip_schema:
            cmd.append("--skip-schema-validation")
        return run(cmd, cwd=REPO)
    finally:
        values_path.unlink(missing_ok=True)


def _base_zos_env(tmp_path: Path) -> dict[str, str]:
    ca_file = tmp_path / "route-ca.pem"
    ca_file.write_text(FAKE_CA + "\n", encoding="utf-8")
    return {
        "INTERNAL_REGISTRY": "reg.internal",
        "NAMESPACE": "mainframe-rag",
        "IMAGE_SHA": IMAGE_SHA,
        "STORAGE_CLASS": "block-rwo",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "EMBED_MODEL": "embed-model",
        "EMBED_MODEL_REVISION": "rev-1",
        "DENSE_DIM": "768",
        "OPENWEBUI_ENABLED": "true",
        "OPENWEBUI_SECRET": "owui-secret",
        "OPENWEBUI_HOST": "docs.example.invalid",
        "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.invalid/.well-known/openid-configuration",
        "OPENWEBUI_OIDC_CLIENT_ID": "rosetta-client",
        "OPENWEBUI_OIDC_ALLOWED_ROLES": "team-users",
        "OPENWEBUI_OIDC_ADMIN_ROLES": "team-admins",
        "OPENWEBUI_IDP_EGRESS_CIDRS": "192.0.2.10/32",
        "ROUTE_DESTINATION_CA_FILE": str(ca_file),
        "ZOS_READ_ENABLED": "true",
        "ZOS_READ_SECRET": "zos-read-creds",
        "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge-token",
        "ZOS_READ_PIPE_SECRET": "zos-pipe-secret",
        "ZOS_READ_AUDIT_SECRET": "zos-audit-key",
        "ZOS_TOOL_GROUPS": "team-users,team-admins",
        "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)",
        "ZOS_FTP_HOST": "zos.example.invalid",
        "ZOS_FTP_HOST_IP": "192.0.2.44",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100",
        "ZOS_FTP_TRANSPORT_MODE": "plain",
        "ZOS_FTP_PLAIN_ACCEPTED": "true",
    }


def _run_mapper(env: dict[str, str], out: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}
    clean.update(env)
    return subprocess.run(
        [sys.executable, "-I", str(MAP_VALUES), "--out", str(out), *flags],
        cwd=REPO,
        env=clean,
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Agent <-> z/OS FTP bridge
# ---------------------------------------------------------------------------


def test_agent_and_zos_bridge_default_caps_timeouts_and_vocabularies_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both processes' defaults, preflight mirrors, tool sets and error codes agree."""
    for name in (
        "MCP_FTP_MAX_BYTES",
        "MCP_FTP_SPOOL_STREAM_MAX_S",
        "MCP_FTP_TIMEOUT_S",
        "MCP_FTP_CALL_TIMEOUT_S",
        "MCP_FTP_TRANSPORT_MODE",
        "MCP_FTP_PLAIN_ACCEPTED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MCP_FTP_TRANSPORT_MODE", "ftps")
    bridge_cfg = mcp_main._config_from_env()

    agent_max_bytes = Settings.model_fields["zowe_mcp_max_bytes"].default
    agent_timeout_s = Settings.model_fields["zowe_mcp_timeout_s"].default

    assert agent_max_bytes >= bridge_cfg.max_bytes > bridge.FRAME_RESERVE_BYTES
    assert bridge_cfg.spool_stream_max_s < bridge.AGENT_CALL_TIMEOUT_DEFAULT_S == agent_timeout_s
    # A bridge given no call deadline assumes none: it cannot know its caller's wait.
    assert bridge_cfg.call_timeout_s is None
    assert bridge_cfg.spool_stream_max_s < tunables.BY_NAME["ZOWE_MCP_TIMEOUT_S"].minimum

    assert bridge_cfg.max_bytes == model_config.ZOS_BRIDGE_MAX_BYTES_DEFAULT
    assert bridge_cfg.spool_stream_max_s == model_config.ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT
    assert agent_timeout_s == model_config.ZOS_AGENT_TIMEOUT_DEFAULT_S

    assert zowe_mcp.ALLOWLIST == bridge.CLOSED_TOOLS


_ZOS_READS = {tool: TOOLS[tool].check(args, (), {}) for tool, args in {
    "dataset_read": {"dataset": "QQ1.A.PARMLIB(PROG00)"}, "member_list": {"library": "QQ1.A.PARMLIB"},
    "dataset_list": {"pattern": "QQ1.*.PARM*"}, "job_status": {"job_id": "JOB00123"},
    "jes_spool_read": {"job_id": "JOB00123", "ddname": "JESMSGLG"},
    "dataset_lines": {"dataset": "QQ1.A.PARMLIB(PROG00)", "find": ["AB"]}}.items()}


def _held_of(tool: str, result: dict[str, Any]) -> live_state.ZosObservation:
    """What the agent holds of one bridge result, through its real client and the tool's own reader."""
    reply = httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})
    client = zowe_mcp.HttpZoweMCP(_ZOS_SETTINGS, httpx2.Client(transport=httpx2.MockTransport(lambda _request: reply)))
    asked, common = _ZOS_READS[tool], {"step": 1}
    if issubclass(live_state._KINDS[tool], live_state.ZosRows):
        return live_state.list_named(_ZOS_SETTINGS, client, "r", asked, "a" * 64, max_rows=50, max_chars=4000, **common)
    if tool == "dataset_read":
        return live_state.read_named_dataset(_ZOS_SETTINGS, client, "r", asked, "a" * 64, **common)
    if tool == "dataset_lines":
        return live_state.read_named_lines(_ZOS_SETTINGS, client, "r", asked, "a" * 64, **common)
    return live_state.read_named_job(_ZOS_SETTINGS, client, "r", asked, "a" * 64, **common)


_ZOS_SETTINGS = Settings(_env_file=None, embed_mode="hash", allow_hash_mode=True, zowe_mcp_enabled=True,
                         zowe_mcp_base_url="http://bridge.example:8080")


def _not_whole_everywhere(seen: live_state.ZosObservation) -> None:
    """Every reader of an observation takes this one, and none takes it for the whole."""
    assert seen.shortfall() is not None
    assert seen.fields()["code"] == seen.code and seen.prompt_block(1000)[0]
    stated = earlier_reads.parse_line(seen.ledger_line())
    assert (stated is None if isinstance(seen, live_state.ZosJobStatus) else  # a job is never listed as an earlier read
            stated is not None and (stated.tool, stated.target, stated.outcome) == (seen.tool, seen.target, seen.outcome))
    state = investigation.Investigation("q")
    state.add_read(investigation.Planned(_ZOS_READS[seen.tool]), seen)
    assert "Not checked:\n- " in investigation_report.report_text(state, state.finding('{"cause": "Z"}'), None, "", {})
    assert seen.outcome in investigation_log.read_end(seen)
    assert turn_record.observation_outcome(seen) in ("ok", "empty", "refused", "timeout", "unavailable")


def test_every_cut_and_failure_word_of_the_bridge_is_known_to_every_reader_of_a_zos_result() -> None:
    """A word that the bridge sends and one reader does not know ends the user's turn or passes a part
    for the whole. The words are the bridge's own types, outside which mypy lets it send none."""
    assert set(_ZOS_READS) == set(live_state._KINDS)
    rows = (backend.DatasetRow("QQ1.A.PARMLIB", backend.UNKNOWN_ENTRY),)
    config = bridge.FTPConfig(host="mf.example.com", user="READER", password="s", library_allowlist=("QQ1.A.PARMLIB",))
    for shown in (0, 1):
        lists = {
            "member_list": bridge._render_member_list(backend.MemberListing(
                "names", (backend.MemberRow("PROG00"),)[:shown], shown, 0, False), "QQ1.A.PARMLIB", None, 4096),
            "dataset_list": bridge._render_dataset_list(
                backend.DatasetListing(rows[:shown], shown, 0, None), config, _ZOS_READS["dataset_list"].key)}
        assert set(lists) == {tool for tool, kind in live_state._KINDS.items() if issubclass(kind, live_state.ZosRows)}
        for word in get_args(backend.CutWord.__value__):
            for tool, result in lists.items():
                counts = {**result["structuredContent"], "truncated": True, "truncation": word}
                seen = _held_of(tool, {**result, "structuredContent": counts})
                assert isinstance(seen, live_state.ZosRows)
                assert (seen.outcome, seen.code, seen.shown_rows()) == ("truncated", word, shown)
                _not_whole_everywhere(seen)
        for word in get_args(backend.StopWord.__value__):
            stopped = backend.DatasetListing(rows[:shown], shown, 0, word)
            result = bridge._render_dataset_list(stopped, config, _ZOS_READS["dataset_list"].key)
            assert result["structuredContent"]["truncation"] == word
    wanted = zos_lines.lines_wanted(["AB"], None)
    assert wanted is not None
    for stop in get_args(dataset_lines.Stop.__value__):
        scan = dataset_lines.LineScan(wanted, "latin-1", ceiling=4096, room=4096)
        scan.feed(b"AB\r\n")
        scan.finish(complete=True)
        scan.stop = stop
        result = dataset_lines.render(scan, wanted, "QQ1.A.PARMLIB(PROG00)", 4096)
        word = result["structuredContent"]["truncation"]
        assert word in get_args(backend.CutWord.__value__)
        for sent in (word, *get_args(backend.CutWord.__value__)):
            seen = _held_of("dataset_lines", {**result, "structuredContent": {**result["structuredContent"], "truncation": sent}})
            assert (seen.outcome, seen.code, seen.target) == ("truncated", sent, "QQ1.A.PARMLIB(PROG00)")
            _not_whole_everywhere(seen)
    # z/OS answered these: a dashboard counts them as empty, every other word as a failure or a refusal.
    answered = {"not_found", "not_readable", "not_on_spool", "is_library"}
    for word in get_args(bridge.ErrorCode.__value__):
        for tool in _ZOS_READS:
            seen = _held_of(tool, bridge._tool_error(word, "fixed words"))
            assert not seen.has_content and seen.code == zowe_mcp._BRIDGE_ERROR_MAP[word][0]
            assert (turn_record.observation_outcome(seen) == "empty") == (word in answered), word
            _not_whole_everywhere(seen)


def test_zos_framed_spool_tail_survives_agent_head_cap_iff_agent_cap_at_least_bridge_cap() -> None:
    """ADR-0012 D6: the agent's head-only cap preserves the bridge's framed spool tail and
    END delimiter only when ZOWE_MCP_MAX_BYTES >= MCP_FTP_MAX_BYTES."""
    bridge_cap = bridge.FTPConfig.__dataclass_fields__["max_bytes"].default
    agent_cap = Settings.model_fields["zowe_mcp_max_bytes"].default

    head = "IEF236I ALLOC. FOR JOB01234\n"
    tail = "IEF450I JOB01234 STEP01 - ABEND=S0C4 U0000\n"
    filler_budget = bridge_cap - bridge.FRAME_RESERVE_BYTES - len(head) - len(tail)
    body = head + ("X" * max(0, filler_budget)) + tail
    framed = bridge.frame_untrusted_observation(body, tool="jes_spool_read", target="JOB01234.2")
    assert len(framed.encode("utf-8")) <= bridge_cap

    kept, cut = live_state._truncate(framed, agent_cap)
    assert not cut
    assert tail.strip() in kept
    assert kept.endswith(bridge.OBS_END_MARKER)

    # Counterexample: lowering the agent cap below the bridge cap drops the tail and END delimiter.
    clipped, was_cut = live_state._truncate(framed, bridge_cap // 2)
    assert was_cut
    assert bridge.OBS_END_MARKER not in clipped
    assert tail.strip() not in clipped


@pytest.mark.parametrize(
    ("override", "expected_fragment"),
    [
        ({"ZOWE_MCP_MAX_BYTES": "65536"}, "ZOWE_MCP_MAX_BYTES is not wired to the rendered pods"),
        ({"MCP_FTP_MAX_BYTES": "524288"}, "MCP_FTP_MAX_BYTES is not wired to the rendered pods"),
        (
            {"MCP_FTP_SPOOL_STREAM_MAX_S": "20", "ZOWE_MCP_TIMEOUT_S": "30"},
            "MCP_FTP_SPOOL_STREAM_MAX_S is not wired to the rendered pods",
        ),
        (
            {"ZOWE_MCP_TIMEOUT_S": "8"},
            "MCP_FTP_SPOOL_STREAM_MAX_S must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"ZOWE_MCP_TIMEOUT_S": "8.0"},
            "MCP_FTP_SPOOL_STREAM_MAX_S must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"ZOWE_MCP_TIMEOUT_S": "6"},
            "MCP_FTP_SPOOL_STREAM_MAX_S must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        ({"ZOWE_MCP_TIMEOUT_S": "0"}, "ZOWE_MCP_TIMEOUT_S must be a positive number"),
    ],
)
def test_airgap_preflight_mapper_and_config_check_refuse_mismatched_zos_bounds(
    tmp_path: Path, override: dict[str, str], expected_fragment: str
) -> None:
    """Preflight, values mapper and config check fail closed on unwired overrides and bad timeouts."""
    env = {**_base_zos_env(tmp_path), **override}
    with pytest.raises(ValueError, match=expected_fragment):
        model_config.require_zos_bridge_agent_bounds(env)

    out = tmp_path / "values.yaml"
    res = _run_mapper(env, out)
    assert res.returncode == 1
    assert not out.exists()
    # Tunables' own range guard (15..120) runs before require_zos_bridge_agent_bounds for ZOWE_MCP_TIMEOUT_S.
    if set(override) == {"ZOWE_MCP_TIMEOUT_S"}:
        assert "ZOWE_MCP_TIMEOUT_S must be" in res.stderr
    else:
        assert expected_fragment in res.stderr

    errors: list[str] = []
    config_tool._check_cross_key_rules(env, errors)
    assert any(expected_fragment in err for err in errors), errors


def test_airgap_zos_bounds_accept_valid_overrides_and_preserve_default_off_and_on_identity(
    tmp_path: Path,
) -> None:
    """Valid ZOWE_MCP_TIMEOUT_S reaches rag-agent; defaults stay byte-identical."""
    base = _base_zos_env(tmp_path)
    out_default = tmp_path / "default-on.yaml"
    assert _run_mapper(base, out_default).returncode == 0

    # Valid raised operator tunable passes and renders into values.yaml.
    raised = {**base, "ZOWE_MCP_TIMEOUT_S": "30"}
    out_raised = tmp_path / "raised.yaml"
    res = _run_mapper(raised, out_raised)
    assert res.returncode == 0, res.stderr
    parsed = yaml.safe_load(out_raised.read_text(encoding="utf-8"))
    assert parsed["tunables"]["agent"]["ZOWE_MCP_TIMEOUT_S"] == 30.0

    # With z/OS reads off, unwired bridge/agent mismatch values are inert and do not alter rendered values.
    off_base = {**base, "ZOS_READ_ENABLED": "false"}
    off_with_bad = {**off_base, "ZOWE_MCP_MAX_BYTES": "65536", "MCP_FTP_SPOOL_STREAM_MAX_S": "99"}
    out_off_a, out_off_b = tmp_path / "off-a.yaml", tmp_path / "off-b.yaml"
    assert _run_mapper(off_base, out_off_a).returncode == 0
    assert _run_mapper(off_with_bad, out_off_b).returncode == 0
    assert out_off_a.read_bytes() == out_off_b.read_bytes()


@pytest.mark.parametrize(
    ("extra", "expected_fragment"),
    [
        (
            {"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": 65536}}},
            "ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES",
        ),
        (
            {"zosRead": {"ftp": {"maxBytes": 131072}}, "tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": 131072}}},
            "zosRead.ftp.maxBytes and zosRead.ftp.spoolStreamMaxSeconds are not wired to rag-mcp-ftp",
        ),
        (
            {"zosRead": {"ftp": {"maxBytes": 524288}}, "tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": 524288}}},
            "zosRead.ftp.maxBytes and zosRead.ftp.spoolStreamMaxSeconds are not wired to rag-mcp-ftp",
        ),
        (
            {"zosRead": {"ftp": {"spoolStreamMaxSeconds": 5}}, "tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": 6}}},
            "zosRead.ftp.maxBytes and zosRead.ftp.spoolStreamMaxSeconds are not wired to rag-mcp-ftp",
        ),
        (
            {"zosRead": {"ftp": {"spoolStreamMaxSeconds": 15}}},
            "zosRead.ftp.maxBytes and zosRead.ftp.spoolStreamMaxSeconds are not wired to rag-mcp-ftp",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": True}}},
            "ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": "+Inf"}}},
            "ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": 262144.5}}},
            "ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": None}}},
            "ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": 8}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": 8.0}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": 6}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": True}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": "+Inf"}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": "NaN"}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
        (
            {"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": None}}},
            "MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S",
        ),
    ],
)
def test_helm_render_refuses_mismatched_zos_bridge_agent_bounds(
    extra: dict[str, Any], expected_fragment: str
) -> None:
    """Helm template guard fails closed on unrendered bridge overrides, bad types/inf and tight agent bounds."""
    schema_res = _helm_render(_zos_chart_values(extra), skip_schema=False)
    assert schema_res.returncode != 0

    tmpl_res = _helm_render(_zos_chart_values(extra), skip_schema=True)
    assert tmpl_res.returncode != 0
    assert expected_fragment in tmpl_res.stderr


def test_helm_render_accepts_valid_zos_overrides_and_keeps_valid_renders_clean() -> None:
    """Valid ZOWE_MCP_TIMEOUT_S reaches rag-agent and the bridge's call deadline, while rag-mcp-ftp stays on fixed 262144-byte / 8.0 s defaults."""
    default_on = _helm_render(_zos_chart_values())
    assert default_on.returncode == 0, default_on.stderr
    # The bridge's call deadline is the agent's wait: its default when the tunable is unset.
    default_docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(default_on.stdout) if d}
    default_bridge = env_map(default_docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert default_bridge["MCP_FTP_CALL_TIMEOUT_S"]["value"] == f"{Settings.model_fields['zowe_mcp_timeout_s'].default:g}"

    raised = run_new_template(_zos_chart_values({"tunables": {"agent": {"ZOWE_MCP_TIMEOUT_S": 30}}}))
    assert env_map(raised["Deployment", "rag-agent"])["ZOWE_MCP_TIMEOUT_S"]["value"] == "30"
    bridge_env = env_map(raised["Deployment", "rag-mcp-ftp"], "bridge")
    # A call's total deadline is the agent's wait, rendered from the one tunable.
    assert bridge_env["MCP_FTP_CALL_TIMEOUT_S"]["value"] == "30"
    assert "MCP_FTP_MAX_BYTES" not in bridge_env
    assert "MCP_FTP_SPOOL_STREAM_MAX_S" not in bridge_env

    # Agent-only raised byte cap (>= fixed bridge 262144) passes the template guard and renders into rag-agent.
    raised_cap = _helm_render(
        _zos_chart_values({"tunables": {"agent": {"ZOWE_MCP_MAX_BYTES": 524288, "ZOWE_MCP_TIMEOUT_S": 30}}}),
        skip_schema=True,
    )
    assert raised_cap.returncode == 0, raised_cap.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(raised_cap.stdout) if d}
    assert env_map(docs["Deployment", "rag-agent"])["ZOWE_MCP_MAX_BYTES"]["value"] == "524288"
    assert env_map(docs["Deployment", "rag-agent"])["ZOWE_MCP_TIMEOUT_S"]["value"] == "30"


# ---------------------------------------------------------------------------
# 2. Agent <-> Splunk / GitLab gateways
# ---------------------------------------------------------------------------


def test_agent_and_team_gateways_timeouts_caps_and_concurrency_link() -> None:
    """Agent tool-research defaults align with Splunk and GitLab gateway limits and chart replicas."""
    chart_defaults = yaml.safe_load(VALUES_YAML.read_text(encoding="utf-8"))
    replicas = int(chart_defaults["replicaCount"])

    # Splunk timeouts & caps
    splunk_agent_timeout = Settings.model_fields["tool_research_splunk_timeout_s"].default
    splunk_gw_timeout = splunk_file.LIMIT_DEFAULTS["tool_timeout_s"]
    splunk_backend_timeout = gw_splunk.SplunkBackend.__dataclass_fields__["timeout_s"].default
    assert splunk_agent_timeout >= splunk_gw_timeout > splunk_backend_timeout
    assert splunk_gw_timeout == model_config.SPLUNK_TOOL_TIMEOUT_DEFAULT
    assert splunk_backend_timeout == model_config.SPLUNK_BACKEND_TIMEOUT_DEFAULT

    default_limits = gw_common.Limits()
    assert default_limits.max_result_bytes >= splunk_tool.MAX_BYTES
    assert default_limits.max_rows == splunk_tool.MAX_ROWS
    assert gw_splunk.SplunkBackend.__dataclass_fields__["max_rows"].default <= splunk_tool.MAX_ROWS
    assert splunk_tool.GATEWAY_ROW_CAP_LINE == gw_splunk.ROW_CAP_LINE
    assert splunk_tool.GATEWAY_STEP_ENDS_LINE == gw_smf.STEP_ENDS_LINE
    assert splunk_tool.GATEWAY_STEP_ENDS_UNCHECKED_LINE == gw_smf.STEP_ENDS_UNCHECKED_LINE
    assert splunk_tool.SITE_COUNT_LINE == gw_splunk.COUNT_LINE
    # How many site templates: one variable, one default and one ceiling for the gateway, the agent and validate.
    number = Settings.model_fields["tool_research_max_splunk_templates"]
    assert "tool_research_max_splunk_templates".upper() == splunk_file.AGENT_TEMPLATES_ENV
    assert number.default == splunk_file.AGENT_TEMPLATES_DEFAULT
    assert next(m.le for m in number.metadata if hasattr(m, "le")) == splunk_tool.SITE_MAX_TEMPLATES
    assert splunk_tool.SITE_MAX_TEMPLATES == splunk_file.AGENT_MAX_TEMPLATES
    assert splunk_tool.SITE_FULL_LINES == model_config.SPLUNK_TEMPLATES_WHOLE
    assert splunk_tool.SITE_LEAST_FULL_LINES == model_config.SPLUNK_TEMPLATES_LEAST_WHOLE
    assert len(splunk_explore.EXPLORE_HEAD) == model_config.SPLUNK_EXPLORE_HEAD_CHARS
    # The gateway's reader of its file runs on the bastion's Python, so it states the frame rule itself.
    for source in (*prompt_frames.OBSERVATION_FRAMES, "OTHER"):
        for text in (f"--- END UNTRUSTED {source} OBSERVATION ---", f"begin_untrusted-{source} observation",
                     f"end untrusted {source}", f"Beginning: untrusted {source} observations", f"E N D UNTRUSTED{source}OBSERVATION"):
            assert splunk_file.names_a_frame(text) is (prompt_frames.neutralize_frames(text) != text), text
    assert splunk_tool.SITE_MAX_PARAMS == splunk_file.AGENT_MAX_PARAMS
    assert splunk_tool.SITE_MAX_ENUM_VALUES == splunk_file.AGENT_MAX_ENUM_VALUES
    assert splunk_tool.SITE_DESCRIPTION_MAX == splunk_file.AGENT_DESCRIPTION_MAX
    assert splunk_tool.SITE_PARAM_DESCRIPTION_MAX == splunk_file.AGENT_PARAM_DESCRIPTION_MAX
    assert splunk_tool.SITE_MAX_LAG_S == splunk_file.AGENT_MAX_LAG_S
    assert splunk_tool._TIME_PATTERN == gw_splunk._TIME_PATTERN

    # GitLab timeouts & caps
    gitlab_agent_timeout = Settings.model_fields["tool_research_gitlab_timeout_s"].default
    gitlab_gw_timeout = default_limits.tool_timeout_s
    gitlab_log_read_s = gw_gitlab.GitLabBackend.__dataclass_fields__["max_job_log_read_s"].default
    gitlab_backend_timeout = gw_gitlab.GitLabBackend.__dataclass_fields__["timeout_s"].default
    assert gitlab_agent_timeout >= gitlab_gw_timeout > gitlab_log_read_s
    assert gitlab_gw_timeout > gitlab_backend_timeout
    assert gitlab_gw_timeout == model_config.GITLAB_TOOL_TIMEOUT_DEFAULT
    assert gitlab_log_read_s == model_config.GITLAB_JOB_LOG_READ_DEFAULT
    assert gw_gitlab.LONG_TEXT_LIMIT_DEFAULTS["max_result_bytes"] >= gitlab_tool.MAX_BYTES
    assert gitlab_tool.TOOLS == gw_gitlab.AGENT_TOOLS
    assert gitlab_tool.GATEWAY_LINE_RE.pattern == gw_gitlab._MARKER_LOOKALIKE_RE.pattern

    # Default per-pod in-flight caps across chart replicas fit each gateway's agent concurrency cap.
    assert Settings.model_fields["tool_research_splunk_in_flight"].default * replicas <= (
        gw_splunk.AGENT_LIMITS["max_concurrent_per_user"]
    )
    assert Settings.model_fields["tool_research_gitlab_in_flight"].default * replicas <= (
        gw_gitlab.AGENT_LIMITS["max_concurrent_per_user"]
    )


def test_rendered_agent_and_gateway_overrides_preserve_service_secret_and_timeout_links() -> None:
    """Rendered chart wires matching URLs, Secrets and aligned timeout overrides across pods."""
    splunk_cfg = json.dumps(
        {
            "gateway": "splunk",
            "limits": {"tool_timeout_s": 75},
            "backend": {
                "base_url": "https://splunk.example.invalid:8089",
                "ca_file": model_config.SPLUNK_GATEWAY_CA_PATH,
                "allowed_indexes": ["main"],
                "timeout_s": 50,
                "templates": [{"name": "errors", "description": "Errors.", "indexes": ["main"], "search": "error"}],
            },
        }
    )
    gitlab_cfg = json.dumps(
        {
            "gateway": "gitlab",
            "limits": {"tool_timeout_s": 45},
            "backend": {
                "base_url": "https://gitlab.example.invalid",
                "ca_file": model_config.GITLAB_GATEWAY_CA_PATH,
                "allowed_groups": ["team"],
                "max_job_log_read_s": 20,
            },
        }
    )
    values = _owui_values()
    merge_values(
        values,
        {
            "models": {
                "reasoning": {
                    "baseUrl": "http://llm.example.invalid/v1",
                    "model": "reasoner",
                }
            },
            "gateway": {"apiKeySecretName": "gw-keys"},
            "route": {"timeoutSeconds": 400, "destinationCA": FAKE_CA},
            "teamTools": {
                "model": {"egress": {"cidrs": ["198.51.100.1/32"], "port": 443}},
                "splunk": {
                    "enabled": True,
                    "authMode": "bearer",
                    "secretName": "splunk-gw-secret",
                    "config": splunk_cfg,
                    "caBundle": VALID_PEM_CA,
                    "splunkEgress": {"cidrs": ["192.0.2.20/32"], "port": 8089},
                },
                "gitlab": {
                    "enabled": True,
                    "authMode": "bearer",
                    "secretName": "gitlab-gw-secret",
                    "config": gitlab_cfg,
                    "caBundle": VALID_PEM_CA,
                    "gitlabEgress": {"cidrs": ["192.0.2.30/32"], "port": 443},
                },
            },
            "toolResearch": {
                "enabled": True,
                "tools": ["splunk_search", "read_file", "read_job_log"],
                "pipeSecret": {"secretName": "tr-pipe-secret"},
                "auditKey": {"secretName": "tr-audit-key", "key": "audit-key"},
                "splunk": {
                    "secretName": "tr-splunk-agent-secret",
                    "pacedCheck": True,
                    "smf": {
                        "smf30": {
                            "index": "main",
                            "sourcetype": "smf30",
                            "retention_days": 30,
                            "job": "job",
                            "step": "step",
                            "procstep": "procstep",
                            "program": "program",
                            "completion": "completion",
                            "abend": "abend",
                            "subtype": "subtype",
                        }
                    },
                },
                "gitlab": {"secretName": "tr-gitlab-agent-secret"},
            },
            "tunables": {
                "agent": {
                    "TOOL_RESEARCH_DEADLINE_S": 360,
                    "TOOL_RESEARCH_SPLUNK_TIMEOUT_S": 75,
                    "TOOL_RESEARCH_GITLAB_TIMEOUT_S": 45,
                    "SPLUNK_TOOL_GROUPS": "team-users,team-admins",
                    "GITLAB_TOOL_GROUPS": "team-users,team-admins",
                }
            },
            "groupStatement": {"secretName": "rag-group-statement"},
        },
    )
    docs = run_new_template(values)
    agent_env = env_map(docs["Deployment", "rag-agent"])
    splunk_env = env_map(docs["Deployment", "rag-splunk-gateway"], "gateway")
    gitlab_env = env_map(docs["Deployment", "rag-gitlab-gateway"], "gateway")

    splunk_port = docs["Service", "rag-splunk-gateway"]["spec"]["ports"][0]["port"]
    gitlab_port = docs["Service", "rag-gitlab-gateway"]["spec"]["ports"][0]["port"]
    assert agent_env["TOOL_RESEARCH_SPLUNK_URL"]["value"] == f"http://rag-splunk-gateway:{splunk_port}"
    assert agent_env["TOOL_RESEARCH_GITLAB_URL"]["value"] == f"http://rag-gitlab-gateway:{gitlab_port}"
    assert agent_env["TOOL_RESEARCH_SPLUNK_SECRET"]["valueFrom"] == splunk_env["SPLUNK_GATEWAY_AGENT_SECRET"]["valueFrom"]
    assert agent_env["TOOL_RESEARCH_GITLAB_SECRET"]["valueFrom"] == gitlab_env["GITLAB_GATEWAY_AGENT_SECRET"]["valueFrom"]

    rendered_splunk = json.loads(docs["ConfigMap", "rag-splunk-gateway"]["data"]["config.json"])
    rendered_gitlab = json.loads(docs["ConfigMap", "rag-gitlab-gateway"]["data"]["config.json"])
    assert float(agent_env["TOOL_RESEARCH_SPLUNK_TIMEOUT_S"]["value"]) >= rendered_splunk["limits"]["tool_timeout_s"]
    assert rendered_splunk["limits"]["tool_timeout_s"] > rendered_splunk["backend"]["timeout_s"]
    assert float(agent_env["TOOL_RESEARCH_GITLAB_TIMEOUT_S"]["value"]) >= rendered_gitlab["limits"]["tool_timeout_s"]
    assert rendered_gitlab["limits"]["tool_timeout_s"] > rendered_gitlab["backend"]["max_job_log_read_s"]


# ---------------------------------------------------------------------------
# 3. Open WebUI Docs Pipe <-> Agent
# ---------------------------------------------------------------------------


def test_docs_pipe_caps_headers_timeouts_and_route_link_to_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pipe defaults, Valve bounds, emitted headers, timeouts and route match the agent."""
    valves = docs_pipe.Pipe.Valves()
    chart_defaults = yaml.safe_load(VALUES_YAML.read_text(encoding="utf-8"))

    # Image and body defaults + bounds match Settings.
    assert Settings.model_fields["chat_image_max_bytes"].default == docs_pipe.DEFAULT_MAX_IMAGE_BYTES
    assert Settings.model_fields["chat_image_max_count"].default == docs_pipe.DEFAULT_MAX_IMAGES
    assert Settings.model_fields["chat_max_body_chars"].default == docs_pipe.DEFAULT_MAX_BODY_CHARS
    for valve_name, setting_name in (
        ("MAX_IMAGE_BYTES", "chat_image_max_bytes"),
        ("MAX_IMAGES", "chat_image_max_count"),
        ("MAX_BODY_CHARS", "chat_max_body_chars"),
    ):
        for bound in ("ge", "le"):
            assert _field_bound(docs_pipe.Pipe.Valves, valve_name, bound) == _field_bound(
                Settings, setting_name, bound
            )

    # Header names and real producer-to-consumer header round-trip.
    assert docs_pipe.ZOS_AUDIT_HEADER.lower().encode("ascii") == live_state.AUDIT_TAG_HEADER
    assert docs_pipe.ZOS_PIPE_SECRET_HEADER.lower().encode("ascii") == live_state.PIPE_SECRET_HEADER
    assert docs_pipe._PIPE_SECRET.pattern == live_state._PIPE_SECRET_RE.pattern

    monkeypatch.setenv(docs_pipe.ZOS_AUDIT_ENV, "true")
    monkeypatch.setenv(docs_pipe.ZOS_AUDIT_KEY_ENV, AUDIT_KEY)
    monkeypatch.setenv(docs_pipe.ZOS_PIPE_SECRET_ENV, PIPE_SECRET)
    monkeypatch.setenv(docs_pipe.TOOL_RESEARCH_SECRET_ENV, ENTRY_SECRET)
    ordinary_headers = docs_pipe._audit_headers({"id": "operator-42"})
    assert ordinary_headers is not None
    raw_ordinary = [(k.encode("ascii"), v.encode("ascii")) for k, v in ordinary_headers.items()]
    zos_settings = Settings(zowe_mcp_enabled=True, zowe_mcp_pipe_secret=PIPE_SECRET)
    assert live_state.entry_tag("zos_read", zos_settings, raw_ordinary) == ordinary_headers[docs_pipe.ZOS_AUDIT_HEADER]

    tr_headers = docs_pipe._tool_research_headers({"id": "operator-42"}, ordinary_headers)
    assert tr_headers is not None
    raw_tr = [(k.encode("ascii"), v.encode("ascii")) for k, v in tr_headers.items()]
    tr_settings = Settings(
        tool_research_enabled=True,
        tool_research_entry_secret=ENTRY_SECRET,
        request_deadline_s=270.0,
    )
    assert live_state.entry_tag("tool_research", tr_settings, raw_tr) == tr_headers[docs_pipe.ZOS_AUDIT_HEADER]
    # Neither gate takes the other's secret.
    assert live_state.entry_tag("zos_read", zos_settings, raw_tr) is None
    assert live_state.entry_tag("tool_research", tr_settings, raw_ordinary) is None

    # Timeout ordering and endpoint path.
    assert Settings.model_fields["answer_timeout_s"].default == valves.TIMEOUT_S
    assert valves.TIMEOUT_S >= float(chart_defaults["route"]["timeoutSeconds"]) > float(
        chart_defaults["requestDeadlineSeconds"]
    )
    chat_routes = [
        r for r in agent_app.app.routes if getattr(r, "path", None) == docs_pipe.CHAT_PATH
    ]
    assert chat_routes and "POST" in getattr(chat_routes[0], "methods", set())


def test_rendered_openwebui_and_agent_wiring_agree_on_url_images_and_secrets() -> None:
    """Rendered Open WebUI and agent Deployments carry matching service URL, image caps and Secrets."""
    docs = run_new_template(
        _zos_chart_values(
            {
                "models": {"reasoning": {"chatImagesEnabled": True}},
                "toolResearch": {
                    "enabled": True,
                    "tools": ["dataset_read"],
                    "pipeSecret": {"secretName": "tr-pipe-secret"},
                },
            }
        )
    )
    agent_env = env_map(docs["Deployment", "rag-agent"])
    owui_env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    agent_port = docs["Service", "rag-agent"]["spec"]["ports"][0]["port"]

    assert f"http://rag-agent:{agent_port}" == docs_pipe.Pipe.Valves().AGENT_URL
    assert owui_env["RAG_CHAT_IMAGES"]["value"] == agent_env["CHAT_IMAGES_ENABLED"]["value"] == "true"
    assert int(owui_env["RAG_FILE_MAX_SIZE"]["value"]) * 1048576 == docs_pipe.DEFAULT_MAX_IMAGE_BYTES
    assert int(owui_env["RAG_FILE_MAX_COUNT"]["value"]) == docs_pipe.DEFAULT_MAX_IMAGES
    assert owui_env["RAG_ZOS_AUDIT_TAG"]["value"] == agent_env["ZOWE_MCP_ENABLED"]["value"] == "true"
    assert owui_env["RAG_ZOS_PIPE_SECRET"]["valueFrom"] == agent_env["ZOWE_MCP_PIPE_SECRET"]["valueFrom"]
    assert (
        owui_env["RAG_TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"]
        == agent_env["TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"]
    )


def _models_yaml(*indexes: int) -> str:
    """A models file of these models of tests/test_served_models.py, every field of the file set."""
    document: dict[str, Any] = {}
    for index in indexes:
        entry: dict[str, Any] = {"label": f"Model: {index}"}
        for key, text in served_model(index).items():
            field = OPERATOR_KEYS_BY_NAME[key]
            *groups, leaf = field.model_field.split(".")
            place = entry
            for group in groups:
                place = place.setdefault(group, {})
            kind = field.key_type
            place[leaf] = (json.loads(text) if kind in ("int", "bool", "float") or field.model_form == "mapping" else
                           [name for name in text.split(",") if name != "none"] if field.model_items else text)
        document[f"m{index}"] = entry
    # High is the last one's, where there are several.
    levels = {"levels": {"high": {"model": f"m{indexes[-1]}", "plan_steps": 5}}} if len(indexes) > 1 else {}
    return yaml.safe_dump({"models": document, **levels}, sort_keys=False)


def _resolved_models(tmp_path: Path) -> dict[str, str]:
    """What common.sh exports for the models.yaml in this directory."""
    assigned = models_file.assignments(str(tmp_path / "airgap.env"), "models.yaml", {}, [])
    return dict(word.split("=", 1) for word in shlex.split(assigned) if "=" in word)


def _deployed_models(tmp_path: Path, *indexes: int) -> tuple[dict[str, Settings], dict[str, Any], dict[str, Any]]:
    """The models file through common.sh's resolver, the mapper and helm: each served model's
    Settings as the agent builds them, and the two pods' environments."""
    (tmp_path / "models.yaml").write_text(_models_yaml(*indexes), encoding="utf-8")
    env = _resolved_models(tmp_path)
    base = {key: value for key, value in _base_zos_env(tmp_path).items() if not key.startswith("ZOS_")}
    out = tmp_path / "values.yaml"
    mapped = _run_mapper({**base, "LLM_BASE_URL": "http://gateway:4000/v1", "TOOL_RESEARCH_ENABLED": "true",
                          "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_PIPE_SECRET": "mode-secret",
                          "TOOL_RESEARCH_AUDIT_SECRET": "mode-audit", "RESEARCH_MODE_ENABLED": "true", **env}, out)
    assert mapped.returncode == 0, mapped.stderr
    shown = _helm_render(yaml.safe_load(out.read_text(encoding="utf-8")))
    assert shown.returncode == 0, shown.stderr
    docs = {(doc["kind"], doc["metadata"]["name"]): doc for doc in yaml.safe_load_all(shown.stdout) if doc}
    agent_env = env_map(docs["Deployment", "rag-agent"])
    first = Settings(_env_file=None, **{
        name.lower(): item["value"] for name, item in agent_env.items()
        if "value" in item and name.lower() in Settings.model_fields})
    models = {name: found.model_copy(update={"llm_models": "", "llm_levels": ""}) for name, found in (
        (first.llm_model_id, first), *((name, found) for name, (_, found) in other_model_settings(first).items()))}
    return models, agent_env, env_map(docs["Deployment", "rag-openwebui"], "openwebui")


def test_each_model_of_the_models_file_is_deployed_as_when_it_is_the_only_one(tmp_path, monkeypatch) -> None:
    """One to the most models, another order, one taken from the middle: the agent gives each the
    Settings it has alone, Open WebUI lists the same three levels, and a level that names a model is
    that model's at the agent and in the Pipe."""
    alone = {}
    for index in range(5):
        models, agent_env, owui_env = _deployed_models(tmp_path, index)
        assert {"LLM_MODELS", "LLM_LEVELS"}.isdisjoint(agent_env) and "RAG_LEVELS" not in owui_env
        alone.update(models)
    monkeypatch.delenv("RAG_LEVELS", raising=False)
    entries = docs_pipe.Pipe().pipes()
    for served in ((1, 0), (0, 1, 2), (4, 3, 2, 1, 0), (4, 3, 1, 0)):
        models, agent_env, owui_env = _deployed_models(tmp_path, *served)
        assert list(models) == [f"m{index}" for index in served]
        assert models == {name: alone[name] for name in models}
        monkeypatch.setenv("RAG_LEVELS", owui_env["RAG_LEVELS"]["value"])
        assert docs_pipe.Pipe().pipes() == entries
        last = served[-1]
        levels = configured_levels(
            Settings(_env_file=None, llm_model_id=f"m{served[0]}", llm_levels=agent_env["LLM_LEVELS"]["value"]), models)
        assert {name: (level.model, level.effort, level.plan_steps) for name, level in levels.items()} == {
            "low": (None, "quick", 2), "medium": (None, "standard", None), "high": (f"m{last}", "thorough", 5)}
        # The proof goes with every call, also where the first model has no tool: the agent decides by model.
        assert owui_env["RAG_TOOL_RESEARCH"]["value"] == "true"
        # One model that reads images turns Open WebUI's part on; the Pipe judges each entry.
        assert owui_env["RAG_CHAT_IMAGES"]["value"] == ("true" if served[0] % 2 else "false")
        assert docs_pipe.other_levels() == {"high": {"images": bool(last % 2), "compact_at": 32_000 + last}}
        # The Pipe and the agent hold a chat to the same threshold and size, for each model.
        monkeypatch.setenv("RAG_CHAT_COMPACT_AT_TOKENS", owui_env["RAG_CHAT_COMPACT_AT_TOKENS"]["value"])
        for entry, index in (("quick", served[0]), ("standard", served[0]), ("thorough", last)):
            assert docs_pipe.chat_limits(f"docs.{entry}", 131_072) == (
                8 * (32_000 + max(served[0], last)), 131_072, 32_000 + index)


@pytest.mark.parametrize("model, own, says", [
    ("b", "reasoning: {efforts: [low, medium]}, planning: {tool_effort: high}", "TOOL_RESEARCH_PLAN_EFFORT"),
    ("b", "reasoning: {efforts: [low, medium], thorough: high}",
     "LLM_REASONING_EFFORT_THOROUGH must be one of LLM_REASONING_EFFORTS"),
    # The site allows dataset_read (z/OS reads are on) and lists no tool for tool research.
    ("b", "modes: [coding, research]", "modes (LLM_MODES) names research, which this site has off (RESEARCH_MODE_ENABLED)"),
    # A model that is not served is held to the same rules.
    ("b", "enabled: false, reasoning: {thorough: high}",
     "LLM_REASONING_EFFORT_THOROUGH must be one of LLM_REASONING_EFFORTS"),
    ("b", "tools: [dataset_read, splunk_search]",
     "tools (LLM_TOOLS) names splunk_search, which this site does not allow"),
    # The first model's settings are the ordinary keys, and a deploy may run without validate.
    ("a", "reasoning: {quick: high}", "LLM_REASONING_EFFORT_QUICK must be one of LLM_REASONING_EFFORTS"),
    ("a", "modes: [research]", "modes (LLM_MODES) names research, which this site has off (RESEARCH_MODE_ENABLED)"),
    ("a", "tools: [splunk_search]", "tools (LLM_TOOLS) names splunk_search, which this site does not allow"),
])
def test_a_rule_between_keys_holds_for_every_model_and_names_the_one_that_breaks_it(tmp_path, model, own, says) -> None:
    (tmp_path / "models.yaml").write_text("models:\n" + "".join(
        f"  {name}: {{model: x, window: 1048576{', ' + own if name == model else ''}}}\n" for name in "ab"),
        encoding="utf-8")
    env = _resolved_models(tmp_path)
    out = tmp_path / "values.yaml"
    done = _run_mapper({**_base_zos_env(tmp_path), "LLM_BASE_URL": "http://gateway:4000/v1", **env}, out,
                       "--without-ingest-job")
    assert done.returncode == 1 and done.stderr.startswith("FAIL: " + ("models.b: " if model == "b" else "") + says)
    assert not out.exists()


# --- A user's groups, from Open WebUI's table to the agent (docs/agent.md#user-groups) ---

STATEMENT_KEY = "statement_key_0123456789abcdef0123456789"
NOW = 1_800_000_000.0


class _GroupTable:
    """Open WebUI v0.13.4's `models.groups.Groups` as the Pipe reads it: who is in what."""

    def __init__(self, members: dict[str, list[str]], *, other: tuple[str, ...] = (),
                 fails: Exception | None = None) -> None:
        self.members, self.other, self.fails = members, other, fails

    async def get_groups_by_member_id(self, user_id: str) -> list[Any]:
        if self.fails is not None:
            raise self.fails
        return [SimpleNamespace(name=name) for name in self.members.get(user_id, [])]

    async def get_all_groups(self) -> list[Any]:
        names = [name for groups in self.members.values() for name in groups]
        return [SimpleNamespace(name=name) for name in (*dict.fromkeys(names), *self.other)]


def _stated(monkeypatch: pytest.MonkeyPatch, table: _GroupTable, *, at: float = NOW,
            key: str = STATEMENT_KEY, user: object = None) -> httpx.Request:
    """The request the docs Pipe sends for the signed-in user u1, made at `at` on its own clock."""
    module = ModuleType("open_webui.models.groups")
    module.Groups = table  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "open_webui", ModuleType("open_webui"))
    monkeypatch.setitem(sys.modules, "open_webui.models", ModuleType("open_webui.models"))
    monkeypatch.setitem(sys.modules, "open_webui.models.groups", module)
    monkeypatch.setenv(docs_pipe.GROUP_KEY_ENV, key)
    monkeypatch.setenv(docs_pipe.ZOS_AUDIT_ENV, "true")
    monkeypatch.setenv(docs_pipe.ZOS_AUDIT_KEY_ENV, "a" * 32)
    monkeypatch.setattr(docs_pipe.time, "time", lambda: at)
    fake = FakeAgent()
    run_pipe(fake, user=user or {"id": "u1", "groups": ["claimed"]},
             metadata={"groups": ["claimed"]}, body_extra={"groups": ["claimed"]})
    return fake.requests[0]


def _checked(statements: user_groups.GroupStatements, request: httpx.Request, *,
             path: str | None = None, body: bytes | None = None, waited_s: float = 0.0,
             copies: int = 1, audit_tag: str | None = None) -> user_groups.UserGroups:
    if audit_tag is not None:
        assert request.headers["x-zos-audit-tag"] != audit_tag
        request.headers["x-zos-audit-tag"] = audit_tag
    return statements.of(request.headers.raw * copies, path or request.url.path,
                         request.content if body is None else body, waited_s=waited_s)


def _statements(at: float = NOW, **keys: str) -> user_groups.GroupStatements:
    return user_groups.GroupStatements(**{"key": STATEMENT_KEY, **keys}, clock=lambda: at)


def test_the_signed_in_users_groups_reach_the_agent_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Names keep their script, commas and blanks; the same question asked twice is stated twice.
    What the user can write (body, metadata) states nothing."""
    names = ["צוות אחסון", "Storage, East = 2", " two  blanks ", "Équipe Réseau"]
    table = _GroupTable({"u1": names, "u2": ["Someone else's"]})
    statements = _statements()
    for _ in range(2):
        request = _stated(monkeypatch, table)
        assert _checked(statements, request) == user_groups.UserGroups(frozenset(names))
    assert "u1" not in str(request.headers)


@pytest.mark.parametrize("table,cause", [
    (_GroupTable({}, fails=RuntimeError("database is locked")), "lookup_failed"),
    (_GroupTable({"u1": ["Storage"]}, other=("Storage",)), "ambiguous_name"),
    (_GroupTable({"u1": [f"צוות {n:04}" for n in range(500)]}), "too_long"),
], ids=["database-error", "two-groups-of-one-name", "list-over-the-header"])
def test_groups_the_pipe_cannot_state_whole_are_none_with_a_cause(
    monkeypatch: pytest.MonkeyPatch, table: _GroupTable, cause: str
) -> None:
    found = _checked(_statements(), _stated(monkeypatch, table))
    assert found == user_groups.UserGroups(cause=cause)
    assert not found  # "if user_groups" is no way in


@pytest.mark.parametrize("agent,seen,cause", [
    ({}, {"path": "/v1/chat/completions"}, "signature"),
    ({}, {"body": b"{}"}, "signature"),
    ({}, {"audit_tag": "f" * 64}, "signature"),
    ({"key": STATEMENT_KEY[::-1]}, {}, "signature"),
    ({}, {"copies": 2}, "malformed"),
    # The Pipe's clock behind and ahead of the agent's: 60 s either way.
    ({"at": NOW + 61}, {}, "clock"),
    ({"at": NOW - 61}, {}, "clock"),
    ({"at": NOW - 60}, {}, None),
    # Waiting for a slot does not age a statement; an endless wait does.
    ({"at": NOW + 130}, {"waited_s": 100.0}, None),
    ({"at": NOW + 700}, {"waited_s": 700.0}, "late"),
    # A rotation: the agent already holds the new key and still takes the old.
    ({"key": STATEMENT_KEY[::-1], "previous": STATEMENT_KEY}, {}, None),
], ids=["other-route", "other-body", "other-audit-tag", "other-key", "two-headers", "pipe-behind", "pipe-ahead", "pipe-ahead-within",
        "queued", "queued-too-long", "previous-key"])
def test_a_group_statement_serves_its_own_request_only(
    monkeypatch: pytest.MonkeyPatch, agent: dict[str, Any], seen: dict[str, Any], cause: str | None
) -> None:
    found = _checked(_statements(**agent), _stated(monkeypatch, _GroupTable({"u1": ["Storage"]})), **seen)
    assert found == user_groups.UserGroups(frozenset() if cause else frozenset({"Storage"}), cause)


def test_a_used_group_statement_is_refused_until_it_has_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when the store is full: a new statement is then refused, and no used one is forgotten."""
    monkeypatch.setattr(user_groups, "USED_MAX", 1)
    clock = [NOW]
    statements = user_groups.GroupStatements(STATEMENT_KEY, clock=lambda: clock[0])
    table = _GroupTable({"u1": ["Storage"]})
    first, second = _stated(monkeypatch, table), _stated(monkeypatch, table)
    assert _checked(statements, first).names
    assert _checked(statements, second).cause == "store_full"
    clock[0] = NOW + 600  # a copy that arrived in time and waited for a slot
    assert _checked(statements, first, waited_s=590.0).cause == "used"
    clock[0] = NOW + 661
    assert _checked(statements, _stated(monkeypatch, table, at=clock[0])).names


# --- The caller's model key, from Open WebUI's pod to the agent (docs/agent.md#caller-model-keys) ---


@pytest.fixture
def served(tmp_path: Path) -> Any:
    """`serve(name)`: the agent's two listeners around an app that records what reached it, with a
    certificate for `name`; returns the server and the record."""
    running: list[tuple[Any, threading.Thread]] = []

    def serve(name: str) -> tuple[Any, list[tuple[str, bool, str | None]]]:
        write_certificate(tmp_path, name)
        reached: list[tuple[str, bool, str | None]] = []

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return
            headers = {k.decode(): v.decode() for k, v in scope["headers"]}
            reached.append((scope["path"], scope.get(caller_key.TLS_SCOPE_KEY) is True, headers.get("x-model-key")))
            while (await receive()).get("more_body"):
                pass
            chat = scope["path"] == docs_pipe.CHAT_PATH
            reply = FakeAgent().handler(httpx.Request("POST", "http://agent")).content if chat else b"{}"
            await send({"type": "http.response.start", "status": 200 if chat else 201,
                        "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "body": reply})

        server = agent_serve.build_server(app, tmp_path, host="127.0.0.1", http_port=0, tls_port=0)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        running.append((server, thread))
        deadline = time.monotonic() + 10
        while len(server.servers if server.started else ()) < 2:
            assert time.monotonic() < deadline, "the agent's listeners did not start"
            time.sleep(0.01)
        return server, reached

    yield serve
    for server, thread in running:
        server.should_exit = True
        thread.join(10)
        assert not thread.is_alive()


@pytest.mark.parametrize("name,works", [("localhost", True), ("rag-agent.docs.svc", False)],
                         ids=["its-own-name", "another-name"])
def test_a_model_key_and_a_rating_reach_the_agent_over_tls_verified_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: Any, name: str, works: bool
) -> None:
    """The real Pipe, Action, sockets and server. A certificate for another name gets no request."""
    server, reached = served(name)
    port = server.servers[1].sockets[0].getsockname()[1]
    monkeypatch.setenv("RAG_AGENT_TLS_URL", f"https://localhost:{port}")
    monkeypatch.setenv("ENABLE_VALVE_ENCRYPTION", "true")
    pipe_file = fresh_docs_pipe()
    for module in (pipe_file, rating_action):
        monkeypatch.setattr(module, "SERVICE_CA", str(tmp_path / "tls.crt"))
    key = "sk-canary-user-key-Q7xx81"
    user = {"id": "u1", "valves": pipe_file.Pipe.UserValves(MODEL_KEY=key),
            "settings": {"functions": {"valves": {"mainframe_rag_docs": "g" * 160}}}}
    content, _ = run_pipe(None, pipe=pipe_file.Pipe(), user=user,
                          body_extra={"model": "mainframe_rag_docs.standard"})
    _, emitted, _ = run_action(None, "up")
    assert reached == ([(docs_pipe.CHAT_PATH, True, key), ("/v1/feedback", True, None)] if works else [])
    assert (content == pipe_file.UNREACHABLE) is not works and key not in content
    assert emitted[-1]["data"]["type"] == ("success" if works else "error")


def test_the_plain_listener_marks_no_request_as_tls(served: Any) -> None:
    """Whatever the client claims: a forwarded scheme is not the TLS listener."""
    server, reached = served("localhost")
    port = server.servers[0].sockets[0].getsockname()[1]
    httpx.post(f"http://127.0.0.1:{port}/v1/chat", headers={"x-forwarded-proto": "https"}, trust_env=False)
    assert reached == [("/v1/chat", False, None)]


# ---------------------------------------------------------------------------
# 4. Knowledge MCP adapter <-> Exact-evidence service
# ---------------------------------------------------------------------------


def test_knowledge_mcp_caps_envelope_headroom_and_timeout_link_to_evidence_service() -> None:
    """Knowledge MCP ceilings match agent/evidence and MAX_RESPONSE_BYTES fits a 1 MiB JSON envelope."""
    schema_max_bytes = knowledge.TOOL_SCHEMAS["evidence_read"]["inputSchema"]["properties"]["max_bytes"]["maximum"]
    settings_max_bytes = _field_bound(Settings, "evidence_max_bytes", "le")
    route_max_bytes = _query_bound(agent_app.v1_evidence, "max_bytes", "le")
    assert schema_max_bytes == settings_max_bytes == route_max_bytes == 1048576

    schema_sources_max = knowledge.TOOL_SCHEMAS["sources_list"]["inputSchema"]["properties"]["limit"]["maximum"]
    route_sources_max = _query_bound(agent_app.v1_sources, "limit", "le")
    assert schema_sources_max == route_sources_max == evidence.SOURCES_LIMIT_MAX

    # Runtime argument check matches the schema ceiling (1048576 accepted; 1048577 refused).
    class _StubBackend:
        async def search(self, query: str, product: str | None, version: str | None, limit: int) -> tuple[int, dict]:
            return 200, {}

        async def read(
            self, reference: str, max_bytes: int | None, product: str | None, version: str | None
        ) -> tuple[int, dict]:
            return 200, {"max_bytes": max_bytes}

        async def list_sources(
            self, limit: int, cursor: str | None, product: str | None, version: str | None
        ) -> tuple[int, dict]:
            return 200, {}

    ok = asyncio.run(
        knowledge.run_tool("evidence_read", {"reference": "ep1.stub", "max_bytes": schema_max_bytes}, _StubBackend())
    )
    assert not ok.get("isError")
    with pytest.raises(ValueError, match="max_bytes"):
        asyncio.run(
            knowledge.run_tool(
                "evidence_read", {"reference": "ep1.stub", "max_bytes": schema_max_bytes + 1}, _StubBackend()
            )
        )

    # Full 1 MiB chunk text + real EvidenceResponse metadata fits inside knowledge.MAX_RESPONSE_BYTES.
    build_id = str(uuid.uuid4())
    chunk_id = str(uuid.uuid4())
    digest_bytes = b"\xab" * 32
    full_text = "A" * settings_max_bytes
    response_model = agent_app.EvidenceResponse(
        request_id="req-0123456789ab",
        reference=evidence.encode_reference(build_id, chunk_id, digest_bytes),
        digest=digest_bytes.hex(),
        completeness="complete",
        build_id=build_id,
        chunk_id=chunk_id,
        generation_fingerprint="f" * 64,
        source_revision="z/OS 3.1::SA22-7638-00::rev-1",
        source_sha256="0" * 64,
        doc_id="SA22-7638-00",
        title="MVS System Messages Volume 6 (GOS-IEA)",
        product="z/OS",
        version="3.1",
        heading="Chapter 10 > IEA Messages > IEA500I",
        chunk_type="message_entry",
        text=full_text,
        text_bytes=len(full_text.encode("utf-8")),
        atomic_spans=[agent_app.AtomicSpan(start=0, end=128)],
        location=agent_app.EvidenceLocation(
            physical_page_start=12, physical_page_end=13, printed_label="10-12"
        ),
    )
    wire_bytes = response_model.model_dump_json().encode("utf-8")
    assert settings_max_bytes < len(wire_bytes) <= knowledge.MAX_RESPONSE_BYTES
    assert evidence.SOURCES_PAGE_BYTES < knowledge.MAX_RESPONSE_BYTES

    class _FakeResp:
        status_code = 200
        content = wire_bytes

        def json(self) -> dict[str, Any]:
            return json.loads(wire_bytes)

    backend = knowledge.HttpKnowledgeBackend("http://rag-agent:8080", client=object())
    status, decoded = asyncio.run(backend._json(_FakeResp()))
    assert status == 200
    assert decoded["text_bytes"] == settings_max_bytes

    # Adapter HTTP timeout stays strictly above the service's evidence read deadline.
    adapter_timeout = inspect.signature(knowledge.HttpKnowledgeBackend.__init__).parameters["timeout_s"].default
    assert adapter_timeout > Settings.model_fields["evidence_timeout_s"].default
