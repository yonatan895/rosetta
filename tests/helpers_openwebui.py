"""The docs Pipe and the rating Action, loaded from their one copy in the chart.

Open WebUI runs each file as a standalone module and the chart directory is not a package,
so tests load them by path, once: every test that uses a file shares one module object."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

OPENWEBUI_FILES = Path(__file__).resolve().parents[1] / "charts" / "rosetta" / "files" / "openwebui"


def _load(name: str) -> ModuleType:
    key = f"rosetta_chart_openwebui_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, OPENWEBUI_FILES / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


def fresh_docs_pipe() -> ModuleType:
    """The Pipe loaded anew under the environment of now, as a pod loads it at start: its settings
    form holds the model-key field only while the chart's switch is on."""
    spec = importlib.util.spec_from_file_location("rosetta_chart_openwebui_docs_pipe_fresh",
                                                  OPENWEBUI_FILES / "docs_pipe.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module.__name__] = module
    spec.loader.exec_module(module)
    return module


def docs_pipe_with_drafts() -> ModuleType:
    """The Pipe as the chart gives it while authors of site tools are named: one text of two files."""
    module = ModuleType("rosetta_chart_openwebui_docs_pipe_with_drafts")
    sys.modules[module.__name__] = module
    text = "".join((OPENWEBUI_FILES / f"{name}.py").read_text(encoding="utf-8") for name in ("docs_pipe", "docs_pipe_drafts"))
    exec(compile(text, module.__name__, "exec"), module.__dict__)  # noqa: S102 - our own two files
    return module


docs_pipe = _load("docs_pipe")
rating_action = _load("rating_action")
