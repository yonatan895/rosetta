"""Serve the read-only FTP MCP bridge (entrypoint: python -m rosetta.mcp).

Config is environment-only; in particular there is NO password flag —
MCP_FTP_PASSWORD must arrive via a mounted secret or the environment.
A line end in it or in MCP_FTP_USER ends every start but `--probe` with exit code 2, before a logon;
`MCP_FTP_SECRET_NAME` (the chart sets it) is the Secret that the message names.
`--probe` runs a one-time logon-free connectivity probe (ADR-0012 D5 point 5)
without credentials to verify whether the target supports verified FTPS.
`--site-probe` runs the read-only D8 site probe (one logon; `site_probe.py`)
and prints a text-free JSON-lines receipt (also to `--receipt FILE`, mode
0600); it exits 1 when a check failed, 2 on a configuration or target error,
3 when it stopped on an unexpected error (the receipt is still whole).
`MCP_DATASET_ATTRIBUTES=true` makes `dataset_read` read the data set's directory entry first.
`MCP_FTP_DATASET_FORM` and `MCP_FTP_MEMBER_FORM` set how names are written on the wire
(`name_forms.py`); unset, the corrected forms `'{dsn}'` and `'{dsn}({member})'`; `auto`, the
form that first reads, found among the known forms at run time.
`MCP_FTP_MAX_SESSIONS` (HTTP transport; unset or 0: no limit) is the most FTP sessions this
process has open at once: further calls wait up to `MCP_FTP_TIMEOUT_S`, then answer `timeout`.
Stdio serves one call at a time, and the probes are processes of their own: none is counted.
`MCP_FTP_CALL_TIMEOUT_S` is each tools/call's total deadline from its arrival, whatever the FTP
waits inside it: the chart always sets it to the agent's ZOWE_MCP_TIMEOUT_S (15 s by default), so
the bridge stops when the agent has stopped waiting, answering `timeout`. Unset (a bridge started by
hand): no total deadline, since such a bridge cannot know its caller's wait. The probes have none.
`MCP_SYSTEMS` names the z/OS systems this bridge speaks for, at a site with several: a call for another
one, or for none, is refused before a session. Unset: one unnamed system, and a call names none.
`MCP_SPOOL_DDS` names the DD names of job output that jes_spool_read reads beside the two job logs. Unset: the logs only.
`MCP_PROGRAM_READER=true` registers zos_program_text, which gives load modules as text (ADR-0030). Unset: not registered.
`MCP_JAVA_READER=true` registers zos_java_text, which gives Java classes of z/OS UNIX files as text (ADR-0031). Unset: not registered.
`MCP_PROGRAM_MAP=true` registers zos_program_map beside zos_program_text, which gives the call map of a program (ADR-0033). Unset: not registered.
`MCP_DECOMPILER_URL` with `MCP_DECOMPILER_TOKEN` lets zos_program_text be asked for C, which the service there makes (ADR-0034). Unset: nobody is offered it.
`MCP_FTP_LOGON_STATE_FILE` keeps the count of logons without a success over a container restart, also one
during a logon; the chart sets it. While it cannot be written no logon is sent.
`MCP_JOBS` (HTTP transport): the jobs block of one system as JSON, which adds `POST /jobs` (ADR-0027,
`rosetta/zos_jobs/endpoint.py`). Unset: the job library is not loaded, and no request reaches one. With
`programs` in it a model writes programs for that system (ADR-0028), and the agent's LLM_* settings name it.

`MCP_ZOS_BACKEND=zosmf` reads, and runs jobs, over z/OSMF instead of FTP (`zosmf_backend.py`; unset: `ftp`), at
`MCP_ZOSMF_HOST` and `MCP_ZOSMF_PORT` (443), with `MCP_ZOSMF_CA_FILE` for the server's certificate and
`MCP_ZOSMF_CODE_PAGE` (such as IBM-1047) for the texts; the user, the count of logons and the limits
keep their names, and at most 4 calls are served at once. `--site-probe` then checks that connection.
`--mock DIR` (or `MCP_MOCK_DIR`) serves a deterministic fixture tree instead
of the wire: test-only, never in prod manifests (hygiene-gated).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from typing import Literal, cast

from rosetta import limits
from rosetta import tracing as tracing_mod
from rosetta.mcp.backend import DEFAULT_ZOS_BACKEND, ZOS_BACKEND_ENV, ZOSMF, parse_zos_backend
from rosetta.mcp.bridge import (
    DEFAULT_ENABLED_TOOLS,
    FTPConfig,
    LogonBreaker,
    ftp_waits,
    parse_dataset_allowlist,
    parse_enabled_tools,
    parse_jes_prefixes,
    parse_library_allowlist,
    parse_open_kinds,
)
from rosetta.mcp.ftp_backend import connect_backend, probe_transport
from rosetta.mcp.http import serve_http
from rosetta.mcp.name_forms import (
    DATASET_FORM_ENV,
    DEFAULT_DATASET_FORM,
    DEFAULT_MEMBER_FORM,
    MEMBER_FORM_ENV,
)
from rosetta.mcp.server import ConnectFn, create_app, sample_ratio_from_env, serve_stdio
from rosetta.mcp.site_probe import name_form_lines, run_zos_probe, validate_targets
from rosetta.mcp.zosmf_backend import ZosmfService
from rosetta.mcp.zosmf_probe import parse_migrated, run_zosmf_probe
from rosetta.probe_receipt import write_receipt
from rosetta.zos_names import ZOS_SYSTEM, spool_dds

# z/OSMF serves the data set requests of a user in TSO address spaces, of which z/OS admits few.
ZOSMF_SESSIONS = 4


def _env_bool(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _systems(raw: str) -> tuple[str, ...]:
    names = tuple(raw.split(",")) if raw else ()
    if any(re.fullmatch(ZOS_SYSTEM, name) is None for name in names):
        raise ValueError("MCP_SYSTEMS must be system names of 1 to 8 upper-case characters, comma-separated")
    return names


def _refuse_line_ends() -> None:
    """In the user or the password. ftplib would not send one, which the count takes for a refused logon; z/OSMF would
    get it, and z/OS would refuse the user."""
    for name, key in (("MCP_FTP_USER", "ftp-user"), ("MCP_FTP_PASSWORD", "ftp-password")):
        if set(os.environ.get(name, "")) & {"\r", "\n"}:
            secret = os.environ.get("MCP_FTP_SECRET_NAME")
            where = f"key {key} of Secret {secret}" if secret else name
            raise ValueError(f"{where} holds a line end, CR or LF: write it again without one. Nothing was sent to z/OS")


def _config_from_env() -> FTPConfig:
    _refuse_line_ends()

    def _float(name: str, default: float) -> float:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        try:
            return float(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc

    def _optional_float(name: str) -> float | None:
        raw = os.environ.get(name)
        return None if raw is None or not raw.strip() else _float(name, 0.0)

    def _int(name: str, default: int) -> int:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc

    raw_mode = os.environ.get("MCP_FTP_TRANSPORT_MODE", "ftps").strip().lower()
    if raw_mode not in ("ftps", "plain"):
        raise ValueError("MCP_FTP_TRANSPORT_MODE must be 'ftps' or 'plain'")
    transport_mode = cast(Literal["ftps", "plain"], raw_mode)

    raw_tools = os.environ.get("MCP_ENABLED_TOOLS", "").strip()
    enabled_tools = (
        parse_enabled_tools(raw_tools) if raw_tools else DEFAULT_ENABLED_TOOLS
    )
    encoding = os.environ.get("MCP_FTP_ENCODING", "latin-1").strip() or "latin-1"
    backend = parse_zos_backend(os.environ.get(ZOS_BACKEND_ENV))
    server = "MCP_ZOSMF" if backend == ZOSMF else "MCP_FTP"
    ca_file = os.environ.get(f"{server}_CA_FILE", "").strip() or None

    call_timeout_s = _optional_float("MCP_FTP_CALL_TIMEOUT_S")
    ftp_wait_s, spool_stream_s = ftp_waits(call_timeout_s)

    return FTPConfig(
        host=os.environ.get(f"{server}_HOST", "").strip(),
        user=os.environ.get("MCP_FTP_USER", ""),
        password=os.environ.get("MCP_FTP_PASSWORD", ""),
        port=_int(f"{server}_PORT", 443 if backend == ZOSMF else 21),
        timeout_s=_float("MCP_FTP_TIMEOUT_S", ftp_wait_s),
        max_bytes=_int("MCP_FTP_MAX_BYTES", 262144),
        transport_mode=transport_mode,
        plain_ftp_accepted=_env_bool("MCP_FTP_PLAIN_ACCEPTED"),
        ca_file=ca_file,
        encoding=encoding,
        dataset_allowlist=parse_dataset_allowlist(os.environ.get("MCP_DATASET_ALLOWLIST", "")),
        library_allowlist=parse_library_allowlist(os.environ.get("MCP_LIBRARY_ALLOWLIST", "")),
        enabled_tools=enabled_tools,
        jes_jobname_prefixes=parse_jes_prefixes(os.environ.get("MCP_JES_JOBNAME_PREFIXES", "")),
        jes_owner_prefixes=parse_jes_prefixes(os.environ.get("MCP_JES_OWNER_PREFIXES", "")),
        spool_dds=spool_dds(os.environ.get("MCP_SPOOL_DDS", "")),
        program_reader=_env_bool("MCP_PROGRAM_READER"),
        java_reader=_env_bool("MCP_JAVA_READER"),
        program_map=_env_bool("MCP_PROGRAM_MAP"),
        decompiler_url=os.environ.get("MCP_DECOMPILER_URL", "").strip(),
        decompiler_token=os.environ.get("MCP_DECOMPILER_TOKEN", "").strip(),
        security_product_decides=parse_open_kinds(os.environ.get("MCP_SECURITY_PRODUCT_DECIDES", "")),
        systems=_systems(os.environ.get("MCP_SYSTEMS", "")),
        spool_stream_max_bytes=_int("MCP_FTP_SPOOL_STREAM_MAX_BYTES", 16 * 1024 * 1024),
        spool_stream_max_s=_float("MCP_FTP_SPOOL_STREAM_MAX_S", spool_stream_s),
        max_sessions=_int("MCP_FTP_MAX_SESSIONS", ZOSMF_SESSIONS if backend == ZOSMF else 0),
        listing_max_lines=int(limits.read("zos.max_listing_lines", "zosBridge", os.environ)),
        call_timeout_s=call_timeout_s,
        dataset_attributes=_env_bool("MCP_DATASET_ATTRIBUTES"),
        # Unset or empty: the corrected forms. A malformed form refuses here, naming the key.
        dataset_form=os.environ.get(DATASET_FORM_ENV, "") or DEFAULT_DATASET_FORM,
        member_form=os.environ.get(MEMBER_FORM_ENV, "") or DEFAULT_MEMBER_FORM,
        backend=backend,
        code_page=os.environ.get("MCP_ZOSMF_CODE_PAGE", "").strip(),
    )


def _must_be_set(config: FTPConfig) -> str:
    return f"{'MCP_ZOSMF_HOST' if config.backend == ZOSMF else 'MCP_FTP_HOST'}, MCP_FTP_USER, and MCP_FTP_PASSWORD must all be set"


def _zosmf_service(config: FTPConfig, breaker: LogonBreaker) -> ZosmfService:
    try:
        return ZosmfService(config, breaker)
    except OSError:  # an SSLError is one
        raise ValueError("MCP_ZOSMF_CA_FILE cannot be read as PEM certificates") from None


def _print_node_address(prefix: str) -> None:
    """Print the pod's node address (MCP_NODE_IP, the downward API's status.hostIP) before any
    connection. Without a dedicated egress address the node's address is normally the source
    address the z/OS side sees, so the site permits it; nothing is printed when the variable is
    unset or not an address. The probe's JSON line and the site probe's receipt never carry it."""
    try:
        address = ipaddress.ip_address(os.environ.get("MCP_NODE_IP", "").strip())
    except ValueError:
        return
    print(
        f"{prefix}: node address {address}: the source address the z/OS side normally sees "
        "when the bridge has no dedicated egress address",
        file=sys.stderr,
        flush=True,
    )


def _logon_breaker(backend: str = DEFAULT_ZOS_BACKEND) -> LogonBreaker:
    """The bridge's, and the site probe's beside it in the pod: one count in one file, whichever
    connection the user logs on over."""
    path = os.environ.get("MCP_FTP_LOGON_STATE_FILE", "").strip()
    return LogonBreaker(state_file=Path(path) if path else None, backend=backend)


def _site_probe(args: argparse.Namespace) -> int:
    """Run the ADR-0012 D8 site probe on the live wire (never mock mode); fixed messages."""
    if args.mock or args.probe or os.environ.get("MCP_MOCK_DIR", "").strip():
        print("mcp bridge site probe: runs on the live wire only, alone", file=sys.stderr)
        return 2
    try:
        config = _config_from_env()
        targets = validate_targets(
            config,
            dataset=args.dataset,
            job_id=args.job_id,
            library=args.library,
            prefix=args.prefix,
        )
        if args.migrated and config.backend != ZOSMF:
            raise ValueError(f"--migrated needs {ZOS_BACKEND_ENV}=zosmf")
        migrated = parse_migrated(config, args.migrated)
    except ValueError as exc:
        print(f"mcp bridge site probe: invalid configuration ({exc})", file=sys.stderr)
        return 2
    if not config.host or not config.user or not config.password:
        print(f"mcp bridge site probe: {_must_be_set(config)}", file=sys.stderr)
        return 2
    _print_node_address("mcp bridge site probe")
    breaker = _logon_breaker(config.backend)
    if config.backend == ZOSMF:
        try:
            service = _zosmf_service(config, breaker)
        except ValueError as exc:
            print(f"mcp bridge site probe: invalid configuration ({exc})", file=sys.stderr)
            return 2
        receipt = run_zosmf_probe(service, targets, migrated=migrated)
    else:
        receipt = run_zos_probe(config, targets, breaker=breaker)
    try:
        write_receipt(receipt, sys.stdout, args.receipt)
    except OSError:
        print("mcp bridge site probe: the receipt file could not be written", file=sys.stderr)
        return 2
    for line in name_form_lines(receipt):
        print("mcp bridge site probe: the configured name form was refused and this known form read "
              "the target; to use it, set in airgap.env:", file=sys.stderr)
        print(line, file=sys.stderr)
    for line in name_form_lines(receipt, auto=True):
        print("mcp bridge site probe: the name form is auto and this known form read the target; "
              "to pin it, set in airgap.env:", file=sys.stderr)
        print(line, file=sys.stderr)
    return receipt.exit_code()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument(
        "--mock", default=None, help="fixture dir: serve mock z/OS instead of FTP (test-only)"
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="run a one-time logon-free FTPS/FTP connectivity probe and exit",
    )
    parser.add_argument(
        "--site-probe",
        action="store_true",
        help="run the read-only ADR-0012 D8 site probe (one logon) and print its receipt",
    )
    parser.add_argument(
        "--dataset",
        default=None,
        help=(
            "site probe: an exact MCP_DATASET_ALLOWLIST entry, or one member of an "
            "MCP_LIBRARY_ALLOWLIST library, to read"
        ),
    )
    parser.add_argument(
        "--job-id", default=None, help="site probe: an allowlisted job whose JESMSGLG to read"
    )
    parser.add_argument(
        "--library",
        default=None,
        help="site probe: an MCP_LIBRARY_ALLOWLIST library whose members to list (counts only)",
    )
    parser.add_argument(
        "--prefix", default=None, help="site probe: a member-name prefix for --library"
    )
    parser.add_argument(
        "--migrated",
        default=None,
        help="site probe over z/OSMF: a migrated data set, to see that asking for it recalls nothing",
    )
    parser.add_argument(
        "--receipt", type=Path, default=None, help="site probe: also write the receipt here (0600)"
    )
    args = parser.parse_args(argv)

    if args.site_probe:
        return _site_probe(args)
    if args.dataset or args.job_id or args.receipt:
        print("mcp bridge: --dataset, --job-id and --receipt need --site-probe", file=sys.stderr)
        return 2
    if args.library or args.prefix:
        print("mcp bridge: --library and --prefix need --site-probe", file=sys.stderr)
        return 2
    if args.migrated:
        print("mcp bridge: --migrated needs --site-probe", file=sys.stderr)
        return 2

    if args.probe:
        try:
            if parse_zos_backend(os.environ.get(ZOS_BACKEND_ENV)) == ZOSMF:
                raise ValueError("--probe looks at an FTP server; over z/OSMF use --site-probe")
        except ValueError as exc:
            print(f"mcp bridge probe: invalid configuration ({exc})", file=sys.stderr)
            return 2
        host = os.environ.get("MCP_FTP_HOST", "").strip()
        if not host:
            print("mcp bridge probe: MCP_FTP_HOST must be set", file=sys.stderr)
            return 2
        try:
            port = int(os.environ.get("MCP_FTP_PORT", "21") or "21")
            timeout_s = float(os.environ.get("MCP_FTP_TIMEOUT_S", "15.0") or "15.0")
        except ValueError:
            print("mcp bridge probe: MCP_FTP_PORT and MCP_FTP_TIMEOUT_S must be numeric", file=sys.stderr)
            return 2
        ca_file = os.environ.get("MCP_FTP_CA_FILE", "").strip() or None
        _print_node_address("mcp bridge probe")
        result = probe_transport(host, port, timeout_s=timeout_s, ca_file=ca_file)
        print(
            json.dumps(
                {
                    "host": result.host,
                    "port": result.port,
                    "outcome": result.outcome,
                    "recommended_mode": result.recommended_mode,
                }
            )
        )
        return 0 if result.outcome in ("ftps_verified", "plain_only") else 1

    mock_dir = args.mock or os.environ.get("MCP_MOCK_DIR", "").strip()
    try:
        config = _config_from_env()
        changed = limits.startup_line("zosBridge", os.environ)
    except ValueError as exc:
        print(f"mcp bridge: invalid configuration ({exc})", file=sys.stderr)
        return 2
    if changed:
        print(changed, file=sys.stderr)

    raw_auth_token = os.environ.get("MCP_BRIDGE_AUTH_TOKEN", "").strip()
    auth_token: str | None = raw_auth_token or None

    breaker = _logon_breaker(config.backend)
    connect_fn: ConnectFn
    zosmf: ZosmfService | None = None
    if mock_dir:
        # Fixtures only, never the wire: the start-up FTP credential and HTTP token checks are
        # live-only (the live branch below still refuses without them).
        from rosetta.mcp.mock import mock_session_factory

        print(f"mcp bridge: MOCK MODE rooted at {mock_dir} (never production)", file=sys.stderr)
        connect_fn = mock_session_factory(mock_dir)
    else:
        if not config.host or not config.user or not config.password:
            print(f"mcp bridge: {_must_be_set(config)}", file=sys.stderr)
            return 2
        if args.transport == "http" and auth_token is None:
            print(
                "mcp bridge: MCP_BRIDGE_AUTH_TOKEN must be set for HTTP transport",
                file=sys.stderr,
            )
            return 2
        connect_fn = connect_backend
        if config.backend == ZOSMF:
            try:
                zosmf = _zosmf_service(config, breaker)
                connect_fn = zosmf.open
            except ValueError as exc:
                print(f"mcp bridge: invalid configuration ({exc})", file=sys.stderr)
                return 2

    if why := breaker.why_stopped():
        print(why, file=sys.stderr, flush=True)
    if args.transport == "stdio":
        tracing_mod.setup_tracing(
            os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
            sample_ratio=sample_ratio_from_env(),
        )
        try:
            serve_stdio(config, connect_fn, breaker=breaker)
        finally:
            tracing_mod.shutdown_tracing()
        return 0
    # A jobs block is for the live wire: fixtures take no job.
    jobs = None if mock_dir else os.environ.get("MCP_JOBS", "").strip() or None
    try:
        app = create_app(config, connect_fn, auth_token=auth_token, breaker=breaker, jobs=jobs, zosmf=zosmf)
    except ValueError as exc:
        print(f"mcp bridge: invalid configuration ({exc})", file=sys.stderr)
        return 2
    serve_http(app, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
