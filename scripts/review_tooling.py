#!/usr/bin/env python3
"""Review tooling for Increment B (Issue #411).

Provides:
- Risk-based profile selection and candidate runtime manifest generation (R1, §5.1)
- Enforceable candidate acceptance summary with 5-state lane taxonomy and anti-skip enforcement (R4, §5.4)
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import enum
import fnmatch
import hashlib
import json
import os
import pathlib
import platform
import re
import subprocess
import sys
import sysconfig
from collections.abc import Iterable
from typing import Any

# -----------------------------------------------------------------------------
# Constants and Enums
# -----------------------------------------------------------------------------

SCHEMA_VERSION = 1

PROSE_PATTERNS = [
    "*.md",
    "*.markdown",
    "LICENSE*",
    "ROADMAP.md",
    ".github/pull_request_template.md",
    ".github/ISSUE_TEMPLATE/**",
    "evals/README.md",
    "site/**",  # static project site (#888): docs-like, no service or test obligation (#588)
]

def _rule_module_paths() -> list[str]:
    """Repo paths of the payload-producing rule modules, read from the owner
    tuple `_RULE_MODULES` without importing the package (this script runs
    before any install). A module added there selects eval_retrieval (#588)."""
    root = pathlib.Path(__file__).resolve().parent.parent
    tree = ast.parse((root / "src/rosetta/ingest/rules_version.py").read_text(encoding="utf-8"))
    for node in tree.body:
        targets: list[ast.expr]
        value: ast.expr | None
        if isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        else:
            continue
        if value is not None and any(getattr(t, "id", "") == "_RULE_MODULES" for t in targets):
            return ["src/rosetta/" + rel for rel in ast.literal_eval(value)]
    raise RuntimeError("_RULE_MODULES not found in rules_version.py")


RULE_MODULE_PATHS = _rule_module_paths()

TOOLING_PATTERNS = [
    ".agents/qdrant-skills-provenance.md",
    "scripts/**",
    "src/rosetta/eval/**",
    "benchmarks/**",
    "tests/test_agent_context.py",
    "tests/test_agent_doctor.py",
    "tests/test_review_tooling.py",
    ".github/workflows/**",
    ".gitlab-ci.yml",
    "NOTICE*",
    "Taskfile.yml",
    "taskfiles/**",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
]

# Packaging/deployment/defaults/identity surfaces (verification table row
# `packaging/deploy`). These select the lightweight `deploy` profile: no heavy
# services, but the packaging lane and unit tests are required. Ambiguity with
# a code category (storage/http/tracing) takes the union (FULL) instead.
DEPLOY_PATTERNS = [
    "deploy/**",
    "images/**",
    "charts/**",
    "Dockerfile*",
    "Containerfile*",
    "*.dockerfile",
    ".dockerignore",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "compose*.yml",
    "compose*.yaml",
    "scripts/airgap/**",
    "taskfiles/airgap.yml",
    "taskfiles/artifacts.yml",
    "scripts/tools/**",
    "scripts/bootstrap.sh",
    "pyproject.toml",
    "requirements*.txt",
    "requirements*.in",
    "locks/**",
    "scripts/dependency_lock.py",
    "scripts/prepare_python.py",
    "scripts/image_inventory.py",
    "constraints*.txt",
    "*.lock",
    "airgap.env.example",
    "tests/test_airgap_*.py",
    "tests/helpers_airgap.py",
    "tests/helpers_helm.py",
    "tests/helpers_image_inventory.py",
    "tests/helpers_task_artifact.py",
]

TEST_PATTERNS = [
    "tests/**",
]

STORAGE_PATTERNS = [
    "src/rosetta/ingest/**",
    "src/rosetta/retrieve/**",
    "scripts/qdrant_*.py",
    "scripts/fetch_bm25_weights.py",
    "bm25-weights.sha256",
    "images.txt",
    "evals/**",
    "tests/test_ingest*.py",
    "tests/test_qdrant*.py",
    "tests/test_integration_sim.py",
    "tests/test_eval_retrieval.py",
    "tests/test_publish*.py",
]

HTTP_PATTERNS = [
    "src/rosetta/agent/**",
    "src/rosetta/ui/**",
    "src/rosetta/mcp/**",
    "src/rosetta/serve/**",
    "scripts/mock_vllm.py",
    "tests/test_agent_api.py",
    "tests/test_agent_app.py",
    "tests/test_serve*.py",
    "tests/test_mcp*.py",
    "tests/test_app*.py",
    "tests/test_stream*.py",
]

TRACING_PATTERNS = [
    "src/rosetta/tracing.py",
    "scripts/run_local_openobserve.sh",
    "tests/test_tracing*.py",
]


# Instruction changes affect the verification contract even when Markdown.
INSTRUCTION_NAMES = {"AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "GEMINI.md", "CONTEXT.md", "SKILL.md"}
POLICY_DOCUMENTS = {"docs/agent-workflow.md", "docs/live-stack.md", "docs/testing.md",
                    "docs/task-runner.md", "docs/dependencies.md"}
# These shared producers feed every selected suite. Narrow helpers retain their
# actual deploy owner above instead of treating every tests/** file as global.
# Helpers whose only (or additional) consumer is the simulation tier: the
# subprocess crash worker CLI, the publication-lifecycle builders and the
# builder seam are imported or spawned by tests/test_integration_sim.py (#1033).
# The real-nginx proxy battery and the config it runs unchanged are sim-tier
# only since the unit tier stopped pulling images (#1118 A5); a chart-only
# change selects `deploy`, which has no simulation lane of its own.
SIMULATION_TEST_INPUTS = [
    "tests/helpers_ingest_crash_worker.py",
    "tests/helpers_publication_lifecycle.py",
    "tests/helpers_builder.py",
    "tests/test_openwebui_proxy_nginx.py",
    "charts/rosetta/files/openwebui/proxy.nginx.conf",
]
SHARED_TEST_INPUTS = {"tests/conftest.py", "tests/fakes.py", "tests/ci_shard.py", "tests/__init__.py"}


class ProfileName(str, enum.Enum):
    OFFLINE = "offline"
    DEPLOY = "deploy"
    STORAGE = "storage"
    HTTP = "http"
    TRACING = "tracing"
    FULL = "full"


class LaneState(str, enum.Enum):
    UNSELECTED = "UNSELECTED"
    SELECTED_PASSED = "SELECTED_PASSED"
    SELECTED_FAILED = "SELECTED_FAILED"
    SELECTED_SKIPPED = "SELECTED_SKIPPED"
    SELECTED_MISSING = "SELECTED_MISSING"


# -----------------------------------------------------------------------------
# Profile Selection Logic (R1, §5.1)
# -----------------------------------------------------------------------------

def _match_any(path: str, patterns: list[str]) -> bool:
    norm_path = path.replace("\\", "/")
    for pat in patterns:
        if fnmatch.fnmatch(norm_path, pat):
            return True
        if "**" in pat:
            # Simple recursive glob match
            prefix, _, suffix = pat.partition("/**")
            if suffix:
                clean_suffix = suffix.lstrip("/")
                if norm_path.startswith(prefix + "/") and fnmatch.fnmatch(norm_path[len(prefix) + 1:], clean_suffix):
                    return True
            else:
                if norm_path == prefix or norm_path.startswith(prefix + "/"):
                    return True
    return False


@dataclasses.dataclass(frozen=True)
class ProfileDecision:
    profile: ProfileName
    services: list[str]
    matched_categories: list[str]

    @property
    def needs_qdrant(self) -> bool:
        return "qdrant" in self.services

    @property
    def needs_vllm(self) -> bool:
        return "vllm" in self.services

    @property
    def needs_openobserve(self) -> bool:
        return "openobserve" in self.services

    @property
    def needs_agent(self) -> bool:
        return "agent" in self.services

    @property
    def test_focus(self) -> str:
        if self.profile == ProfileName.OFFLINE:
            if "tooling" in self.matched_categories or "tests" in self.matched_categories:
                return "tests/test_agent_context.py tests/test_review_tooling.py"
            return "tests/test_agent_context.py"
        if self.profile == ProfileName.DEPLOY:
            return "tests/test_airgap_*.py tests/test_config.py"
        if self.profile == ProfileName.HTTP:
            return "tests/test_agent_api.py tests/test_stream_truncation.py"
        if self.profile == ProfileName.STORAGE:
            return "tests/test_ingest_*.py tests/test_publish_*.py"
        if self.profile == ProfileName.TRACING:
            return "tests/test_tracing*.py"
        return "tests/test_agent_api.py tests/test_ingest_publish.py"


ALL_SERVICES = ["agent", "openobserve", "qdrant", "vllm"]


def classify_paths(paths: Iterable[str]) -> ProfileDecision:
    path_list = [p for p in paths if p]
    if not path_list:
        # An empty change set cannot be classified safely: an unreadable diff,
        # a bad SHA or a shallow checkout must not silently downgrade review.
        return ProfileDecision(ProfileName.FULL, list(ALL_SERVICES), ["unclassified_empty"])

    categories: set[str] = set()
    services: set[str] = set()

    for path in path_list:
        matched = False
        if pathlib.PurePosixPath(path).name in INSTRUCTION_NAMES or path in POLICY_DOCUMENTS:
            categories.add("tooling")
            matched = True
        if path in SHARED_TEST_INPUTS:
            categories.update(("storage", "http", "tracing", "deploy", "tests"))
            services.update(ALL_SERVICES)
            matched = True
        is_markdown = path.replace("\\", "/").endswith((".md", ".markdown"))
        if _match_any(path, PROSE_PATTERNS):
            categories.add("prose")
            matched = True
        if _match_any(path, TOOLING_PATTERNS):
            categories.add("tooling")
            matched = True
        if _match_any(path, TEST_PATTERNS):
            categories.add("tests")
            matched = True
        if _match_any(path, DEPLOY_PATTERNS):
            categories.add("deploy")
            matched = True
        # Markdown never selects a live service by itself: the prose resource
        # boundary is strictly offline even when the file sits under an
        # evals/, charts/ or src/ tree. Tooling/tests/deploy still apply.
        if not is_markdown:
            if _match_any(path, STORAGE_PATTERNS):
                categories.add("storage")
                services.add("qdrant")
                matched = True
            if _match_any(path, HTTP_PATTERNS):
                categories.add("http")
                services.add("qdrant")
                services.add("vllm")
                services.add("agent")
                matched = True
            if _match_any(path, TRACING_PATTERNS):
                categories.add("tracing")
                services.add("openobserve")
                matched = True

        if not matched:
            # Fail closed: an unmapped executable/config path selects the
            # broader applicable checks instead of a silent docs-only pass.
            categories.add("unclassified")
            services.update(ALL_SERVICES)

    code_categories = categories - {"prose", "tooling", "tests", "unclassified"}
    sorted_cats = sorted(categories)

    if "unclassified" in categories:
        return ProfileDecision(ProfileName.FULL, list(ALL_SERVICES), sorted_cats)

    if not code_categories:
        # Strictly offline CPU: prose and/or tooling/tests only
        return ProfileDecision(ProfileName.OFFLINE, [], sorted_cats)

    # Determine profile name based on active code categories
    if code_categories == {"deploy"}:
        return ProfileDecision(ProfileName.DEPLOY, sorted(services), sorted_cats)
    if code_categories == {"storage"}:
        return ProfileDecision(ProfileName.STORAGE, sorted(services), sorted_cats)
    if code_categories == {"http"}:
        return ProfileDecision(ProfileName.HTTP, sorted(services), sorted_cats)
    if code_categories == {"tracing"}:
        return ProfileDecision(ProfileName.TRACING, sorted(services), sorted_cats)
    # Cross-layer union or full
    return ProfileDecision(ProfileName.FULL, sorted(services), sorted_cats)


# -----------------------------------------------------------------------------
# Runtime Manifest Generation (R1, §5.1)
# -----------------------------------------------------------------------------

def probe_git_status() -> tuple[str, str, str, bool]:
    """Returns (head_sha, base_sha, execution_sha, dirty)."""
    def run_git(*args: str) -> str:
        try:
            res = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
            return res.stdout.strip()
        except OSError:
            return ""

    head_sha = run_git("rev-parse", "HEAD") or "0" * 40
    base_sha = run_git("merge-base", "origin/main", "HEAD") or run_git("rev-parse", "origin/main") or head_sha
    execution_sha = head_sha

    # Check uncommitted tracked changes
    porcelain = run_git("status", "--porcelain", "-uno")
    dirty = bool(porcelain)

    return head_sha, base_sha, execution_sha, dirty


def probe_interpreter() -> dict[str, Any]:
    gil_disabled = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    jit_enabled = bool(getattr(sys, "_jit", None) and sys._jit.is_enabled())
    version_str = ".".join(str(x) for x in sys.version_info[:3])
    return {
        "implementation": platform.python_implementation(),
        "version": version_str,
        "free_threaded": gil_disabled,
        "gil_disabled": gil_disabled,
        "jit": jit_enabled,
        "jit_enabled": jit_enabled,
    }


def probe_dependencies(root: pathlib.Path) -> dict[str, str]:
    lockfile = root / "requirements.lock.txt"
    req_hash = hashlib.sha256(lockfile.read_bytes()).hexdigest() if lockfile.exists() else "0" * 64
    return {
        "requirements_hash": req_hash,
        "lockfile_sha256": req_hash,
    }


def generate_candidate_manifest(
    profile_decision: ProfileDecision,
    head_sha: str | None = None,
    base_sha: str | None = None,
    execution_sha: str | None = None,
    dirty: bool | None = None,
    repo_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = repo_root or pathlib.Path.cwd()
    g_head, g_base, g_exec, g_dirty = probe_git_status()

    final_head = head_sha or g_head
    final_base = base_sha or g_base
    final_exec = execution_sha or g_exec
    final_dirty = g_dirty if dirty is None else dirty

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "manifest_version": SCHEMA_VERSION,
        "head_sha": final_head,
        "base_sha": final_base,
        "execution_sha": final_exec,
        "dirty": final_dirty,
        "dirty_tree": final_dirty,
        "profile": profile_decision.profile.value,
        "test_focus": profile_decision.test_focus,
        "services": profile_decision.services,
        "matched_categories": profile_decision.matched_categories,
        "interpreter": probe_interpreter(),
        "dependencies": probe_dependencies(root),
    }
    return manifest


# -----------------------------------------------------------------------------
# Enforceable Candidate Acceptance Summary (R4, §5.4)
# -----------------------------------------------------------------------------

LANE_REQUIREMENTS_BY_PROFILE: dict[str, set[str]] = {
    # Offline base is the minimal applicable set; tooling/tests categories add
    # lint_and_types and unit_tests in build_acceptance_summary. Prose-only
    # changes leave product lanes policy-unselected.
    ProfileName.OFFLINE.value: {"context_check"},
    ProfileName.DEPLOY.value: {"context_check", "lint_and_types", "unit_tests", "packaging"},
    ProfileName.STORAGE.value: {"context_check", "lint_and_types", "unit_tests", "simulation", "gate_l1"},
    ProfileName.HTTP.value: {"context_check", "lint_and_types", "unit_tests", "simulation"},
    ProfileName.TRACING.value: {"context_check", "lint_and_types", "unit_tests"},
    ProfileName.FULL.value: {"context_check", "lint_and_types", "unit_tests", "simulation", "gate_l1"},
}

# Technical obligations stay required when selected. Every known lane has a
# native CI producer; a human review is not CI evidence.
ALL_KNOWN_LANES = [
    "context_check",
    "lint_and_types",
    "unit_tests",
    "simulation",
    "hazards",
    "load",
    "ha",
    "gate_l1",
    "packaging",
    "agent_probes",
    "eval_retrieval",
]


@dataclasses.dataclass
class LaneEvaluation:
    name: str
    required: bool
    reported_status: str | None
    state: LaneState
    notes: str = ""

    @property
    def blocks_readiness(self) -> bool:
        return self.state in {
            LaneState.SELECTED_FAILED,
            LaneState.SELECTED_SKIPPED,
            LaneState.SELECTED_MISSING,
        }


def evaluate_lane(
    lane_name: str,
    required: bool,
    reported_status: str | None,
) -> LaneEvaluation:
    if not required:
        state = LaneState.UNSELECTED
        notes = "Not required for current profile"
        return LaneEvaluation(lane_name, required, reported_status, state, notes)

    if reported_status is None:
        state = LaneState.SELECTED_MISSING
        notes = "Required lane was not executed or reported (MISSING)"
        return LaneEvaluation(lane_name, required, reported_status, state, notes)

    norm_status = reported_status.strip().lower()
    if norm_status in {"success", "passed", "pass", "0"}:
        state = LaneState.SELECTED_PASSED
        notes = "Completed successfully"
    elif norm_status in {"skipped", "cancelled", "canceled", "skip"}:
        state = LaneState.SELECTED_SKIPPED
        notes = "Skipped in CI (anti-skip violation: skipped required obligations block acceptance)"
    else:
        state = LaneState.SELECTED_FAILED
        notes = f"Failed with status: {reported_status}"

    return LaneEvaluation(lane_name, required, reported_status, state, notes)


@dataclasses.dataclass
class CandidateAcceptanceSummary:
    profile: str
    head_sha: str
    base_sha: str
    execution_sha: str
    lanes: list[LaneEvaluation]
    all_prerequisites_met: bool
    verification_status: str
    markdown_report: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "profile": self.profile,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "execution_sha": self.execution_sha,
            "all_prerequisites_met": self.all_prerequisites_met,
            "verification_status": self.verification_status,
            "lanes": [
                {
                    "name": l.name,
                    "required": l.required,
                    "reported_status": l.reported_status,
                    "state": l.state.value,
                    "notes": l.notes,
                }
                for l in self.lanes
            ],
            "maintainer_authority": {
                "prerequisite_status": "ALL_MET" if self.all_prerequisites_met else "UNMET_OBLIGATIONS",
                "verification_status": self.verification_status,
                "maintainer_decision": "pending",
                "maintainer": "yonatan895",
                "rule": "Only yonatan895 marks ready, requests changes or merges; CI reports technical evidence only",
            },
        }


def required_lanes(manifest: dict[str, Any]) -> set[str]:
    # Profile string or dict
    raw_profile = manifest.get("profile", ProfileName.FULL.value)
    if isinstance(raw_profile, dict):
        profile_name = raw_profile.get("name", ProfileName.FULL.value)
    else:
        profile_name = str(raw_profile)

    if profile_name not in LANE_REQUIREMENTS_BY_PROFILE:
        profile_name = ProfileName.FULL.value

    required_lanes = LANE_REQUIREMENTS_BY_PROFILE.get(
        profile_name,
        LANE_REQUIREMENTS_BY_PROFILE[ProfileName.FULL.value],
    )

    # Tooling/tests changes always owe the deterministic Python lanes. This is
    # additive on top of the profile sets (deploy already requires them).
    matched_cats = manifest.get("matched_categories", [])
    if "tooling" in matched_cats or "tests" in matched_cats:
        required_lanes = set(required_lanes) | {"lint_and_types", "unit_tests"}

    # Deploy always contributes the packaging obligation, even when the
    # cross-layer union selects the `full` profile (whose base set has no
    # packaging lane). A union of risks must never reduce verification.
    if profile_name == ProfileName.FULL.value or any(
            category in matched_cats for category in ("deploy", "unclassified", "unclassified_empty")):
        required_lanes = set(required_lanes) | {"packaging"}

    required_lanes = set(required_lanes)
    if "unit_tests" in required_lanes:
        required_lanes.add("hazards")
    if profile_name in {ProfileName.STORAGE.value, ProfileName.HTTP.value, ProfileName.FULL.value}:
        required_lanes.add("load")
    if profile_name in {ProfileName.STORAGE.value, ProfileName.FULL.value}:
        required_lanes.add("ha")
    paths = manifest.get("changed_paths", [])
    # Evaluation is tooling regardless of its package location (#508).
    # Exercise its real retrieval consumers as well as unit scoring tests;
    # these synthetic lanes do not substitute for production semantic checks.
    if any(_match_any(path, ["src/rosetta/eval/**", "scripts/eval_retrieval.py"])
           and not path.replace("\\", "/").endswith((".md", ".markdown")) for path in paths):
        required_lanes.update({"simulation", "gate_l1"})
    if any(_match_any(path, ["Taskfile.yml", "taskfiles/**", "scripts/tools/**", "requirements*.txt",
                              "locks/**", "scripts/dependency_lock.py", "scripts/prepare_python.py",
                              "scripts/agent_doctor.py", "scripts/ci_evidence.py", "scripts/review_tooling.py",
                              "scripts/acceptance_evidence.py", ".github/workflows/ci.yml"])
           for path in paths):
        required_lanes.update({"simulation", "gate_l1", "load", "ha", "packaging"})
    if profile_name in {ProfileName.HTTP.value, ProfileName.FULL.value}:
        required_lanes.add("agent_probes")
    if (profile_name == ProfileName.FULL.value and (not paths or
            any(category in matched_cats for category in ("unclassified", "unclassified_empty")))) or any(
            _match_any(path, ["src/rosetta/retrieve/**", "src/rosetta/ingest/embed.py",
                              "src/rosetta/ingest/context.py",
                              "src/rosetta/ingest/representation.py", "src/rosetta/ingest/rules_version.py",
                              *RULE_MODULE_PATHS])
            for path in paths):
        required_lanes.add("eval_retrieval")
    if any(_match_any(path, SIMULATION_TEST_INPUTS) for path in paths):
        required_lanes.add("simulation")
    if any(_match_any(path, ["scripts/verify_placement.py", "tests/test_placement.py",
                            "tests/test_ha_cluster.py", "scripts/airgap/collection-policy.env",
                            "charts/qdrant-openshift.values.yaml", ".github/workflows/ha.yml"])
           for path in paths):
        required_lanes.add("ha")
    if any(_match_any(path, ["scripts/loadtest.py", "scripts/make_synthetic_pdf.py", "tests/test_load_tier.py", ".github/workflows/load.yml"])
           for path in paths):
        required_lanes.add("load")
    return required_lanes


def build_acceptance_summary(
    manifest: dict[str, Any],
    lane_statuses: dict[str, str],
) -> CandidateAcceptanceSummary:
    raw_profile = manifest.get("profile", ProfileName.FULL.value)
    profile_name = raw_profile.get("name", ProfileName.FULL.value) if isinstance(raw_profile, dict) else str(raw_profile)
    required = required_lanes(manifest)

    head_sha = str(manifest.get("head_sha", ""))
    base_sha = str(manifest.get("base_sha", ""))
    execution_sha = str(manifest.get("execution_sha", ""))

    lanes_to_evaluate = list(ALL_KNOWN_LANES)
    for extra in lane_statuses:
        if extra != "reviewer" and extra not in lanes_to_evaluate:
            lanes_to_evaluate.append(extra)

    lane_evaluations: list[LaneEvaluation] = []
    blocking_lanes: list[LaneEvaluation] = []

    for name in lanes_to_evaluate:
        req = name in required
        status = lane_statuses.get(name)
        evaluation = evaluate_lane(name, req, status)
        lane_evaluations.append(evaluation)
        if evaluation.blocks_readiness:
            blocking_lanes.append(evaluation)

    all_prereqs_met = len(blocking_lanes) == 0
    verification_status = "passed" if all_prereqs_met else "incomplete"

    # Build Markdown Summary
    md_lines: list[str] = [
        "## Candidate Technical Verification",
        "",
        f"- **Selected Profile**: `{profile_name}`",
        f"- **Head SHA**: `{head_sha}`",
        f"- **Base SHA**: `{base_sha}`",
        f"- **Execution SHA**: `{execution_sha}`",
        f"- **Prerequisite Obligations**: `{'ALL_MET' if all_prereqs_met else 'UNMET_OBLIGATIONS'}`",
        f"- **Technical Verification**: `{verification_status}`",
        "",
        "### Verification Lanes",
        "| Lane | Required | Reported Status | Evaluation | Notes |",
        "|---|---|---|---|---|",
    ]

    for l in lane_evaluations:
        status_str = l.reported_status if l.reported_status is not None else "*missing*"
        md_lines.append(
            f"| `{l.name}` | {'Yes' if l.required else 'No'} | `{status_str}` | **{l.state.value}** | {l.notes} |"
        )

    md_lines.append("")
    md_lines.append("### Maintainer Merge Authority")
    md_lines.append(f"- **Prerequisite Obligations**: `{'ALL_MET' if all_prereqs_met else 'UNMET_OBLIGATIONS'}`")
    md_lines.append(f"- **Technical Verification**: `{verification_status}`")
    md_lines.append("- **Maintainer Merge Decision**: `pending`")
    md_lines.append("- **Maintainer**: `@yonatan895`")
    md_lines.append(
        "- **Rationale**: Agents never merge pull requests or modify repository access rules. "
        "CI verifies technical obligations only and does not approve code or change PR state. "
        "Only yonatan895 marks ready, requests changes or merges."
    )
    md_lines.append("")

    markdown_report = "\n".join(md_lines)

    return CandidateAcceptanceSummary(
        profile=profile_name,
        head_sha=head_sha,
        base_sha=base_sha,
        execution_sha=execution_sha,
        lanes=lane_evaluations,
        all_prerequisites_met=all_prereqs_met,
        verification_status=verification_status,
        markdown_report=markdown_report,
    )


# -----------------------------------------------------------------------------
# CLI Entrypoints
# -----------------------------------------------------------------------------

def changed_paths(base: str | None, head: str = "HEAD", *, cwd: pathlib.Path | None = None) -> list[str]:
    """Read NUL-delimited path identities, retaining both sides of a rename.

    Missing/unreadable data yields the existing full unknown-impact selection.
    Never execute a candidate diff driver or normalize whitespace in filenames.
    """
    command = ["git", "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z", "--find-renames"]
    if base:
        command.append(f"{base}...{head}")
    command.append("--")
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, check=False)
        if result.returncode:
            return []
        fields = result.stdout.decode("utf-8").split("\0")
        if fields[-1] != "":
            return []
        fields.pop()
        paths = []
        while fields:
            status = fields.pop(0)
            count = 2 if status.startswith(("R", "C")) else 1
            if not re.fullmatch(r"(?:[ACDMRTUXB]|[RC][0-9]+)", status) or len(fields) < count:
                return []
            for _ in range(count):
                name = fields.pop(0)
                if not name:
                    return []
                paths.append(name)
        return paths
    except (OSError, UnicodeError):
        return []


def cmd_profile(args: argparse.Namespace) -> int:
    # 1. Resolve paths
    paths = args.files or changed_paths(args.base, args.head or "HEAD")

    decision = classify_paths(paths)
    manifest = generate_candidate_manifest(
        decision,
        head_sha=args.head,
        base_sha=args.base,
        execution_sha=args.execution,
    )

    manifest["changed_paths"] = paths
    manifest["required_lanes"] = sorted(required_lanes(manifest))
    out_path = pathlib.Path(args.out or "candidate-manifest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # Handle GitHub Output
    gh_output_path = args.github_output or os.environ.get("GITHUB_OUTPUT")
    if gh_output_path and os.path.exists(os.path.dirname(os.path.abspath(gh_output_path))):
        with open(gh_output_path, "a", encoding="utf-8") as f:
            f.write("lanes=" + json.dumps(manifest["required_lanes"]) + "\n")
            f.write(f"profile={decision.profile.value}\n")
            f.write(f"needs_qdrant={str(decision.needs_qdrant).lower()}\n")
            f.write(f"needs_vllm={str(decision.needs_vllm).lower()}\n")
            f.write(f"needs_openobserve={str(decision.needs_openobserve).lower()}\n")
            f.write(f"needs_agent={str(decision.needs_agent).lower()}\n")
            f.write(f"test_focus={decision.test_focus}\n")

    if not args.quiet:
        print(decision.profile.value)

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review Tooling for Increment B (Issue #411)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_prof = subparsers.add_parser("profile", help="Select profile and emit candidate runtime manifest")
    p_prof.add_argument("--base", help="PR base commit SHA")
    p_prof.add_argument("--head", help="PR head commit SHA")
    p_prof.add_argument("--execution", help="CI test-merge execution commit SHA")
    p_prof.add_argument("--files", nargs="*", help="Explicit list of changed file paths to classify")
    p_prof.add_argument("--out", default="candidate-manifest.json", help="Path to write manifest JSON")
    p_prof.add_argument("--github-output", help="Path to GITHUB_OUTPUT file")
    p_prof.add_argument("--quiet", action="store_true", help="Do not print profile to stdout")
    p_prof.set_defaults(func=cmd_profile)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
