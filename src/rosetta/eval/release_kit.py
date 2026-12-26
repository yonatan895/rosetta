"""The private folder kept for a release set. The key-point grader refuses questions from it; its records are
bound to its own bytes, so it goes on finding the folder here."""

from __future__ import annotations

from pathlib import Path

DEFAULT_PRIVATE_DIR = Path.home() / ".config" / "mainframe-rag" / "release-set"
