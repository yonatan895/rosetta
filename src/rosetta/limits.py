"""The limits a site may change: one table, read by the processes and by the deploy check
(docs/deploy.md#limits-file).

A limit is a constant of the code whose right value depends on the site. The operator writes only
the ones to change, in limits.yaml beside the operator file. Each reaches every process that holds
it as an environment variable; a limit left out keeps its default and renders nothing.

An entry of LIMITS is the whole declaration: the file check, the editor's schema, the chart values
and their schema, the example file and the reference table follow from it. A limit that protects an
account from suspension, a security boundary or stored content has its default as its maximum, so
the file can only lower it, or has no entry.

It imports nothing of the package and runs under Python 3.9: the bastion loads this file alone
(scripts/airgap/limits_file.py)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Union

# Evaluated at import, where the bastion's python3 may be 3.9.
Number = Union[int, float]  # noqa: UP007

FILE = "limits.yaml"
# Each pod that reads limits, by its key in the chart values, and what restarts when one changes.
PODS: Mapping[str, str] = {
    "agent": "rag-agent",
    "openwebui": "rag-openwebui",
    "splunkGateway": "rag-splunk-gateway",
    "zosBridge": "rag-mcp-ftp",
}
_WHOLE = re.compile(r"-?(?:0|[1-9][0-9]{0,17})")
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")


def shown(value: Number) -> str:
    return str(int(value)) if float(value).is_integer() else repr(value)


@dataclass(frozen=True)
class Limit:
    name: str  # group.name, as the file writes it
    default: Number  # an int makes it a whole-number limit; every constant in `owners` holds this value
    minimum: Number
    maximum: Number
    env: Mapping[str, str]  # each pod that reads it, and the variable it reads there
    owners: tuple[str, ...]  # file:CONSTANT, or file:Class.field of a Setting
    what: str  # one sentence for the operator
    reached: str  # what a person sees when it is reached
    moves_with: str  # what else to look at when it changes

    @property
    def only_lowered(self) -> bool:
        return self.maximum == self.default

    def range(self) -> str:
        return f"{shown(self.minimum)} to {shown(self.maximum)}" + (", can only be lowered" if self.only_lowered else "")

    def parse(self, raw: str) -> Number:
        """A variable's text as the value, or ValueError with a fixed text."""
        whole = isinstance(self.default, int)
        if (_WHOLE if whole else _DECIMAL).fullmatch(raw):
            value: Number = int(raw) if whole else float(raw)
            if self.minimum <= value <= self.maximum:
                return value
        raise ValueError(f"{self.name} ({FILE}) must be a {'whole ' if whole else ''}number from {self.range()}")


# The table, by name.
LIMITS: tuple[Limit, ...] = (
    Limit(
        "chat.message_max_chars", 131072, 1000, 500000,
        {"agent": "CHAT_MAX_BODY_CHARS", "openwebui": "RAG_CHAT_MAX_BODY_CHARS"},
        ("src/rosetta/config.py:Settings.chat_max_body_chars",
         "charts/rosetta/files/openwebui/docs_pipe.py:DEFAULT_MAX_BODY_CHARS"),
        "Characters of one chat message, a pasted log for example; without CHAT_COMPACT_AT_TOKENS also of the whole chat.",
        "\"This message is longer than the documentation service accepts\", with the limit; older messages of a chat "
        "are left out to fit it.",
        "Nothing. The proxy in front of Open WebUI takes 1 MiB for one request, which is 500000 characters of Hebrew: "
        "the range ends there.",
    ),
    Limit(
        "reads.planner_chars", 4000, 2000, 60000,
        {"agent": "TOOL_RESEARCH_PLAN_OBSERVATION_CHARS"},
        ("src/rosetta/agent/answer_tools.py:PLAN_OBSERVATION_CHARS",
         "src/rosetta/config.py:Settings.tool_research_plan_observation_chars"),
        "Characters of each live read that the model sees while it chooses the next read.",
        "Nothing is shown. The model chooses from the start of a long result, so it does not follow a name further "
        "down. The answer has its own, larger share of the result.",
        "TOOL_RESEARCH_LISTING_ROWS: a member list is cut to the smaller of the two, at about 60 characters a row.",
    ),
    Limit(
        "splunk.max_templates", 12, 1, 200,
        {"agent": "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES", "splunkGateway": "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES"},
        ("src/rosetta/agent/splunk_tool.py:SITE_MAX_TEMPLATES", "src/rosetta/gateways/splunk.py:AGENT_MAX_TEMPLATES"),
        "Search templates of the Splunk gateway file that may be offered to the agent.",
        "The Splunk gateway refuses its file and does not start.",
        "LLM_MAX_MODEL_LEN: every offered template is described in the planning prompt.",
    ),
    Limit(
        "zos.max_listing_lines", 10000, 1000, 50000,
        {"zosBridge": "MCP_FTP_LISTING_MAX_LINES"},
        ("src/rosetta/mcp/directory.py:LISTING_MAX_LINES",),
        "Lines the z/OS bridge reads of one library's directory, one for each member.",
        "\"The bridge stopped reading the directory after 10000 lines, so the newest members may be missing.\"",
        "ZOWE_MCP_TIMEOUT_S: a longer directory must still arrive within the time of one z/OS call.",
    ),
)
BY_NAME: Mapping[str, Limit] = {entry.name: entry for entry in LIMITS}


@dataclass(frozen=True)
class Rule:
    """What must hold between limits, and between them and keys of the operator file (each with the
    default a deploy gives it). Judged only when one of its limits is changed, so a site without the
    file is never refused. `check` takes the values by limit and key name and says what is wrong, or
    "". The deploy check judges every rule; the processes in `pods`, which hold every value of it,
    judge it again at start. With `warns` it refuses nothing: airgap:validate prints it."""

    limits: tuple[str, ...]
    keys: Mapping[str, Number]
    check: Callable[[Mapping[str, Number]], str]
    pods: tuple[str, ...] = ()
    warns: bool = False


# The most live reads of one answer, over all sources (answer_tools.MAX_SOURCE_CALLS).
READS_PER_ANSWER = 12


def _planner_reads_fit(values: Mapping[str, Number]) -> str:
    reads = min(READS_PER_ANSWER, values["TOOL_RESEARCH_MAX_ZOS_CALLS"] + values["TOOL_RESEARCH_MAX_SPLUNK_CALLS"]
                + values["TOOL_RESEARCH_MAX_GITLAB_CALLS"])
    most = int(values["LLM_MAX_MODEL_LEN"] * 3.5 / 2 / reads)  # half the window, at 3.5 characters a token
    if values["reads.planner_chars"] <= most:
        return ""
    return (f"the {shown(reads)} live reads one answer may make would fill more than half of the model's window; with "
            f"this LLM_MAX_MODEL_LEN and these call limits it can be at most {most}")


def _listing_rows_fit(values: Mapping[str, Number]) -> str:
    if values["TOOL_RESEARCH_LISTING_ROWS"] * 60 <= values["reads.planner_chars"]:
        return ""
    return "a member list of TOOL_RESEARCH_LISTING_ROWS rows, at about 60 characters each, is cut to this limit"


RULES: tuple[Rule, ...] = (
    Rule(("reads.planner_chars",),
         {"LLM_MAX_MODEL_LEN": 262144, "TOOL_RESEARCH_MAX_ZOS_CALLS": 2, "TOOL_RESEARCH_MAX_SPLUNK_CALLS": 2,
          "TOOL_RESEARCH_MAX_GITLAB_CALLS": 2}, _planner_reads_fit, pods=("agent",)),
    Rule(("reads.planner_chars",), {"TOOL_RESEARCH_LISTING_ROWS": 50}, _listing_rows_fit, warns=True),
)


def broken(value: Callable[[str], Union[Number, None]], *, pod: str = "",  # noqa: UP007
           warns: bool = False) -> Iterator[tuple[str, str]]:
    """(limit name, what is wrong) for each rule that does not hold, of those `pod` judges or of all.
    `value` gives a limit or a key by name, None where it keeps its default."""
    for rule in RULES:
        if rule.warns is not warns or (pod and pod not in rule.pods):
            continue
        given = {name: value(name) for name in (*rule.limits, *rule.keys)}
        changed = [name for name in rule.limits if given[name] not in (None, BY_NAME[name].default)]
        defaults = {**{name: BY_NAME[name].default for name in rule.limits}, **rule.keys}
        said = rule.check({name: defaults[name] if known is None else known
                           for name, known in given.items()}) if changed else ""
        if said:
            yield changed[0], said


def read(name: str, pod: str, environ: Mapping[str, str]) -> Number:
    """One limit as this process holds it; ValueError with a fixed text on a value it does not take."""
    entry = BY_NAME[name]
    raw = environ.get(entry.env[pod], "")
    return entry.parse(raw) if raw else entry.default


def startup_line(pod: str, environ: Mapping[str, str]) -> str:
    """The one log line of a process at start: the names of its changed limits, never a value. ""
    without one, so a site without the file logs what it did."""
    changed = [entry.name for entry in LIMITS if pod in entry.env and read(entry.name, pod, environ) != entry.default]
    return json.dumps({"action": "limits_changed", "limits": changed}) if changed else ""
