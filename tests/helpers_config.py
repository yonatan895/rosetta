"""The operator scripts that check and map the settings, run in the test's own process.

A Python start costs a tenth of a second, and the rules between hundreds of keys need thousands of runs.
test_map_values.py runs each script as a file, as the bastion does, and holds that both answer alike."""
from __future__ import annotations

import contextlib
import importlib
import io
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from unittest import mock


def run_tool(script: str, *args: str, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    """What `python3 -I scripts/airgap/<script> ARGS` answers with exactly the environment `env`. An
    exception that leaves the script's main fails the test, where a process would print it and exit 1."""
    main = importlib.import_module(f"scripts.airgap.{Path(script).stem}").main
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, dict(env), clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(list(args))
        except SystemExit as stop:
            code = stop.code
    return subprocess.CompletedProcess([script, *args], code or 0, out.getvalue(), err.getvalue())
