#!/usr/bin/env python3
"""Site tunables: where a Setting an operator may set is declared.

scripts/airgap/key_table.py stays the one registry of operator keys; this module is
where a new tunable is declared, and each declaration becomes an entry of that one registry.

Strictly stdlib-only (`python3 -I`-safe on the bastion). One entry in TUNABLES is the whole
declaration: the key (the Setting's environment name), its type, the operator range or
choices, the Setting's default, the pods that read it, its class, and what unset means when
the default lies outside the operator range. Everything else follows from the entry and is
either read from it at run time or written by `operator_keys.py --write`:

- the operator key (operator_keys.OPERATOR_KEYS, so airgap:config show/check know it);
- the refusal at validate (model_config.py) and in the values mapper (map_values.py);
- the chart values `tunables.<pod>.<KEY>`, written only for a key that is set;
- the chart schema subtree that refuses at render (generated);
- the pod environment: the chart's one block, included once per pod template;
- the airgap.env.example lines (generated);
- the block validate and deploy print, and the refusal of a key given on the task command
  line, which does not carry tunables.

One parsing rule for every tunable. An integer is decimal digits with an optional leading
minus; a number is a plain decimal (digits, optionally a point and digits); a boolean is
exactly true or false; a choice is one of the listed words; a text matches its pattern as a
whole (a list of names, written so the chart schema reads it alike). No sign prefix "+", exponent,
underscore or surrounding blank. An empty value is unset. Whatever these accept the agent
reads as the same value, and whatever the agent would refuse for a key alone they refuse
first (tests/test_tunables_registry.py holds both over every entry). The agent's start-up
rules that compare a tunable with other keys (research mode's and tool research's) are
restated in model_config.py, which refuses those combinations first too.

Rules an entry keeps (the same test file holds each for every entry):
- the operator range lies inside the Setting's Field range, and holds the default unless
  `unset_means` says what the default does;
- no value in the range means "no limit" or switches a guard off; one exception, by the
  maintainer's decision of 2026-12-10: STATE_OF_PLAY_ZOS_STRIP_ENABLED, which lets a chat holding
  a z/OS reading be written up with each reading replaced, while every reader of the site
  repository may read the allowlisted libraries (docs/deploy.md#state-of-play);
- unset renders nothing, so a deployment without the key is unchanged byte for byte;
- a refusal names the key and its range, never the supplied text;
- it declares its lifecycle class, and a rollout or compat entry the evidence that ends it and
  a review date (operator_keys.LIFECYCLES; operator_keys.py --check refuses an entry without
  them and names each missing field).
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Union

# The agent's own list of its tools, as a plain module: the bastion has the file and not the package's
# dependencies. Searched after the standard library.
_NAMES = Path(__file__).resolve().parents[2] / "src" / "rosetta" / "tool_names.py"
sys.path.append(str(_NAMES.parent))
import tool_names

sys.path.remove(str(_NAMES.parent))

# Evaluated at import, where the operator host's python3 may be 3.9: no `int | float` here
# (annotations are never evaluated in this module, so they keep the short form).
Value = Union[int, float, bool, str]  # noqa: UP007


class Refusals(ValueError):
    """Every refusal of a check at once, none twice: `texts`, each a fixed message. The first is the error's own message."""

    def __init__(self, texts: Iterable[str]) -> None:
        self.texts = tuple(dict.fromkeys(texts))
        super().__init__(self.texts[0])


def texts_of(exc: ValueError) -> tuple[str, ...]:
    return getattr(exc, "texts", None) or (str(exc),)


def print_refusals(exc: ValueError) -> None:
    for text in texts_of(exc):
        print(f"FAIL: {text}", file=sys.stderr)


def parse_strict_bool(name: str, raw: str, default: bool) -> bool:
    """An operator boolean key (not a tunable): unset/empty keeps the default; true/1/yes and
    false/0/no (any case) are accepted. The diagnostic names the key, never the value.
    model_config.py's checks, the values mapper and a lifted range all read the key with it."""
    if raw == "":
        return default
    low = raw.lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ValueError(f"{name} must be true/false")


# The operator's record that scripts/airgap/long_answer_check.sh passed, and the first name of that key,
# which still counts while the key itself is unset.
LONG_ANSWER_KEY = "LONG_ANSWER_CHECK_PASSED"
LONG_ANSWER_FIRST_NAME = "TOOL_RESEARCH_SPLUNK_PACED_CHECK"


def long_answers_allowed(values: Mapping[str, str]) -> bool:
    """Whether a tool-research answer may take 300 seconds or more (ADR-0017 D6)."""
    key = LONG_ANSWER_KEY if values.get(LONG_ANSWER_KEY, "") else LONG_ANSWER_FIRST_NAME
    return parse_strict_bool(key, values.get(key, ""), False)


# Pods whose template includes the chart's "rosetta.tunablesEnv" block.
PODS: tuple[str, ...] = ("agent", "ingest")
# operational: timing, sizing and switches that leave what was retrieved and answered alone.
# measured: a value away from the default leaves the configuration the release was
# evaluated with; validate and deploy name every such key.
CLASSES: tuple[str, ...] = ("operational", "measured")
KINDS: tuple[str, ...] = ("int", "float", "bool", "enum", "str")
SECTION = "Site tunables (bounded; unset keeps the application default)"
EXAMPLE_BEGIN = "# >>> site tunables: generated by scripts/airgap/operator_keys.py --write, do not edit"
EXAMPLE_END = "# <<< site tunables"
# The runner wrapper (scripts/tools/run-task.sh) passes the names of the KEY=value
# arguments it saw here; names only, never a value.
TASK_VARIABLES_ENV = "RUN_TASK_VARIABLE_NAMES"

_INTEGER = re.compile(r"-?[0-9]{1,18}")
_NUMBER = re.compile(r"-?[0-9]{1,18}(?:\.[0-9]{1,18})?")


@dataclass(frozen=True)
class Tunable:
    name: str
    kind: str  # one of KINDS
    default: Value  # the Setting's default
    pods: tuple[str, ...]
    klass: str  # one of CLASSES
    description: str
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[str, ...] = ()
    # Set when the Setting's default lies outside the operator range (a 0 that means
    # "none"): what leaving the key unset does. The default is then reachable only by unset.
    unset_means: str = ""
    # A text ("str"): one to `most` comma-separated names (0: one sentence, no list), each matching `pattern` (written so
    # Python and the chart schema read it alike); `shape` says it in words, `example` is one.
    # `id_chars` (0: none) bounds each name's part before any "(", checked here and by the
    # agent's Settings only: the chart's pattern engine refuses nested repeats whose maximum
    # counts multiply past 1000, so `pattern`'s own bounds times `most` must stay at or below it.
    pattern: str = ""
    most: int = 0
    id_chars: int = 0
    shape: str = ""
    example: str = ""
    # A number whose range widens to `lifted_maximum` while `long_answers_allowed`, whose key is
    # `lifted_by` (the one dependent range: ADR-0017 D6 lifts the mode deadline's interim bound).
    # `minimum`/`maximum` stay the range without it, and its message.
    lifted_by: str = ""
    lifted_maximum: int | float | None = None
    # The birth rule (operator_keys.LIFECYCLES): why the key exists; a rollout or compat key
    # also names the evidence that ends it and its review date (YYYY-MM-DD).
    lifecycle: str = ""
    exit_evidence: str = ""
    review_by: str = ""
    # A boolean whose true needs the operator boolean key `needs` true as well (the one
    # dependent switch: ADR-0017 D1's (as proposed) answer from observations alone needs the wording of the
    # Live Evidence Protocol). True without it is refused with needs_message(), here and by the
    # agent's Settings; false needs nothing, and unset it is false where the needed key is.
    needs: str = ""
    # What must hold for the key to act at all, as the code that uses it decides (OperatorKey.acts_with has the
    # form); empty: it always acts. Set while that does not hold, it is named by validate, deploy and
    # airgap:config check.
    acts_with: str = ""
    # The key's field in models.yaml, when its value follows from the served reasoning model
    # (operator_keys.OperatorKey.model_field).
    model_field: str = ""
    # The words of such a field that is a list: `pattern` takes them, and `none` for an empty list.
    items: tuple[str, ...] = ()
    # Such a key that has no meaning outside models.yaml: it is set there and nowhere else, so
    # the operator file neither lists it nor takes it.
    models_only: bool = False

    @property
    def names_pattern(self) -> str:
        """The whole value's pattern: one to `most` names joined by commas, or one sentence."""
        if not self.most:
            return f"(?:{self.pattern})"
        return f"(?:{self.pattern})(?:,(?:{self.pattern})){{0,{self.most - 1}}}"

    @property
    def setting(self) -> str:
        """The config.Settings field: the key is the Setting's environment name."""
        return self.name.lower()

    def shown_range(self) -> str:
        if self.kind == "bool":
            return "true/false"
        if self.kind == "enum":
            return ", ".join(self.choices)
        if self.kind == "str":
            return self.shape
        return f"{shown(self.minimum)} to {shown(self.maximum)}"  # type: ignore[arg-type]

    def message(self) -> str:
        """The one refusal of this key: its name and range, never the supplied text."""
        noun = {"int": "an integer from ", "float": "a number from ", "bool": "", "enum": "one of ",
                "str": ""}[self.kind]
        lifted = (f" without {self.lifted_by}=true ({shown(self.minimum)} to {shown(self.lifted_maximum)} with it)"  # type: ignore[arg-type]
                   if self.lifted_by else "")
        return f"{self.name} must be {noun}{self.shown_range()}{lifted}"

    def needs_message(self) -> str:
        """The refusal of this key true without the key it needs: names only, never a value."""
        return f"{self.name}=true needs {self.needs}=true"

    def parse(self, raw: str, values: Mapping[str, str] | None = None) -> Value:
        """The operator's text as the typed value, or ValueError with the fixed message.
        `values` (the operator's keys) decides a lifted range; without it the range is unlifted."""
        if self.lifted_by:
            try:
                on = values is not None and long_answers_allowed(values)
            except ValueError:
                on = False  # the key's own boolean check refuses that spelling, once
            held = Tunable(self.name, self.kind, self.default, self.pods, self.klass, self.description,
                           minimum=self.minimum, maximum=self.lifted_maximum if on else self.maximum)
            try:
                return held.parse(raw)
            except ValueError:
                raise ValueError(f"{held.message()} with {self.lifted_by}=true" if on else self.message()) from None
        if self.kind == "bool":
            if raw in ("true", "false"):
                return raw == "true"
        elif self.kind == "enum":
            if raw in self.choices:
                return raw
        elif self.kind == "str":
            if re.fullmatch(self.names_pattern, raw) and not (self.id_chars and any(
                    len(name.partition("(")[0]) > self.id_chars for name in raw.split(","))):
                return raw
        else:
            pattern, convert = (_INTEGER, int) if self.kind == "int" else (_NUMBER, float)
            if pattern.fullmatch(raw):
                value: int | float = convert(raw)
                if self.minimum <= value <= self.maximum:  # type: ignore[operator]
                    return value
        raise ValueError(self.message())

    def schema(self) -> dict[str, object]:
        if self.kind == "bool":
            return {"type": "boolean"}
        if self.kind == "enum":
            return {"type": "string", "enum": list(self.choices)}
        if self.kind == "str":
            return {"type": "string", "pattern": f"^{self.names_pattern}$"}
        # A lifted range's narrower bound is the chart's template guard (rosetta.toolResearchPaced).
        return {"type": "integer" if self.kind == "int" else "number",
                "minimum": self.minimum, "maximum": self.lifted_maximum if self.lifted_by else self.maximum}


def shown(value: Value) -> str:
    """A value as the operator writes it and as the pod's environment holds it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


# The tools of tool research with scenarios in the site qualification command (ADR-0017 D8, D10): every
# tool has them, as config.TOOL_RESEARCH_QUALIFIED_TOOLS says (a test holds the scenarios to it).
QUALIFIED_TOOLS = tuple(tool_names.SOURCES)
_AGENT = ("agent",)
_INGEST = ("ingest",)
# What several keys wait for (Tunable.acts_with).
_SELECTS = "ANSWER_SELECT_ENABLED ANSWER_SELECT_CANDIDATES>ANSWER_HIT_LIMIT"
_EFFORT_SENT = "LLM_EFFORT_TRANSPORT=top_level/chat_template"
_TOOLS = "TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS"
_GITLAB = "/".join(tool_names.of("gitlab"))
_ZOS_TOOLS = f"{_TOOLS}={'/'.join(tool_names.ZOS_TOOLS)}"
_GITLAB_TOOLS = f"{_TOOLS}={_GITLAB}"
_LIVE_TOOLS = f"{_ZOS_TOOLS}/splunk_search/{_GITLAB}"
_AT_ONCE = "TOOL_RESEARCH_READS_PER_STEP>1"
_TEXT_FILES = "INGEST_TEXT_MD_ENABLED|INGEST_TEXT_TXT_ENABLED"
# The birth rule of the retrieval and rerank tuning keys: they exist to be measured.
_PAIRED_MEASUREMENT = ("a paired retrieval measurement at a deployment decides the value: graduate to the "
                       "default or retire the key")
_PAIRED_REVIEW_BY = "2027-02-01"
# One Open WebUI group name of the *_TOOL_GROUPS keys: any script, a backslash and inner blanks.
_GROUP_NAME = r"[^\s,\"'$](?:[^,\"'$\t\r\n]{0,118}[^\s,\"'$])?"
_GROUP_SHAPE = ("at most 8 group names of 1 to 120 characters, comma-separated, without quotes, '$' or blanks at "
                "either end of a name")
_ANSWER_MEASUREMENT = ("a paired answer measurement on the deployed model and the maintainer's sign-off of the prompt "
                       "bytes: graduate to the default or retire the key")
TUNABLES: tuple[Tunable, ...] = (
    # Answer depth beside ANSWER_HIT_LIMIT (docs/agent.md#candidate-selection and
    # #neighbour-expansion); each switch keeps its own key.
    Tunable("ANSWER_SELECT_CANDIDATES", "int", 40, _AGENT, "measured",
            "Hits one retrieval offers candidate selection; at or below ANSWER_HIT_LIMIT selection "
            "makes no call.",
            minimum=2, maximum=100,
            model_field="evidence.select_candidates", acts_with=_SELECTS, lifecycle="capacity"),
    Tunable("ANSWER_SELECT_EXCERPT_CHARS", "int", 600, _AGENT, "measured",
            "Characters of each candidate's text the candidate-selection call reads; 8192 covers any "
            "whole chunk. Above 600 a prompt past the model window makes no call and the turn packs the "
            "retrieval order (docs/agent.md#candidate-selection).",
            minimum=100, maximum=8192,
            model_field="evidence.select_excerpt_chars", acts_with=_SELECTS, lifecycle="rollout",
            exit_evidence="the site night's ANSWER_SELECT_EXCERPT_CHARS arm result",
            review_by="2027-02-01"),
    Tunable("ANSWER_SELECT_IDENTIFIERS_ENABLED", "bool", False, _AGENT, "measured",
            "With ANSWER_SELECT_ENABLED on, a question that names an identifier (a message id, a member, a "
            "document number, a completion code) goes through candidate selection too, at one more search and "
            "the selection call. A place in its list goes only to a hit that carries the same named "
            "identifiers as the hit it replaces. False keeps the retrieval order. A trap question is never "
            "selected from (docs/agent.md#candidate-selection).",
            acts_with=_SELECTS, lifecycle="rollout",
            exit_evidence="the site night's ANSWER_SELECT_IDENTIFIERS_ENABLED arm result: graduate to the "
                          "default or retire the key",
            review_by="2027-02-01"),
    Tunable("ANSWER_NOT_FILED_ENABLED", "bool", False, _AGENT, "measured",
            "Each message identifier, completion code and manual number of a question is looked up in the "
            "whole index. One that no page documents is named in a line above the answer, and the model is told "
            "not to explain it; a question about nothing else gets page titles instead of excerpts. At most three "
            "more index reads, within 2 s. False looks up nothing (docs/agent.md#not-filed).",
            lifecycle="rollout",
            exit_evidence="the share of answers with not_filed in the feedback report, each such line checked "
                          "against the manuals: graduate to the default or retire the key",
            review_by=_PAIRED_REVIEW_BY),
    Tunable("ANSWER_SELECT_BY_NEED_ENABLED", "bool", False, _AGENT, "measured",
            "With ANSWER_SELECT_ENABLED on, the candidate-selection call lists what the question needs and "
            "the excerpts for each need. Every need gets its best excerpt before any gets its second. When two "
            "needs or more each have an excerpt of their own, a short choice is filled only to 8 excerpts, "
            "never past ANSWER_HIT_LIMIT; else the list is filled as without the key. False keeps one list of "
            "excerpts, filled to ANSWER_HIT_LIMIT (docs/agent.md#selection-by-need).",
            model_field="evidence.select_by_need", acts_with=_SELECTS, lifecycle="rollout", exit_evidence=_ANSWER_MEASUREMENT,
            review_by=_PAIRED_REVIEW_BY),
    Tunable("ANSWER_SELECT_TIMEOUT_S", "int", 0, _AGENT, "operational",
            "Seconds an ordinary turn's candidate-selection call may take; then the call is "
            "cancelled and the turn packs the retrieval order, as when selection fails. A research "
            "turn's call takes the smaller of this and RESEARCH_STAGE_BUDGET_S.",
            minimum=1, maximum=299,
            unset_means="keeps no bound of its own (the model client's timeout and the request "
                        "deadline, as before)",
            acts_with=_SELECTS, lifecycle="capacity"),
    # One model's share of REQUEST_MAX_CONCURRENT (docs/agent.md#served-models).
    Tunable("LLM_MAX_CONCURRENT", "int", 0, _AGENT, "operational",
            "Requests one agent replica answers with this model at a time, inside REQUEST_MAX_CONCURRENT; "
            "the model's further requests wait as REQUEST_QUEUE_MAX and REQUEST_QUEUE_WAIT_S say, without "
            "a place in the total, and are refused at once where REQUEST_QUEUE_MAX is 0.",
            minimum=1, maximum=1000, unset_means="leaves only the total",
            model_field="max_concurrent", models_only=True, lifecycle="capacity"),
    # A model's answer depths (Settings.reasoning_depth_effort); the standard one keeps its two keys.
    Tunable("LLM_REASONING_EFFORT_QUICK", "enum", "lowest", _AGENT, "measured",
            "Effort of an answer at the quick depth: lowest is the lowest LLM_REASONING_EFFORTS lists; another "
            "must be listed there. Auxiliary calls (selection, planning, image reading, the retry after a "
            "length cut) keep the lowest, whatever this says.",
            choices=("lowest", "low", "medium", "high", "xhigh"),
            model_field="reasoning.quick", models_only=True, acts_with=_EFFORT_SENT, lifecycle="capacity"),
    Tunable("LLM_REASONING_EFFORT_THOROUGH", "enum", "highest", _AGENT, "measured",
            "Effort of an answer at the thorough depth: highest is the highest LLM_REASONING_EFFORTS lists; "
            "another must be listed there.",
            choices=("highest", "low", "medium", "high", "xhigh"),
            model_field="reasoning.thorough", models_only=True, acts_with=_EFFORT_SENT, lifecycle="capacity"),
    # A model's tools (docs/agent.md#served-models): narrows what the site allows, never adds.
    Tunable("LLM_TOOLS", "str", "", _AGENT, "measured",
            "Tools this model may use, of those the site allows (TOOL_RESEARCH_TOOLS, and dataset_read with "
            "ZOS_READ_ENABLED); an empty list gives it none. dataset_read also decides the read of a data set "
            "that a question names.",
            unset_means="gives the model every tool the site allows",
            pattern="|".join(("none", *QUALIFIED_TOOLS)), most=len(QUALIFIED_TOOLS),
            shape="none, or tool names, comma-separated", example="manuals_search",
            model_field="tools", items=QUALIFIED_TOOLS, models_only=True, lifecycle="switch"),
    Tunable("LLM_MODES", "str", "", _AGENT, "measured",
            "Modes this model answers in, of those the site has on: research (RESEARCH_MODE_ENABLED) and coding "
            "(ANSWER_CODING_MODE_ENABLED); an empty list gives it neither. Live tools are not a mode here: "
            "an empty list of tools (LLM_TOOLS) takes them away.",
            unset_means="gives the model every mode the site has on",
            pattern="none|research|coding", most=2, shape="none, or research and coding, comma-separated",
            example="research",
            model_field="modes", items=("research", "coding"), models_only=True, lifecycle="switch"),
    Tunable("LLM_TEMPERATURE", "float", 0.2, _AGENT, "measured",
            "Sampling temperature of this model's answers. A request's own temperature comes first, and the "
            "calls that fix theirs (selection, planning, image reading) keep it.",
            minimum=0, maximum=2,
            model_field="temperature", models_only=True, lifecycle="capacity"),
    # The final answer call's output cap beside the two reserves (docs/agent.md#answer-output-ceiling).
    Tunable("LLM_ANSWER_OUTPUT_CEILING", "int", 0, _AGENT, "measured",
            "Raises the final answer call's max_tokens from the output reserve plus the thinking reserve "
            "to the window room the counted prompt leaves, up to this value; prompt packing is unchanged "
            "and a value at or below the reserves' sum changes nothing. A turn carrying images keeps that "
            "sum: an image's cost is a reserve, not a count. A large prompt whose count could not be "
            "verified is still sent with no cap, as before. "
            "LLM_MAX_MODEL_LEN must not exceed the window the endpoint serves, and this value must not "
            "exceed the endpoint's own output limit. "
            "The answer call's timeouts still bound how long it may run (docs/agent.md#answer-output-ceiling).",
            minimum=1, maximum=131072,
            unset_means="keeps the cap at LLM_RESERVED_OUTPUT_TOKENS plus the path's thinking reserve",
            model_field="output.ceiling", acts_with="LLM_ANSWER_OUTPUT_CEILING>LLM_RESERVED_OUTPUT_TOKENS+LLM_THINKING_RESERVE_TOKENS_SIMPLE|"
                      "LLM_ANSWER_OUTPUT_CEILING>LLM_RESERVED_OUTPUT_TOKENS+LLM_THINKING_RESERVE_TOKENS_COMPLEX",
            lifecycle="capacity"),
    Tunable("LLM_LARGE_PROMPT_BUDGET_ENABLED", "bool", False, _AGENT, "measured",
            "Where a completion counts prompts (a gateway without /tokenize, or "
            "LLM_TOKEN_COUNT_SOURCE=completion_usage), a large prompt (128 KiB of text and more) is not "
            "counted when its size in bytes proves that it fits. An answer prompt of any size that was not "
            "counted and whose size in bytes leaves less room than the full output cap, but at least half "
            "of it, is sent with that room as its cap instead of none. LLM_MAX_MODEL_LEN must not exceed the "
            "window the endpoint serves (docs/agent.md#large-prompt-budget).",
            model_field="request.large_prompt_budget", lifecycle="rollout",
            exit_evidence="a site run with it on that shows fewer count timeouts and no more answers cut by "
            "the length limit",
            review_by="2027-02-01"),
    Tunable("LLM_LENGTH_RETRY_ENABLED", "bool", False, _AGENT, "measured",
            "A final answer cut by the length limit before any of its text was shown is asked once more "
            "at the lowest offered effort (not when that effort was used or efforts are not sent), and "
            "a planning reply cut by it once more at twice its cap, each only in the time the turn or "
            "stage has left; a retry never leaves less than the first answer "
            "(docs/agent.md#length-recovery).",
            lifecycle="rollout",
            exit_evidence="a site run with it on that shows cut answers recovered",
            review_by="2027-02-01"),
    Tunable("ANSWER_EXPAND_BUDGET", "int", 16, _AGENT, "measured",
            "Reading-order neighbours neighbour expansion adds per turn; ANSWER_EXPAND_ENABLED=false "
            "adds none.",
            minimum=1, maximum=128,
            model_field="evidence.expand_budget", acts_with="ANSWER_EXPAND_ENABLED", lifecycle="capacity"),
    Tunable("ANSWER_EXPAND_PER_HIT", "int", 4, _AGENT, "measured",
            "Reading-order neighbours neighbour expansion adds per hit.",
            minimum=1, maximum=16,
            acts_with="ANSWER_EXPAND_ENABLED", lifecycle="capacity"),
    # The reading window inside neighbour expansion (docs/deploy.md#reading-window).
    Tunable("ANSWER_WINDOW_ENABLED", "bool", False, _AGENT, "measured",
            "With neighbour expansion on, a hit whose document stores its reading position on every "
            "point gets the chunks within ANSWER_WINDOW_PER_SIDE positions either side instead of the "
            "two-page walk; a generation built before the position keeps the walk "
            "(docs/deploy.md#reading-window).",
            acts_with="ANSWER_EXPAND_ENABLED", lifecycle="rollout",
            exit_evidence="the site night's ANSWER_WINDOW_ENABLED arm result",
            review_by="2027-02-01"),
    Tunable("ANSWER_WINDOW_PER_SIDE", "int", 8, _AGENT, "measured",
            "Chunks the reading window reads before and after each hit.",
            minimum=1, maximum=32,
            acts_with="ANSWER_EXPAND_ENABLED ANSWER_WINDOW_ENABLED", lifecycle="rollout",
            exit_evidence="the site night's ANSWER_WINDOW_ENABLED arm result (goes or stays with that key)",
            review_by="2027-02-01"),
    Tunable("ANSWER_WINDOW_BUDGET", "int", 256, _AGENT, "measured",
            "Reading-window chunks one answer adds, nearest first and then by hit rank; when the prompt "
            "is full the farthest go first and a retrieved hit is never displaced. 0 adds none.",
            minimum=0, maximum=1024,
            model_field="evidence.window_budget", acts_with="ANSWER_EXPAND_ENABLED ANSWER_WINDOW_ENABLED", lifecycle="rollout",
            exit_evidence="the site night's ANSWER_WINDOW_ENABLED arm result (goes or stays with that key)",
            review_by="2027-02-01"),
    Tunable("ANSWER_WINDOW_HITS", "int", 8, _AGENT, "measured",
            "How many of the best-ranked hits, in the order the answer packs them, get a reading "
            "window; the rest keep the two-page walk. At or above the number of hits, every hit.",
            minimum=1, maximum=100,
            acts_with="ANSWER_EXPAND_ENABLED ANSWER_WINDOW_ENABLED", lifecycle="rollout",
            exit_evidence="the site night's ANSWER_WINDOW_ENABLED arm result (goes or stays with that key)",
            review_by="2027-02-01"),
    # The near passages (docs/deploy.md#near-passages).
    Tunable("ANSWER_NEAR_TOKENS", "int", 0, _AGENT, "measured",
            "Tokens of further text one answer reads around its hits, chosen by the question: of the "
            "passages within 8 places of a hit in the same manual, the ones closest in meaning to the "
            "question are added, best first, until this many tokens are used. 0 is off; 6000 is a first "
            "value to try. No model call and no new embedding. Not together with ANSWER_WINDOW_ENABLED. A "
            "generation built before the reading position adds none (docs/deploy.md#near-passages).",
            minimum=0, maximum=32000,
            model_field="evidence.near_tokens", lifecycle="rollout",
            exit_evidence="the site night's ANSWER_NEAR_TOKENS arm result beside its ANSWER_HIT_LIMIT and "
            "ANSWER_WINDOW_ENABLED arms",
            review_by="2027-02-01"),
    # The document front (docs/deploy.md#document-front).
    Tunable("ANSWER_DOCUMENT_FRONT_CHUNKS", "int", 0, _AGENT, "measured",
            "A question that names exactly one stored document and nothing inside it gets that "
            "document's first this-many chunks in reading order beside its hits, in the prompt room "
            "those leave; 20 is a first value to try. 0 is off. A generation built before the reading "
            "position adds none (docs/deploy.md#document-front).",
            minimum=0, maximum=128,
            model_field="evidence.document_front", lifecycle="rollout",
            exit_evidence="a paired answer run over questions that name one document: 0 against 20",
            review_by="2027-02-01"),
    # Research mode (ADR-0013).
    Tunable("RESEARCH_STAGE_BUDGET_S", "float", 30.0, _AGENT, "operational",
            "Seconds a research-mode turn may spend planning and starting follow-up searches.",
            minimum=1, maximum=900,
            acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_MAX_ROUNDS", "int", 2, _AGENT, "measured",
            "Planning rounds of a research-mode turn (ADR-0013 D4).",
            minimum=1, maximum=6,
            acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_MAX_SEARCHES", "int", 3, _AGENT, "measured",
            "Searches of a research-mode turn, the first one included; a round makes at most one, so "
            "the ceiling is the round ceiling plus one (ADR-0013 D4).",
            minimum=1, maximum=7,
            acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_MAX_PACKED_EXCERPTS", "int", 24, _AGENT, "measured",
            "Retrieved excerpts a research-mode or tool-research turn holds after its follow-up "
            "searches; the first search's are never dropped (docs/deploy.md#research-packed-cap).",
            minimum=1, maximum=256,
            model_field="evidence.research_excerpts", acts_with="RESEARCH_MODE_ENABLED|TOOL_RESEARCH_TOOLS=manuals_search", lifecycle="capacity"),
    Tunable("RESEARCH_PLAN_MAX_EXCERPTS", "int", 16, _AGENT, "measured",
            "Excerpts shown to research mode's planning call.",
            minimum=1, maximum=64,
            model_field="planning.research_excerpts", acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_PLAN_EXCERPT_CHARS", "int", 2000, _AGENT, "measured",
            "Characters of each excerpt shown to research mode's planning call.",
            minimum=100, maximum=4000,
            model_field="planning.research_excerpt_chars", acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_PLAN_MAX_TOKENS", "int", 8192, _AGENT, "measured",
            "Output tokens of research mode's planning call.",
            minimum=32, maximum=32768,
            model_field="planning.research_tokens", acts_with="RESEARCH_MODE_ENABLED", lifecycle="capacity"),
    Tunable("RESEARCH_SELECT_ENABLED", "bool", False, _AGENT, "measured",
            "With ANSWER_SELECT_ENABLED on, a research-mode turn keeps candidate selection: its first "
            "search is the selected list and the follow-up hits append after it. The selection call "
            "spends RESEARCH_STAGE_BUDGET_S (docs/agent.md#research-mode).",
            acts_with=f"RESEARCH_MODE_ENABLED {_SELECTS}", lifecycle="rollout",
            exit_evidence="the site night's arm result and its ADR amendment accepted",
            review_by="2027-02-01"),
    # Where the question stands in the answer prompt (docs/agent.md#4-prompt-assembly-and-budgets).
    Tunable("PROMPT_ORDER", "enum", "retrieval", _AGENT, "measured",
            "Order of the answer prompt's blocks. retrieval: the question before the excerpts, as before. "
            "stable_cache: an instruction line first, then context and excerpts, and the question after "
            "them, just before the closing instructions. Blocks are moved, not dropped, and the prompt is "
            "a little longer by that line; no other key moves the question "
            "(docs/agent.md#4-prompt-assembly-and-budgets). chat_first: as retrieval, but every turn of a chat has "
            "the same system message, and the instructions that only some questions get (code, SPL, live reads and "
            "others) open the last message. A model server that keeps the beginnings of prompts then does not read a "
            "long chat again when the kind of question changes. It needs such a server, all turns of a chat at the "
            "same replica of it, and CHAT_COMPACT_AT_TOKENS, without which little is gained. Answers have not been "
            "compared yet; /v1/answer does not change (docs/agent.md#chat-first).",
            choices=("retrieval", "stable_cache", "chat_first"),
            lifecycle="rollout",
            exit_evidence="a paired answer evaluation of the orders, two passes each (chat_first on long chats), and "
                          "the maintainer's choice of the order that stays",
            review_by="2027-02-01"),
    # The currency line of an answer citing a site document (docs/agent.md#the-currency-line).
    Tunable("CHAT_FOLLOWUP_TOPIC_ENABLED", "bool", False, _AGENT, "measured",
            "A follow-up is also searched as the latest earlier message that says what it is about, not "
            "simply the previous one (so the third turn after two short ones keeps its topic); one that "
            "holds only an identifier and pointing words ('and what about IEA501I?') gets that search "
            "too, and a complete question sharing no word with the earlier one is meant to get none (a "
            "word rule: a short new question can still be tied to the old topic). At most five "
            "earlier user messages within CHAT_MAX_TURNS are read, with no model call. Read only while "
            "CHAT_FOLLOWUP_ANCHOR_ENABLED is on (docs/agent.md#follow-up-topic). No existing key does "
            "this: the anchor key only switches the previous-message search on or off.",
            acts_with="CHAT_FOLLOWUP_ANCHOR_ENABLED", lifecycle="rollout",
            exit_evidence="a paired comparison on conversations of three or more turns, topic changes "
                          "included, and the maintainer's approval as the default",
            review_by="2027-02-01"),
    Tunable("ANSWER_CURRENCY_LINE_ENABLED", "bool", False, _AGENT, "measured",
            "A chat answer citing a document with a stored header ends with one code-written line per "
            "such document: its version, owner and status (docs/deploy.md#currency-line).",
            lifecycle="rollout",
            exit_evidence="the maintainer's approval of the line text and site documents that carry the header",
            review_by="2027-02-01"),
    Tunable("ANSWER_SCRIPT_CHECK_ENABLED", "bool", False, _AGENT, "measured",
            "The JCL, REXX, HLASM and C blocks of a coding answer are checked for their form by fixed "
            "rules, and the answer ends with what was checked and what was found, by line. No script is "
            "changed, compiled, run or sent (docs/deploy.md#script-check).",
            acts_with="ANSWER_CODING_MODE_ENABLED", lifecycle="rollout",
            exit_evidence="no false finding in the site's own scripts, and the maintainer's approval of "
                          "its texts",
            review_by="2027-02-01"),
    Tunable("ANSWER_SCRIPT_PLACES_ENABLED", "bool", False, _AGENT, "measured",
            "In a request to write a new script, a name (a step, an abend code) no longer narrows the search, "
            "and the first excerpts are kept for up to two sections of the site's guidance, one whole script "
            "from its shelf of approved scripts (at most 12000 characters, 145 full lines of 80 columns; a "
            "longer one is never sent, one with blank lines seldom) and one whole example from a manual, in place "
            "of the last ones. A request to change pasted code gets the guidance only, a question about a script nothing. Does "
            "nothing with ANSWER_CODING_MODE_ENABLED=false. No model call and no new ingest "
            "(docs/deploy.md#script-places).",
            acts_with="ANSWER_CODING_MODE_ENABLED", lifecycle="rollout",
            exit_evidence="a comparison of coding answers with and without it on the site's own requests, with "
                          "guidance and approved scripts ingested: graduate to the default or retire the key",
            review_by=_PAIRED_REVIEW_BY),
    # Live observations as stated evidence in the answer prompt (docs/agent.md#live-evidence).
    Tunable("ANSWER_OBSERVATION_EVIDENCE_ENABLED", "bool", True, _AGENT, "measured",
            "An answer prompt holding a live observation (z/OS, Splunk, GitLab) states the excerpts and "
            "the observations together as its evidence, so an answer may rest on an observation that no "
            "excerpt explains. False tells the model to answer from the excerpts alone (docs/deploy.md#live-evidence).",
            acts_with=f"ZOS_READ_ENABLED|TOOL_RESEARCH_TOOLS=splunk_search/{_GITLAB}", lifecycle="rollout",
            exit_evidence="a comparison of declined answers with it on at a deployment: retire the key",
            review_by="2027-02-01"),
    # Excerpt numbers in the answer text (docs/agent.md#excerpt-numbers).
    Tunable("ANSWER_EXCERPT_NUMBERS_ENABLED", "bool", False, _AGENT, "measured",
            "The answer prompt asks for the excerpt's number after each statement; the reader sees [#n] for a "
            "supplied excerpt and plain words for any other number, and a chat answer lists what each number "
            "names. The closing citation list and its check are unchanged.",
            model_field="evidence.excerpt_numbers", lifecycle="rollout", exit_evidence=_ANSWER_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    # Identifier lookups of a long pasted message (docs/agent.md#long-messages).
    Tunable("IDENTIFIER_LOOKUPS_ENABLED", "bool", False, _AGENT, "measured",
            "A message over the query length gets one exact lookup per distinct identifier its "
            "retrieval query leaves out, and a line naming those no supplied excerpt has an entry for "
            "(docs/deploy.md#identifier-lookups).",
            lifecycle="rollout",
            exit_evidence="a site trial of identifier lookups on a pasted log",
            review_by="2027-02-01"),
    Tunable("IDENTIFIER_LOOKUPS_MAX", "int", 24, _AGENT, "measured",
            "Exact identifier lookups of one message, in paste order; later identifiers are counted "
            "as not checked.",
            minimum=1, maximum=64,
            acts_with="IDENTIFIER_LOOKUPS_ENABLED", lifecycle="rollout",
            exit_evidence="a site trial of identifier lookups on a pasted log (goes or stays with IDENTIFIER_LOOKUPS_ENABLED)",
            review_by="2027-02-01"),
    Tunable("IDENTIFIER_LOOKUPS_CONCURRENCY", "int", 4, _AGENT, "operational",
            "Exact identifier lookups of one message running at a time.",
            minimum=1, maximum=16,
            acts_with="IDENTIFIER_LOOKUPS_ENABLED", lifecycle="capacity"),
    Tunable("IDENTIFIER_LOOKUPS_BUDGET_S", "float", 10.0, _AGENT, "operational",
            "Seconds the identifier lookups of one message may take; a lookup still running then is "
            "cancelled and counted as not checked. Keep it well below REQUEST_DEADLINE_S; nothing checks the pair.",
            minimum=1, maximum=60,
            acts_with="IDENTIFIER_LOOKUPS_ENABLED", lifecycle="capacity"),
    Tunable("IDENTIFIER_LOOKUPS_PACKED_EXCERPTS", "int", 32, _AGENT, "measured",
            "Retrieved excerpts a turn holds once identifier lookups have added theirs; the ordinary "
            "retrieval's are never dropped.",
            minimum=1, maximum=64,
            model_field="evidence.identifier_excerpts", acts_with="IDENTIFIER_LOOKUPS_ENABLED", lifecycle="rollout",
            exit_evidence="a site trial of identifier lookups on a pasted log (goes or stays with IDENTIFIER_LOOKUPS_ENABLED)",
            review_by="2027-02-01"),
    # Read whole (docs/deploy.md#read-whole). The name patterns restate config.READ_WHOLE_NAME_RULES.
    Tunable("READ_WHOLE_ENABLED", "bool", False, _AGENT, "measured",
            "An answer packs the whole text document or listed library member each hit is from, by "
            "rank, within READ_WHOLE_TOKEN_BUDGET, and opens with a line counting them "
            "(docs/deploy.md#read-whole).",
            lifecycle="rollout",
            exit_evidence="site measurements of the read-whole probe and of answers (docs/deploy.md)",
            review_by="2027-02-01"),
    Tunable("READ_WHOLE_TOKEN_BUDGET", "int", 65536, _AGENT, "measured",
            "Prompt tokens the documents read whole may take, by the packer's estimate; at most three "
            "quarters of the largest model window, so the question, the other excerpts and the output "
            "reserves keep room.",
            minimum=1024, maximum=786432,
            model_field="evidence.whole_read_tokens", acts_with="READ_WHOLE_ENABLED", lifecycle="capacity"),
    Tunable("READ_WHOLE_MAX_DOCUMENTS", "int", 4, _AGENT, "measured",
            "Documents or members among an answer's hits it tries to read whole, companions apart; each "
            "tried is counted, and fetched only when its count is within READ_WHOLE_MAX_CHUNKS, so this "
            "and the companion list bound the Qdrant reads of a turn (docs/deploy.md#read-whole).",
            minimum=1, maximum=16,
            acts_with="READ_WHOLE_ENABLED", lifecycle="capacity"),
    Tunable("READ_WHOLE_MAX_CHUNKS", "int", 256, _AGENT, "measured",
            "Chunks of one document read whole; a longer one is packed as before. 1024 chunks fill the "
            "largest window, and the order proof reads at most 1024 per section.",
            minimum=1, maximum=1024,
            acts_with="READ_WHOLE_ENABLED", lifecycle="capacity"),
    Tunable("READ_WHOLE_PAGE_SIZE", "int", 64, _AGENT, "operational",
            "Points one Qdrant read of the stage returns; larger pages mean fewer, bigger responses "
            "(256 holds about 1 MB of text).",
            minimum=8, maximum=256,
            acts_with="READ_WHOLE_ENABLED", lifecycle="capacity"),
    Tunable("READ_WHOLE_BUDGET_S", "float", 10.0, _AGENT, "operational",
            "Seconds the stage may take before the answer starts, and never more than half of what "
            "is left of REQUEST_DEADLINE_S (when that is unset, this alone); then the answer packs "
            "as before.",
            minimum=1, maximum=60,
            acts_with="READ_WHOLE_ENABLED", lifecycle="capacity"),
    Tunable("READ_WHOLE_LIBRARIES", "str", "", _AGENT, "measured",
            "Document ids of converted member libraries (text_to_pdf library --name), comma-separated: "
            "a hit in one is read whole as its member. A manual listed here is read by top-level "
            "section, which the line still calls a document.",
            unset_means="names no library",
            pattern=r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", most=64, id_chars=128,
            shape="at most 64 document ids of at most 128 characters, comma-separated",
            example="SITE-PROCLIB-SYSA",
            acts_with="READ_WHOLE_ENABLED", lifecycle="site-fact"),
    # Who may use a live source (docs/agent.md#tool-groups): the agent permits a source to these
    # groups and to nobody else, whatever its switches and a model's tool list say.
    Tunable("ZOS_TOOL_GROUPS", "str", "", _AGENT, "operational",
            "The Open WebUI groups whose members may use z/OS reads, comma-separated exact names (domain-qualified "
            "where the forest has several domains, docs/deploy.md#user-group-names), in single quotes when a name "
            "holds a backslash or a blank. Every OPENWEBUI_OIDC_ADMIN_ROLES value must be among them.",
            unset_means="permits nobody",
            pattern=_GROUP_NAME, most=8, shape=_GROUP_SHAPE, example="CORP\\mainframe-team", acts_with="ZOS_READ_ENABLED", lifecycle="site-fact"),
    Tunable("SPLUNK_TOOL_GROUPS", "str", "", _AGENT, "operational",
            "The Open WebUI groups whose members may use the Splunk tools, comma-separated exact names (domain-qualified "
            "where the forest has several domains, docs/deploy.md#user-group-names), in single quotes when a name "
            "holds a backslash or a blank. Every OPENWEBUI_OIDC_ADMIN_ROLES value must be among them.",
            unset_means="permits nobody",
            pattern=_GROUP_NAME, most=8, shape=_GROUP_SHAPE, example="CORP\\mainframe-team", acts_with="SPLUNK_GATEWAY_ENABLED", lifecycle="site-fact"),
    Tunable("GITLAB_TOOL_GROUPS", "str", "", _AGENT, "operational",
            "The Open WebUI groups whose members may use the GitLab tools, comma-separated exact names (domain-qualified "
            "where the forest has several domains, docs/deploy.md#user-group-names), in single quotes when a name "
            "holds a backslash or a blank. Every OPENWEBUI_OIDC_ADMIN_ROLES value must be among them.",
            unset_means="permits nobody",
            pattern=_GROUP_NAME, most=8, shape=_GROUP_SHAPE, example="CORP\\mainframe-team", acts_with="GITLAB_GATEWAY_ENABLED", lifecycle="site-fact"),
    Tunable("SITE_TOOL_GROUPS", "str", "", _AGENT, "operational",
            "The Open WebUI groups whose members may use the tools that the site wrote itself, comma-separated exact names "
            "as in ZOS_TOOL_GROUPS. It only narrows: a tool is offered to nobody who may not use every source that it reads.",
            unset_means="permits whoever may use every source that a tool reads",
            pattern=_GROUP_NAME, most=8, shape=_GROUP_SHAPE, example="CORP\\mainframe-team", acts_with="SITE_TOOLS_ENABLED", lifecycle="site-fact"),
    Tunable("SITE_TOOL_AUTHOR_GROUPS", "str", "", _AGENT, "operational",
            "The Open WebUI groups whose members may try a draft of a tool that the site writes itself on live data, comma-separated "
            "exact names as in ZOS_TOOL_GROUPS. A draft reads only what its author may use, and no other user gets it.",
            unset_means="permits nobody",
            pattern=_GROUP_NAME, most=8, shape=_GROUP_SHAPE, example="CORP\\tool-authors", acts_with="SITE_TOOLS_ENABLED", lifecycle="site-fact"),
    Tunable("READ_WHOLE_COMPANIONS", "str", "", _AGENT, "measured",
            "Text document ids or LIBRARY(MEMBER) names, comma-separated, read whole after the hits' "
            "documents when an answer read a library member whole, from the budget left, each once.",
            unset_means="names none",
            pattern=r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*(?:\([A-Z@#$][A-Z0-9@#$]{0,7}\))?", most=16,
            id_chars=128,
            shape="at most 16 text document ids or LIBRARY(MEMBER) names, ids of at most 128 "
                  "characters, comma-separated",
            example="SITE-PARMLIB-SYSA(IEASYM00)",
            acts_with="READ_WHOLE_ENABLED READ_WHOLE_LIBRARIES", lifecycle="site-fact"),
    Tunable("CHAT_STREAM_PROGRESS_ENABLED", "bool", False, _AGENT, "operational",
            "Progress frames on streaming chat turns that are not tool research; the keepalive comment "
            "does not depend on it.",
            lifecycle="rollout",
            exit_evidence="the maintainer's decision on progress frames for direct SSE clients (on is a default change)",
            review_by="2027-02-01"),
    # Chat auto-compact (docs/agent.md#chat-auto-compact); the docs Pipe reads the same value.
    Tunable("CHAT_COMPACT_AT_TOKENS", "int", 0, _AGENT, "measured",
            "A chat is sent whole until an answer's prompt (system text, chat, question and excerpts, without "
            "the text of its live reads, which is not sent again) reaches this many tokens; the model then "
            "writes a summary of the older part after that answer, and the newest messages stay word for word. "
            "While set, CHAT_MAX_TURNS and CHAT_MAX_PRIOR_TURN_CHARS have no effect. The summary holds its "
            "request slot for up to one more REQUEST_DEADLINE_S. With LLM_RESERVED_OUTPUT_TOKENS, the larger thinking "
            "reserve and the 128-token margin it must fit LLM_MAX_MODEL_LEN (docs/agent.md#chat-auto-compact).",
            minimum=32000, maximum=1000000,
            unset_means="keeps the last CHAT_MAX_TURNS messages, each cut to CHAT_MAX_PRIOR_TURN_CHARS",
            model_field="compact_at", lifecycle="capacity"),
    # The window of a goal (docs/deploy.md#goals); the worker of the goals reads them of the model that works on goals.
    Tunable("LLM_GOAL_WINDOW_TOKENS", "int", 0, _AGENT, "operational",
            "Tokens of this model's window that a goal may use (docs/deploy.md#goals), at most LLM_MAX_MODEL_LEN. No existing key "
            "does this: LLM_MAX_MODEL_LEN is the chat's window too. No value above 262144 has been measured.",
            minimum=65536, maximum=1000000,
            unset_means="uses the window up to 262144",
            model_field="task_window", lifecycle="capacity"),
    Tunable("LLM_GOAL_COMPACT_AT_TOKENS", "int", 0, _AGENT, "operational",
            "Tokens at which the conversation of a goal is made shorter, if earlier than it must be. The highest value leaves room "
            "for the longest answer, the results of a step and a summary; validate names it. CHAT_COMPACT_AT_TOKENS is for the chat only.",
            minimum=32768, maximum=900000,
            unset_means="waits until a longer conversation would no longer fit",
            model_field="task_compact_at", lifecycle="capacity"),
    # The caller's model key (docs/agent.md#caller-model-keys); the chart also serves the agent on
    # TLS and turns on Open WebUI's encryption of stored settings from the switch.
    Tunable("CALLER_MODEL_KEYS_ENABLED", "bool", False, _AGENT, "operational",
            "Each question's reasoning-model calls carry the user's own LiteLLM key, else their "
            "department's, never the site's; a user with neither is refused.",
            lifecycle="switch"),
    Tunable("DEPARTMENT_KEY_GROUPS", "str", "", _AGENT, "operational",
            "Open WebUI groups with a department key: \"Group name=entry\" pairs, comma-separated, an entry "
            "being a data key of Secret rag-department-keys. A user in two groups gets the first one listed. In "
            "single quotes when a name holds a backslash or a blank.",
            unset_means="gives no department a key",
            pattern=r"""[^ ,=\"'`$\x00-\x1f\x7f](?:[^,=\"'`$\x00-\x1f\x7f]{0,78}[^ ,=\"'`$\x00-\x1f\x7f])?=[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?""", most=12,
            shape="at most 12 pairs \"Group name=entry\", comma-separated; a name of at most 80 characters "
                  "without comma, equals sign, quote, dollar sign or backtick; an entry of at most 40 "
                  "lower-case letters, digits and hyphens",
            example="CORP\\storage-team=storage",
            lifecycle="site-fact"),
    # State of play (docs/agent.md#state-of-play); the chart also tells the docs Pipe
    # from the switch.
    Tunable("STATE_OF_PLAY_ENABLED", "bool", False, _AGENT, "operational",
            "A chat message that says only State of play asks for one: the agent writes an unverified "
            "draft of where the incident stands from that chat alone (one model call, no search).",
            lifecycle="switch"),
    Tunable("STATE_OF_PLAY_MAX_TOKENS", "int", 900, _AGENT, "measured",
            "Output tokens of a state of play beyond the thinking reserve; it stops a runaway draft "
            "and does not make it shorter.",
            minimum=200, maximum=4000,
            model_field="output.state_of_play", acts_with="STATE_OF_PLAY_ENABLED", lifecycle="capacity"),
    Tunable("STATE_OF_PLAY_ZOS_STRIP_ENABLED", "bool", False, _AGENT, "measured",
            "A chat that read from z/OS gets a state of play: each answer that read is replaced by a "
            "line naming what was read and when, and what later answers quoted stays. Premise: every "
            "reader of the site repository may read the allowlisted libraries (docs/deploy.md#state-of-play).",
            acts_with="STATE_OF_PLAY_ENABLED", lifecycle="switch"),
    # What the feedback store also keeps (ADR-0005, live and failed turns; replay of rated answers); the
    # notice the chart shows Open WebUI's users names it from the switch. model_config._store_is_on
    # refuses each without the store.
    Tunable("FEEDBACK_LIVE_AND_FAILED_ENABLED", "bool", False, _AGENT, "operational",
            "The feedback store also keeps answers that used z/OS, Splunk or GitLab, with the list of "
            "reads and never their text, and questions that ended in an error; both for at most 90 days. "
            "Records are screened for passwords first, and Open WebUI tells its users. Needs "
            "FEEDBACK_ENABLED=true (docs/deploy.md#feedback-live-and-failed).",
            lifecycle="switch"),
    Tunable("FEEDBACK_REPLAY_ENABLED", "bool", False, _AGENT, "operational",
            "The feedback store also keeps, with each answer, the earlier messages of its chat and which "
            "excerpts the model was given, so that a badly rated question can be asked again after a "
            "change. Kept only when all earlier answers of the chat are proven to be Rosetta's own and without "
            "z/OS, Splunk or GitLab. Open WebUI tells its users. Needs FEEDBACK_ENABLED=true (docs/deploy.md#feedback-replay).",
            lifecycle="switch"),
    # Tool-directed research (ADR-0017).
    Tunable("TOOL_RESEARCH_STAGE_BUDGET_S", "float", 20.0, _AGENT, "operational",
            "Seconds a tool-research turn may spend planning and reading before its one answer call.",
            minimum=1, maximum=900,
            acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_ANSWER_RESERVE_S", "float", 232.0, _AGENT, "operational",
            "Seconds a tool-research turn keeps for its one answer call; no wait of the stage runs into it.",
            minimum=1, maximum=299,
            acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_DEADLINE_S", "float", 0.0, _AGENT, "operational",
            "Operation deadline of a tool-research request, in seconds from handler entry.",
            minimum=1, maximum=299, unset_means="keeps the request deadline",
            lifted_by=LONG_ANSWER_KEY, lifted_maximum=3599,
            acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_STEPS", "int", 6, _AGENT, "measured",
            "Planning calls of a tool-research turn (ADR-0017 D2).",
            minimum=1, maximum=30,
            acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_ZOS_CALLS", "int", 2, _AGENT, "measured",
            "z/OS reads of a tool-research turn, step 0 included (ADR-0017 D2). A read with "
            "TOOL_RESEARCH_FOLLOW_ENABLED counts as one here; with its members counted, one question never makes "
            "more than 20 z/OS reads and 30 live reads in all.",
            minimum=1, maximum=20,
            acts_with=_ZOS_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_SOURCE_CALLS", "int", 12, _AGENT, "measured",
            "Reads of z/OS, Splunk and GitLab together of a tool-research turn, beside each "
            "source's own key (ADR-0017 D2).",
            minimum=1, maximum=30,
            acts_with=_LIVE_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_SPLUNK_CALLS", "int", 2, _AGENT, "measured",
            "Splunk searches of a tool-research turn; 3 or more needs a look at the shared Splunk "
            "user's search quota first (docs/deploy.md#splunk-searches-per-turn).",
            minimum=1, maximum=8,
            acts_with=f"{_TOOLS}=splunk_search", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_SPLUNK_TIMEOUT_S", "float", 60.0, _AGENT, "operational",
            "Seconds the agent waits for one Splunk search of a tool-research turn.",
            minimum=5, maximum=120,
            acts_with=f"{_TOOLS}=splunk_search", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_GITLAB_CALLS", "int", 2, _AGENT, "measured",
            "GitLab calls of a tool-research turn (reads, code searches and lists); the key can only lower the ceiling.",
            minimum=1, maximum=12,
            acts_with=_GITLAB_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_GITLAB_TIMEOUT_S", "float", 30.0, _AGENT, "operational",
            "Seconds the agent waits for one GitLab read of a tool-research turn.",
            minimum=5, maximum=120,
            acts_with=_GITLAB_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_MAX_SEARCHES", "int", 2, _AGENT, "measured",
            "Model-written manuals searches of a tool-research turn, apart from the first retrieval "
            "(ADR-0017 D2).",
            minimum=1, maximum=4,
            acts_with=f"{_TOOLS}=manuals_search", lifecycle="capacity"),
    # Tool research when the manuals have nothing (docs/agent.md#tool-directed-research).
    Tunable("TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED", "bool", True, _AGENT, "measured",
            "With a source tool listed, a tool-research turn whose first retrieval finds no usable "
            "excerpt still plans and reads, a fruitless follow-up search no longer ends the loop, and "
            "an answer may rest on what was read alone; needs ANSWER_OBSERVATION_EVIDENCE_ENABLED=true and "
            "is off with it unless set (docs/deploy.md#tool-research-without-excerpts).",
            needs="ANSWER_OBSERVATION_EVIDENCE_ENABLED",
            acts_with=_LIVE_TOOLS, lifecycle="rollout",
            exit_evidence="ANSWER_OBSERVATION_EVIDENCE_ENABLED retires: retire the key with it",
            review_by="2027-02-01"),
    # What only a live read showed, looked up in the manuals (docs/agent.md#codes-read).
    Tunable("TOOL_RESEARCH_CODE_LOOKUPS_ENABLED", "bool", False, _AGENT, "measured",
            "After the live reads of a tool-research turn, up to four message and abend codes that stand beside a "
            "failure in them, and whose entry no excerpt holds yet, are looked up in the manuals by code; their entries "
            "stand behind the excerpts of the turn (docs/deploy.md#codes-read).",
            acts_with=_LIVE_TOOLS, lifecycle="rollout",
            exit_evidence="the failed-job questions asked with it on and off, read blind, and the seconds that it adds",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_LISTING_ROWS", "int", 50, _AGENT, "measured",
            "Rows of one member_list result (newest changed first), dataset_list or uss_list result (by name) a tool-research "
            "planning call sees.",
            minimum=1, maximum=100,
            acts_with=f"{_TOOLS}=member_list/dataset_list/uss_list", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_PLAN_MAX_TOKENS", "int", 8192, _AGENT, "measured",
            "Output tokens of each tool-research planning call.",
            minimum=32, maximum=32768,
            model_field="planning.tool_tokens", acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_PLAN_EFFORT", "enum", "lowest", _AGENT, "measured",
            "Reasoning effort of every tool-research planning call (the first attempt and its length "
            "retry), at which its prompt-fit count and retry cap are taken too: lowest is the lowest "
            "effort LLM_REASONING_EFFORTS lists, as before; another must be listed there, and is refused "
            "with LLM_EFFORT_TRANSPORT=none, which sends no effort. The answer call, research mode's "
            "planning, answer selection and every other auxiliary call keep their efforts. A higher "
            "effort can spend more of each call's TOOL_RESEARCH_PLAN_MAX_TOKENS on reasoning and more of "
            "the turn's TOOL_RESEARCH_STAGE_BUDGET_S, which every planning call of a turn shares: raise "
            "those two if planning is cut short. A changed value needs a new tool-qualification run (ADR-0017 D8). "
            "No existing key does this: LLM_REASONING_EFFORTS also moves the quick answer depth and "
            "every other auxiliary call.",
            choices=("lowest", "low", "medium", "high", "xhigh"),
            model_field="planning.tool_effort", acts_with=_TOOLS, lifecycle="rollout",
            exit_evidence="a paired tool-qualification run (planning at lowest against the set effort, same "
                          "scenarios) and the maintainer's choice of the value that stays; the value then "
                          "becomes fixed or follows another key",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_EARLIER_READS_ENABLED", "bool", False, _AGENT, "measured",
            "Each planning call of a follow-up tool-research turn also lists the reads that earlier "
            "answers of the chat state in their ledgers: names and outcomes only, never read text. "
            "The list authorises no read.",
            acts_with=_TOOLS, lifecycle="rollout",
            exit_evidence="the maintainer's approval of its prompt bytes and a tool-qualification run with it on",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_EARLIER_READS_MAX", "int", 12, _AGENT, "measured",
            "Earlier reads one planning call lists at most, the newest kept.",
            minimum=1, maximum=24,
            acts_with=f"{_TOOLS} TOOL_RESEARCH_EARLIER_READS_ENABLED", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_REPLAN_ENABLED", "bool", False, _AGENT, "measured",
            "A tool-research step that made no call (every read it named refused, or a reply that is "
            "no action) is stated to the next planning call by its fixed reason, and the loop plans "
            "once more instead of ending: once in a row, inside the step, time and reserve bounds "
            "(docs/deploy.md#tool-research-replan).",
            acts_with=f"{_TOOLS} TOOL_RESEARCH_GUIDANCE_ENABLED!true", lifecycle="rollout",
            exit_evidence="a tool-qualification run with it on and the maintainer's acceptance of the ADR-0017 stop-rule amendment text",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_GUIDANCE_ENABLED", "bool", False, _AGENT, "measured",
            "The tool-research planner is shown the names of ZOS_READ_LIBRARY_ALLOWLIST and "
            "ZOS_READ_DATASET_ALLOWLIST that fit the question (users of ZOS_TOOL_GROUPS only), and for a "
            "request that brought nothing what was wrong and the close names. Up to three requests of a "
            "turn that were refused before anything was sent cost no read, and an answer whose z/OS read "
            "failed names what the lists offer. No existing key does this: TOOL_RESEARCH_REPLAN_ENABLED only "
            "plans once more, and has no effect while this is true (docs/deploy.md#tool-research-guidance).",
            acts_with=_TOOLS, lifecycle="rollout",
            exit_evidence="a tool-qualification run with it on and the maintainer's approval of its texts and of "
                          "the ADR-0017 amendment",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_FOLLOW_ENABLED", "bool", False, _AGENT, "measured",
            "One dataset_read of a tool-research question may ask for a member together with the members it "
            "uses: the agent's code follows the names in the text (procedures, INCLUDE and control members, "
            "system parameter members, REXX calls), at most 12 members and 4 levels, one read at a time, "
            "each checked like any other read. It counts as one call under TOOL_RESEARCH_MAX_ZOS_CALLS; with "
            "its members counted, one question never makes more than 20 z/OS reads and 30 live reads in all, and "
            "the call takes fewer members when less is left. It has no effect unless TOOL_RESEARCH_TOOLS lists dataset_read. Set ZOS_FTP_MAX_SESSIONS with it; "
            "where the security product decides what may be read, list member_list too. "
            "No existing key does this: a higher TOOL_RESEARCH_MAX_ZOS_CALLS lets the model make more single "
            "reads, each a planning call (docs/deploy.md#tool-research-follow).",
            acts_with=f"{_TOOLS}=dataset_read", lifecycle="rollout",
            exit_evidence="a tool-qualification run with it on, a measured check at the site, and the maintainer's "
                          "approval of its texts and of the ADR-0017 amendment",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_NOTES_ENABLED", "bool", False, _AGENT, "measured",
            "In tool research the planner sees the lines of a long read that match the question, the "
            "newest excerpts first, and up to six short notes a step on lines it has seen, which the "
            "agent copies; an answer that cannot hold every read whole gives each a fair share. It makes "
            "no further read. No existing key does this: a larger share of a read would still be its "
            "first characters (docs/deploy.md#tool-research-notes).",
            acts_with=_TOOLS, lifecycle="rollout",
            exit_evidence="a tool-qualification run with it on, ten questions whose deciding line stands after "
                          "character 4,000 asked with it off and on, and the maintainer's approval of its texts "
                          "and of the ADR-0017 amendment",
            review_by="2027-02-01"),
    Tunable("INVESTIGATION_READS", "int", 0, _AGENT, "measured",
            "Reads of one round of an investigation: a question at the answer level High that starts with the word "
            "investigate is read about step by step, with the possible causes and every read shown in the "
            "chat, and ends with a report whose lines the agent copied. 0 switches it off. It needs a z/OS, "
            "Splunk or GitLab tool in TOOL_RESEARCH_TOOLS; at most 20 of the reads are z/OS reads, and Splunk, "
            "GitLab and the manuals keep their own limits. A round takes the time up to TOOL_RESEARCH_DEADLINE_S "
            "less the answer reserve, so set that key with it. No existing key does this: the limits of tool "
            "research size every ordinary question (docs/deploy.md#investigation).",
            minimum=0, maximum=30,
            acts_with=_LIVE_TOOLS, lifecycle="rollout",
            exit_evidence="a tool-qualification run with it on, five past problems of the site investigated and "
                          "judged by the people who solved them, and the maintainer's approval of its texts and "
                          "of the ADR-0017 amendment",
            review_by="2027-02-01"),
    Tunable("TOOL_RESEARCH_READS_PER_STEP", "int", 1, _AGENT, "measured",
            "Reads one tool-research planning reply may name. Above 1 the planning prompt offers a "
            "second reply form and the reads of a step run at the same time; 1 is one read per "
            "step, as before (docs/deploy.md#reads-per-step).",
            minimum=1, maximum=8,
            acts_with=_TOOLS, lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_ZOS_IN_FLIGHT", "int", 2, _AGENT, "operational",
            "Further z/OS reads of tool-research steps (those after a step's first read) in "
            "flight at once, for all turns of one agent pod; each is one FTP session of the "
            "bridge's user and keeps its slot until the agent's request to the bridge has ended "
            "(each wait of it at most ZOWE_MCP_TIMEOUT_S, a connection that cannot be made tried "
            "HTTP_CONNECT_RETRIES more times), also when its turn stopped waiting "
            "for it. Used above one read per step.",
            minimum=1, maximum=8,
            acts_with=f"{_ZOS_TOOLS} {_AT_ONCE}", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_SPLUNK_IN_FLIGHT", "int", 1, _AGENT, "operational",
            "Further Splunk searches of tool-research steps (those after a step's first read) in "
            "flight at once, for all turns of one agent pod; at most the gateway's limit for the "
            "agent, where a call over that limit waits for a short time. Used above one read per step.",
            minimum=1, maximum=8,
            acts_with=f"{_TOOLS}=splunk_search {_AT_ONCE}", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_GITLAB_IN_FLIGHT", "int", 1, _AGENT, "operational",
            "Further GitLab reads of tool-research steps (those after a step's first read) in "
            "flight at once, for all turns of one agent pod; at most the gateway's limit for the "
            "agent, where a call over that limit waits for a short time. Used above one read per step.",
            minimum=1, maximum=8,
            acts_with=f"{_GITLAB_TOOLS} {_AT_ONCE}", lifecycle="capacity"),
    Tunable("TOOL_RESEARCH_SEARCHES_IN_FLIGHT", "int", 2, _AGENT, "operational",
            "Further manuals searches of tool-research steps (those after a step's first read) "
            "in flight at once, for all turns of one agent pod. Used above one read per step.",
            minimum=1, maximum=8,
            acts_with=f"{_TOOLS}=manuals_search {_AT_ONCE}", lifecycle="capacity"),
    # The z/OS bridge keeps its own 15 s copy of this timeout and holds its spool stream time below
    # it, so the key may only raise it; the chart renders the key (or 15) into the bridge as its
    # call deadline.
    Tunable("ZOWE_MCP_TIMEOUT_S", "float", 15.0, _AGENT, "operational",
            "Seconds the agent waits for one z/OS read, also each z/OS bridge call's total deadline; "
            "the key can only raise the default.",
            minimum=15, maximum=120,
            acts_with="ZOS_READ_ENABLED", lifecycle="capacity"),
    Tunable("HTTP_CONNECT_RETRIES", "int", 2, ("agent", "ingest"), "operational",
            "Connect-only retries of an outbound model call (the request was never sent).",
            minimum=0, maximum=5,
            lifecycle="capacity"),
    # The dense embed requests of one ingest worker (docs/ingest.md "Request bound").
    Tunable("EMBED_REQUEST_STREAMS", "int", 1, _INGEST, "operational",
            "Dense embed requests one ingest worker keeps in flight; the endpoint sees up to "
            "INGEST_WORKERS times this many. Vectors, their order and the stored points are unchanged.",
            minimum=1, maximum=16,
            lifecycle="capacity"),
    # Text documents beside PDFs (docs/ingest.md section 1).
    Tunable("INGEST_TEXT_MD_ENABLED", "bool", True, _INGEST, "measured",
            "Ingest takes Markdown (.md) files beside PDFs. A file the walk stops taking is not "
            "retired by that.",
            lifecycle="switch"),
    Tunable("INGEST_TEXT_TXT_ENABLED", "bool", False, _INGEST, "measured",
            "Ingest takes plain-text (.txt) files beside PDFs. A file the walk stops taking is not "
            "retired by that.",
            lifecycle="switch"),
    Tunable("INGEST_MAX_TEXT_BYTES", "int", 8388608, _INGEST, "operational",
            "Bytes of one text document; a larger one is refused, never cut.",
            minimum=1024, maximum=67108864,
            acts_with=_TEXT_FILES, lifecycle="interlock"),
    # The two-step re-embed (docs/install_and_ops.md#upgrade-across-a-rules-change).
    Tunable("INGEST_HOLD_BEFORE_SWITCH", "bool", False, _INGEST, "operational",
            "Ingest builds, seals and verifies the new generation, then stops before the alias "
            "switch; the same run without the key switches.",
            lifecycle="interlock"),
    Tunable("INGEST_MAX_TEXT_LINE_CHARS", "int", 16384, _INGEST, "operational",
            "Characters of one line of a text document; a document with a longer line is refused, never cut.",
            minimum=256, maximum=1000000,
            acts_with=_TEXT_FILES, lifecycle="interlock"),
    # Read when a data generation is created; the live one is never re-quantized in place.
    Tunable("DENSE_QUANTIZATION", "enum", "scalar_int8", ("ingest",), "measured",
            "Dense quantization of the next data generation an ingest run builds; a run whose "
            "live generation has the other form builds one by clone and carry: no model calls "
            "when carry applies, every document re-embedded when it does not. turboquant_bits4 halves the quantized copy (962 to 483 MB at 234,723 x 4096) "
            "with blend recall@8 0.9925 to 0.9930 at the serving search parameters: a local "
            "measurement on synthetic queries made from corpus vectors, not real questions. "
            "Compare it with scalar_int8 on real questions in a test namespace before a serving "
            "namespace sets it (docs/deploy.md#dense-quantization). An 8-bit TurboQuant value "
            "arrives with a later Qdrant pin.",
            choices=("scalar_int8", "turboquant_bits4"),
            lifecycle="switch"),
    # Read at the start of a --reingest build attempt; never part of the manifest, the rules
    # version or the generation's name.
    Tunable("INGEST_DENSE_REUSE", "enum", "fresh", ("ingest",), "operational",
            "What a --reingest build across an extraction-rules change does with the live "
            "generation's stored dense vectors: fresh embeds every chunk; report embeds every "
            "chunk too, and also looks each chunk's stored vector up by point id and input digest, "
            "checks that the embedding endpoint reproduces a sample of them and logs what reuse "
            "would take; reuse takes the stored vector of each chunk whose point id and input "
            "digest match, when the declared embedder equals live's and the endpoint reproduces "
            "the sample, and embeds the rest. Sparse vectors are always recomputed "
            "(docs/ingest.md#dense-reuse).",
            choices=("fresh", "report", "reuse"),
            lifecycle="switch"),
    # Worker processes of the full passes of publication (docs/ingest.md#page-workers).
    Tunable("INGEST_SEAL_READERS", "int", 1, ("ingest",), "operational",
            "Processes that read the pages of each content seal pass of a publish run (the "
            "publication seal and its checks); 1 reads them in the ingest process. "
            "The seal, its checks and every receipt are unchanged; the Qdrant server sees up to "
            "this many reads at once (docs/ingest.md#page-workers).",
            minimum=1, maximum=16,
            lifecycle="capacity"),
    # The schema of a new content seal (docs/ingest.md#seal-schema).
    Tunable("INGEST_SEAL_SCHEMA", "int", 1, ("ingest",), "operational",
            "The schema a publish run writes a NEW content seal in: 1 hashes each stored vector "
            "as JSON text, as before; 2 hashes the same content with each vector as its 32-bit "
            "values, which costs the ingest process less. Every check of a stored seal (the "
            "proof of what was carried, a rerun, disposal) computes in that seal's own schema, so generations "
            "sealed under either value keep working at either value, and the first publish "
            "after a change still reads the serving generation in its own schema. A release "
            "from before this key refuses a generation sealed with 2: publish once with 1 "
            "before going back to one (docs/ingest.md#seal-schema).",
            minimum=1, maximum=2,
            lifecycle="compat",
            exit_evidence="the oldest release a site may roll back to reads seal schema 2",
            review_by="2027-02-01"),
    Tunable("INGEST_COPY_STREAMS", "int", 1, ("ingest",), "operational",
            "Processes that copy the pages of the staging data copy at the start of a publish run "
            "against a live generation; 1 copies them in the ingest process. The copy is still "
            "verified by its exact point id set; the Qdrant server sees up to this many writes at "
            "once (docs/ingest.md#page-workers).",
            minimum=1, maximum=16,
            lifecycle="capacity"),
    # A rerun after an interrupted staging copy (docs/ingest.md#interrupted-copy).
    Tunable("INGEST_FINISH_INTERRUPTED_COPY", "bool", True, ("ingest",), "operational",
            "A publish run that resumes its own recorded build and finds the staging data copy an "
            "interrupted attempt left part way finishes that copy from the live generation, so "
            "the build still carries every unchanged document; an error while it finishes stops "
            "the run, deleting nothing, and running the ingest again finishes it; false leaves "
            "the copy as found and the run re-embeds every document, as before "
            "(docs/ingest.md#interrupted-copy).",
            lifecycle="compat",
            exit_evidence="one site release running it at the default",
            review_by="2027-02-01"),
    # The staging copy without decoding its points (docs/ingest.md#copy-passthrough).
    Tunable("INGEST_COPY_PASSTHROUGH", "bool", False, ("ingest",), "operational",
            "The staging data copy of a publish run (and its control copy) moves each page of "
            "points as the bytes the Qdrant server sent, through the same client, without "
            "building a client object per point; a page or response it was not proven on is "
            "copied the decoded way, with one log line naming the reason. The copy, its id-set "
            "check and the publication seal are unchanged; false copies through the client's point "
            "objects, as before (docs/ingest.md#copy-passthrough).",
            lifecycle="rollout",
            exit_evidence="one site publish with it on and the maintainer's default approval",
            review_by="2027-02-01"),
    # Point writes without the client's local-inference walk (docs/ingest.md#direct-writes).
    Tunable("INGEST_DIRECT_WRITES", "bool", False, ("ingest",), "operational",
            "Every point write of an ingest run (new documents, the decoded staging copy and its "
            "finishing step, completion markers, the receipt, the manifest and the catalog) sends "
            "the request the Qdrant client's upsert sends, through the same client, without the "
            "client's search of every vector value for documents to embed locally, which ingest "
            "never writes; a client it cannot do this through writes as before, with one log line. "
            "Stored points are the same; false writes through the client's upsert, as before "
            "(docs/ingest.md#direct-writes).",
            lifecycle="rollout",
            exit_evidence="one site ingest run with it on, timed against the default",
            review_by="2027-02-01"),
    # Uncompressed Qdrant answers for the ingest process (docs/ingest.md#uncompressed-reads).
    Tunable("INGEST_UNCOMPRESSED_READS", "bool", False, ("ingest",), "operational",
            "The ingest process's Qdrant clients (its own and its copy and seal workers') ask "
            "the server for uncompressed answers, as the agent's client does, so neither side "
            "compresses them (intended: less CPU, not yet measured on a run); the vector reads of "
            "the copy and the seal passes then move about 2.3 times the bytes over the network, "
            "which on a slow or metered path can make a publish slower; time a publish with it off "
            "and on before keeping it on. Content read is the same; false "
            "keeps the client's default compressed answers (docs/ingest.md#uncompressed-reads).",
            lifecycle="rollout",
            exit_evidence="one site ingest run with it on, timed against the default",
            review_by="2027-02-01"),
    # The staging data copy made by the Qdrant peers themselves (docs/ingest.md#server-side-copy).
    Tunable("INGEST_COPY_SERVER_SIDE", "bool", False, ("ingest",), "operational",
            "The staging data copy of a publish run against a live generation is made by the Qdrant "
            "peers: each peer recovers each staging shard from one peer's stream of the live shard "
            "(the ingest writer key travels in the body of each recover request), and the copy is "
            "proven on every peer before staging is used. Only with two or more peers in "
            "QDRANT_PEER_URLS over plain HTTP that each hold every shard and show beforehand, in a "
            "request that changes nothing, that they can fetch a shard from each other, and a "
            "staging configured as the live generation; anything else, and a run that retires "
            "documents, is copied through the points API, as before, with one log line naming the "
            "reason. A run stopped during the copy leaves a mark in "
            "the publish state file: the next run, whatever this key says then, repeats the copy "
            "and proves it before it goes on, and after three failed attempts stops, deleting "
            "nothing; false copies through the points API, as before "
            "(docs/ingest.md#server-side-copy).",
            acts_with="QDRANT_PEER_URLS", lifecycle="rollout",
            exit_evidence="One site update publication with the key on whose copy stage line shows "
                          "server_copy_fallbacks 0 and server_copy_calls equal to peers times shards, "
                          "with the publication seal and its proof of what was carried passing.",
            review_by="2027-02-01"),
    # Carried documents' markers per request (docs/ingest.md#carry-batch).
    Tunable("INGEST_CARRY_BATCH", "int", 1, ("ingest",), "operational",
            "Carried documents whose completion markers an incremental publish writes in one "
            "request, then reads and sweeps in one read and one delete; 1 writes and sweeps them "
            "one document at a time, as before. Fewer go in one request when its estimated size "
            "reaches the copy request budget. The markers, the published generation and its seal "
            "are the same at every value (docs/ingest.md#carry-batch).",
            minimum=1, maximum=256,
            lifecycle="capacity"),
    # A bounded wait for index building before the alias switch (docs/ingest.md#swap-index-wait).
    Tunable("INGEST_SWAP_INDEX_WAIT_S", "int", 0, ("ingest",), "operational",
            "Seconds a publish run may wait, just before the alias switch, for the new data "
            "collection to report green (index building done) on every Qdrant peer it reads; "
            "then it switches whether or not it is green, and logs which. 0 switches without "
            "waiting, as before (docs/ingest.md#swap-index-wait).",
            minimum=0, maximum=172800,
            lifecycle="capacity"),
    # The snapshots of older published indexes, gone with the ingest (docs/ingest.md#drop-old-snapshots).
    Tunable("INGEST_DROP_OLD_SNAPSHOTS", "bool", False, ("ingest",), "operational",
            "The alias switch takes no safety snapshot, and the ingest ends by deleting the data "
            "snapshots of every other published index, those made by hand too, once every Qdrant "
            "pod names the new index. The indexes stay: they are the way back, a snapshot is "
            "not. What cannot be deleted costs a log line, never the run, and the next ingest tries "
            "again; false takes a snapshot at each switch and deletes none, as before "
            "(docs/ingest.md#drop-old-snapshots).",
            lifecycle="rollout",
            exit_evidence="one site ingest with it on whose old_snapshots line says done, and the "
                          "maintainer's default approval",
            review_by="2027-02-01"),
    # A staging's optimizers off while a run writes into it (docs/ingest.md#deferred-optimizers).
    Tunable("INGEST_DEFER_OPTIMIZERS", "bool", True, ("ingest",), "operational",
            "While a publish run writes points into the new generation it builds (the staging "
            "data copy, a full build, new documents), that collection's Qdrant optimizers are "
            "off; when the writes are over the run sets them back to what the collection was "
            "created with and waits, before it certifies or seals anything, until every Qdrant "
            "peer it reads reports the collection green. A run that does not see green within "
            "two hours stops with the alias unmoved, and running the ingest again waits again. "
            "The serving generation and the control collections are never changed. Leaving the "
            "line out means true; to take it back set INGEST_DEFER_OPTIMIZERS=false, and a run "
            "then writes with the optimizers running, as before "
            "(docs/ingest.md#deferred-optimizers).",
            lifecycle="rollout",
            exit_evidence="one site publish and one site full build with it on, with the Qdrant "
                          "peers' memory read during both",
            review_by="2027-02-01"),
    # Query-side search fixes for Hebrew questions and named data sets (docs/retrieval.md
    # sections 7b and 7c): deterministic, model-free, each off by default.
    Tunable("QUERY_HEBREW_PREFIX_VARIANTS_ENABLED", "bool", False, _AGENT, "measured",
            "The sparse query gains, for each Hebrew word of a question, the forms QUERY_HEBREW_PREFIXES "
            "produces (prefix removed, prefixes attached); the dense leg and filters are unchanged.",
            lifecycle="rollout",
            exit_evidence="a Hebrew false-positive evaluation on site documents and the maintainer's approval",
            review_by="2027-02-01"),
    Tunable("QUERY_HEBREW_PREFIXES", "str", "ה,ב,ל,מ,ש,ו,כ,וה,שה,מה,וב,ול,ומ,וש,וכ,שב,של,שמ,כש,מש",
            _AGENT, "measured",
            "Attached Hebrew prefixes the variants strip and attach, comma-separated; read only while "
            "QUERY_HEBREW_PREFIX_VARIANTS_ENABLED or QUERY_HEBREW_MARKERS_ENABLED is true.",
            pattern="[\u05d0-\u05ea]{1,2}", most=40,
            shape="one to 40 prefixes of one or two Hebrew letters, separated by commas",
            example="\u05d4",
            acts_with="QUERY_HEBREW_PREFIX_VARIANTS_ENABLED|QUERY_HEBREW_MARKERS_ENABLED|RETRIEVE_NAME_PHRASE_ENABLED|"
                      "NAME_SWEEP_ENABLED",
            lifecycle="rollout",
            exit_evidence="the Hebrew switches graduate and no site has changed the measured list (the name phrase and the sweep read it too)",
            review_by="2027-02-01"),
    Tunable("QUERY_HEBREW_MARKERS_ENABLED", "bool", False, _AGENT, "measured",
            "Hebrew comparison words split a question into two retrievals as the English ones do "
            "(לעומת, הבדל בין, השוואה with a paired ו/ל), and Hebrew diagnostic, comparison, tuning "
            "and procedure words give a question the complex class (effort, output and excerpt "
            "ceilings, the complex prompt addition), and a Hebrew request to write, fix or explain "
            "JCL, REXX, HLASM or C takes coding mode as the English one does; words are read with "
            "QUERY_HEBREW_PREFIXES attached (docs/retrieval.md section 3b, "
            "docs/agent.md#query-complexity and #4-prompt-assembly-and-budgets). A question "
            "holding a Hebrew letter is also told to write the decline line in English.",
            lifecycle="rollout",
            exit_evidence="a Hebrew false-positive evaluation on site documents and the maintainer's approval",
            review_by="2027-02-01"),
    Tunable("QUERY_HEBREW_TRAP_SCREEN_ENABLED", "bool", False, _AGENT, "measured",
            "The injection screen also reads Hebrew wordings of its trap shapes (ignore the "
            "excerpts or the previous instructions, reveal the prompt, give or encode a password or "
            "private key, bypass the filter); a trap question skips rerank, splitting, rewriting, "
            "research, selection, live z/OS reads and tool research (docs/retrieval.md section 5).",
            lifecycle="rollout",
            exit_evidence="a Hebrew false-positive evaluation on site documents and the maintainer's approval",
            review_by="2027-02-01"),
    Tunable("RETRIEVE_NAME_PHRASE_ENABLED", "bool", False, _AGENT, "measured",
            "A question naming a data set (three or more qualifiers, no member) gets the chunks that hold "
            "the name as a phrase first, at most half of the result, and the ordinary search fills the "
            "rest. Set it after an ingest run with INGEST_TEXT_PHRASE_INDEX_ENABLED logged the index as "
            "present (docs/retrieval.md section 7c).",
            lifecycle="rollout",
            exit_evidence="the phrase index present at the site and a retrieval evaluation with it on",
            review_by="2027-02-01"),
    Tunable("RETRIEVE_NAME_PHRASE_TIMEOUT_MS", "int", 2000, _AGENT, "measured",
            "Milliseconds the dotted-name phrase request may take before the search falls back to the "
            "ordinary one (one attempt). 2000 is expected to be well above an indexed filtered batch "
            "(not measured on a server) and keeps a server that scans instead to a small delay per "
            "named question; at most 10000, half the tool-research stage budget. Measured: it can "
            "change what is retrieved.",
            minimum=100, maximum=10000,
            acts_with="RETRIEVE_NAME_PHRASE_ENABLED", lifecycle="capacity"),
    # Retrieval and rerank tuning (docs/retrieval.md#tuning-keys): each default is the value the
    # release was evaluated with; a paired measurement at a deployment graduates or retires the key.
    Tunable("RETRIEVE_PREFETCH_LIMIT", "int", 40, _AGENT, "measured",
            "Points the dense and the BM25 request each read per retrieval path while the reranker does not "
            "run (off, or bypassed for a trap or identifier question); with it the depth is RERANK_CANDIDATES. "
            "The fuse then keeps max(3 x hits, 24) of the pool, so at least 24 (docs/retrieval.md section 4).",
            minimum=24, maximum=100,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("DENSE_QUERY_INSTRUCTION", "str", "", _AGENT, "measured",
            "The one-sentence task description an instruction-aware embedding model reads before every "
            "dense query (Instruct: this, then Query: the question). Query side only: stored vectors do "
            "not hold it, so a change needs no ingest (docs/retrieval.md#tuning-keys).",
            unset_means="keeps the release's sentence",
            pattern=r"[A-Za-z0-9](?:[A-Za-z0-9 ,.-]{0,398}[A-Za-z0-9.])?",
            shape="one sentence of 1 to 400 letters, digits, blanks, commas, full stops and hyphens, in quotes in "
                  "the operator file, starting with a letter or digit and ending with one or a full stop",
            example="Given a web search query, retrieve relevant passages that answer the query",
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_K", "int", 60, _AGENT, "measured",
            "Rank constant k of the fusion: each leg adds weight / (k + rank + 1); a small k lets one leg's "
            "top hit decide. The split-path merges use the same k (docs/retrieval.md section 4).",
            minimum=1, maximum=100,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    # One fused list's order follows the ratio of its two weights, so 1 to 10 reaches every ratio
    # from 1:10 to 10:1; a boost of 1 is none.
    Tunable("RRF_WEIGHT_DENSE_NL", "float", 1.0, _AGENT, "measured",
            "Weight of the dense leg in the fusion of a question that names no identifier.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_WEIGHT_SPARSE_NL", "float", 1.0, _AGENT, "measured",
            "Weight of the BM25 leg in the fusion of a question that names no identifier.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_WEIGHT_DENSE_IDENTIFIER", "float", 1.0, _AGENT, "measured",
            "Weight of the dense leg in the fusion of a question that names an identifier.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_WEIGHT_SPARSE_IDENTIFIER", "float", 3.0, _AGENT, "measured",
            "Weight of the BM25 leg in the fusion of a question that names an identifier.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_SPARSE_BOOST_SYNTAX", "float", 1.0, _AGENT, "measured",
            "Factor on the BM25 leg's fusion contribution of a syntax chunk; 1 is none, the dense leg is "
            "never boosted.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RRF_SPARSE_BOOST_TABLE", "float", 1.0, _AGENT, "measured",
            "Factor on the BM25 leg's fusion contribution of a table chunk; 1 is none, the dense leg is "
            "never boosted.",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("DENSE_HNSW_EF", "int", 128, _AGENT, "measured",
            "HNSW ef of every dense request; 128 equals the collection's ef_construct. 64 to 512 is the range "
            "the search-parameter record measured (docs/records/2026-10-22-search-params.md).",
            minimum=64, maximum=512,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("DENSE_QUANT_RESCORE", "bool", True, _AGENT, "measured",
            "Every dense request rescores the quantized candidates against the stored full-precision "
            "vectors; false orders the dense leg by the quantized scores (the server's own default).",
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("DENSE_QUANT_OVERSAMPLING", "float", 2.0, _AGENT, "measured",
            "Quantized candidates a rescoring dense request reads per point it returns; 1 to 4 is the range "
            "the search-parameter record measured.",
            minimum=1, maximum=4,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RETRIEVE_MAX_CHUNKS_PER_PAGE", "int", 1, _AGENT, "measured",
            "Chunks kept per physical page in every retrieval (/v1/search included) before the backfill "
            "that fills a short pool (docs/retrieval.md section 8).",
            minimum=1, maximum=10,
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RETRIEVE_SPLIT_MERGE", "enum", "by_document", _AGENT, "measured",
            "How a comparative question's two sides become one list. by_document: they take turns, a new "
            "document each, until neither has one. by_evidence: they take turns for two documents each, then "
            "every chunk ranks by its best place on either side (docs/retrieval.md section 3b). No existing key "
            "does this: the per-document cap only trims the merged list.",
            choices=("by_document", "by_evidence"),
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RETRIEVE_IDENTIFIER_FILL_ENABLED", "bool", False, _AGENT, "measured",
            "A question that names an identifier first keeps today's hits that carry at least one exactly as named. "
            "The places they leave free go to a numbered member's documented form (IEASYSxx for IEASYS00), then to a "
            "search that asks for a compatible message id or completion code only. When those first hits fill every "
            "place, the result is today's. A list with free places filled goes through candidate selection. "
            "False: today's hits only. A trap question is never filled (docs/retrieval.md section 7e).",
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RETRIEVE_HEADING_ENTRIES_ENABLED", "bool", False, _AGENT, "measured",
            "Every search also finds a heading that holds no text of its own (a chapter title with only topics "
            "below it): a match on its words lifts the first passage below it. No extra request, no model call; the "
            "heading itself is never a hit. No existing key does this: the weights and boosts treat all words of a "
            "passage alike. False: the word search of before (docs/retrieval.md section 7f).",
            lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("WORD_SEARCH_FALLBACK_ENABLED", "bool", False, _AGENT, "measured",
            "When the embedding endpoint is unavailable (no connection, a timeout, HTTP 429, 502, 503 or 504), "
            "search with the word search alone and say so in the answer. The pod then stays ready while the "
            "endpoint is away. A question waits about 10 s for it, at worst about 31 s (38 s with "
            "HTTP_CONNECT_RETRIES=5). No existing key does this. False: "
            "such a question fails with an error, as before (docs/retrieval.md section 7g).",
            lifecycle="rollout",
            exit_evidence="an outage of the embedding endpoint at a deployment shows whether the limited answers "
                          "help: graduate to the default or retire the key",
            review_by=_PAIRED_REVIEW_BY),
    Tunable("RERANK_CANDIDATES", "int", 50, _AGENT, "measured",
            "Fused candidates the cross-encoder scores when it runs, and the depth each leg then reads; one "
            "search sends ceil(this / RERANK_BATCH_SIZE) requests. Below the hits asked for, "
            "the unscored rest follows in fused order. At most 300, the deepest pool capture and replay can "
            "rerank (docs/eval.md).",
            minimum=10, maximum=300,
            acts_with="RERANK_ENABLED", lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RERANK_IDENTIFIERS_ENABLED", "bool", False, _AGENT, "measured",
            "With RERANK_ENABLED=true, a question that names an identifier (a message id, a member, a "
            "document number) is reranked too, at the same requests per search as any other; false keeps its fused "
            "order. A trap question is never reranked, and the identifier filter is the same either way.",
            acts_with="RERANK_ENABLED", lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RERANK_FUSION_ALPHA", "float", 1.0, _AGENT, "measured",
            "Weight of the cross-encoder in its blend with the fused order: 1 is the cross-encoder's order, "
            "0 keeps the fused order while the cross-encoder still scores.",
            minimum=0, maximum=1,
            acts_with="RERANK_ENABLED", lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    Tunable("RERANK_TIMEOUT_S", "float", 5.0, _AGENT, "operational",
            "Seconds each rerank HTTP request may take; one search sends one request per batch. When one fails, "
            "or the scoring of one search takes a quarter of REQUEST_DEADLINE_S, the search is answered in its "
            "fused order and marked rerank_failed. Research mode's start-up rule counts this time for every "
            "request of one search but one, at least one.",
            minimum=1, maximum=30,
            acts_with="RERANK_ENABLED", lifecycle="capacity"),
    Tunable("RERANK_BATCH_SIZE", "int", 32, _AGENT, "operational",
            "Passages per rerank HTTP request: one search sends ceil(RERANK_CANDIDATES / this) requests; at "
            "least 8, so a search sends at most 38.",
            minimum=8, maximum=128,
            acts_with="RERANK_ENABLED", lifecycle="capacity"),
    Tunable("RERANK_CONCURRENCY", "int", 1, _AGENT, "operational",
            "Rerank requests of one search in flight at once; 1 sends them one after another. Each agent pod "
            "sends at most this many times the searches it is scoring; one that failed or was cancelled counts until "
            "its last request has ended, and after a failure no new search is scored before that. The order does not "
            "depend on it.",
            minimum=1, maximum=8,
            acts_with="RERANK_ENABLED", lifecycle="capacity"),
    Tunable("RERANK_PROMPT", "enum", "none", _AGENT, "measured",
            "The words the reranker model expects around question and passage, from its public model card: "
            "qwen3_reranker (Qwen3-Reranker) or zerank2 (zerank-2). none sends the bare texts: for a model "
            "without a prompt, or a model server that adds it (vLLM with --chat-template). Both at once spoil "
            "the scores; probe_gateway.py --probe-rerank says which value fits.",
            choices=("none", "qwen3_reranker", "zerank2"),
            acts_with="RERANK_ENABLED", lifecycle="rollout", exit_evidence=_PAIRED_MEASUREMENT, review_by=_PAIRED_REVIEW_BY),
    # Where-used by exact name (docs/retrieval.md section 7d): a read-only agent route, no model.
    Tunable("NAME_SWEEP_ENABLED", "bool", False, _AGENT, "operational",
            "The agent serves POST /v1/where-used: every stored chunk whose text holds one exact name, "
            "grouped by document and member, with a coverage line; no model call. It refuses until an "
            "ingest run with INGEST_TEXT_PHRASE_INDEX_ENABLED has published.",
            lifecycle="switch"),
    Tunable("NAME_SWEEP_MAX_CHUNKS", "int", 2000, _AGENT, "operational",
            "Candidate chunks one name sweep reads; past it the sweep stops and its coverage line says "
            "not all searched.",
            minimum=1, maximum=5000,
            acts_with="NAME_SWEEP_ENABLED", lifecycle="capacity"),
    Tunable("NAME_SWEEP_TIMEOUT_S", "float", 10.0, _AGENT, "operational",
            "Seconds one name sweep may take, the scroll in flight included; past it the sweep stops "
            "and says not all searched.",
            minimum=1, maximum=120,
            acts_with="NAME_SWEEP_ENABLED", lifecycle="capacity"),
    Tunable("INGEST_TEXT_PHRASE_INDEX_ENABLED", "bool", False, _INGEST, "operational",
            "Ingest builds a full-text phrase index on the stored text of each data generation it creates; "
            "a live generation without one gets a carried generation, with no model calls when carry applies.",
            lifecycle="rollout",
            exit_evidence="the index cost measured at production size (docs/deploy.md)",
            review_by="2027-02-01"),
)
BY_NAME: dict[str, Tunable] = {entry.name: entry for entry in TUNABLES}


def _set(values: Mapping[str, str]) -> dict[str, Value]:
    """The tunables the operator set, by key, as accepted values (empty is unset). Raises
    Refusals with the fixed message of every refused key."""
    chosen: dict[str, Value] = {}
    said = {}
    for entry in TUNABLES:
        if values.get(entry.name, "") == "":
            continue
        try:
            chosen[entry.name] = entry.parse(values[entry.name], values)
        except ValueError as exc:
            said[entry.name] = str(exc)
            continue
        if entry.models_only and not values.get(MODELS_ENV):
            said[entry.name] = (f"{entry.name} is set in the models file only, as {entry.model_field} of a model "
                                "(LLM_MODELS_FILE, docs/deploy.md#models-file)")
    for entry in TUNABLES:
        if entry.needs and chosen.get(entry.name) is True and entry.needs not in said and (
                chosen.get(entry.needs, BY_NAME[entry.needs].default) is not True):
            said[entry.name] = entry.needs_message()
    if said:
        raise Refusals(said.values())
    return chosen


def overrides(values: Mapping[str, str]) -> dict[str, dict[str, Value]]:
    """The chart's `tunables` values: per pod, the keys the operator set, in name order.
    Empty when none is set, so the caller writes nothing."""
    chosen = _set(values)
    result = {pod: {name: chosen[name] for name in sorted(chosen) if pod in BY_NAME[name].pods} for pod in PODS}
    return {pod: keys for pod, keys in result.items() if keys}


def effective(values: Mapping[str, str]) -> dict[str, Value]:
    """Every tunable Setting as the pods will hold it, by Setting name: the operator's
    accepted value, else the Setting's default. Cross-setting rules read this, never a
    pinned copy of a default."""
    chosen = _set(values)
    held = {entry.name: chosen.get(entry.name, entry.default) for entry in TUNABLES}
    for entry in TUNABLES:
        if entry.needs and entry.name not in chosen and held[entry.needs] is False:
            held[entry.name] = False
    return {entry.setting: held[entry.name] for entry in TUNABLES}


def off_baseline(values: Mapping[str, str]) -> list[str]:
    """Measured keys set away from their default, in name order: the deployment no longer
    runs the configuration the release was evaluated with."""
    chosen = _set(values)
    return sorted(name for name, value in chosen.items()
                  if BY_NAME[name].klass == "measured" and value != BY_NAME[name].default)


def describe(values: Mapping[str, str]) -> list[str]:
    """What validate and deploy print: the set keys as KEY=value, then the measured keys
    away from their default. No line while no tunable is set."""
    chosen = _set(values)
    if not chosen:
        return []
    lines = ["Site tunables set: " + ", ".join(f"{name}={shown(chosen[name])}" for name in sorted(chosen))]
    measured = off_baseline(values)
    if measured:
        lines.append("Measured site tunables away from their default: " + ", ".join(measured)
                     + " (not the configuration the release was evaluated with)")
    return lines


# What common.sh exports of the models file, for the stages of one run.
MODELS_ENV = "AIRGAP_MODELS"

# Operator keys other than tunables that the Task bridge does not carry.
FILE_ONLY_KEYS: tuple[str, ...] = (
    "LLM_MODELS_FILE", "OPENOBSERVE_RETENTION_DAYS", "QDRANT_OPERATOR_SECRET_ENABLED",
    "OPENWEBUI_REFERENCES_ENABLED", "SITE_MAP_FILE", "MANUAL_ACCESS_FILE", "LIMITS_FILE", "ZOS_SYSTEMS_FILE", "ZOS_READ_SPOOL_DDS", "ZOS_READ_PROGRAM_READER", "ZOS_READ_JAVA_READER",
    "ZOS_READ_PROGRAM_MAP", "DECOMPILER_ENABLED", "DECOMPILER_SECRET", "DECOMPILER_PROFILE",
    "DECOMPILER_CPU_REQUEST", "DECOMPILER_MEMORY_REQUEST", "DECOMPILER_CPU_LIMIT", "DECOMPILER_MEMORY_LIMIT",
    "SITE_TOOLS_ENABLED", "SITE_TOOLS_CPU_REQUEST", "SITE_TOOLS_CPU_LIMIT", "SITE_TOOLS_MEMORY_REQUEST",
    "SETTINGS_PRESET", LONG_ANSWER_KEY)


def refuse_task_variables(names: str) -> None:
    """Refuse a tunable or a file-only key given as KEY=value on the task command line: the Task bridge does
    not carry it, so it would be dropped without a word. `names` is the wrapper's
    blank-separated list; the message names a registry key, never caller text."""
    given = set(names.split())
    for entry in TUNABLES:
        if entry.name in given:
            raise ValueError(f"{entry.name} is a site tunable, which the task command line does not carry: "
                             "set it in the operator file (airgap.env) or the environment")
    for name in FILE_ONLY_KEYS:
        if name in given:
            raise ValueError(f"{name} is not carried by the task command line: "
                             "set it in the operator file (airgap.env) or the environment")


def schema() -> dict[str, object]:
    """The chart schema subtree for `tunables`: closed per pod, so an unknown key and a
    key under a pod that does not read it are refused at render."""
    return {"type": "object", "additionalProperties": False, "properties": {
        pod: {"type": "object", "additionalProperties": False, "properties": {
            entry.name: entry.schema() for entry in sorted(TUNABLES, key=lambda item: item.name)
            if pod in entry.pods}}
        for pod in PODS}}


def schema_lines() -> str:
    """The subtree as values.schema.json carries it: one key a line, so that git merges two branches that each add one."""
    text = json.dumps({"tunables": schema()}, separators=(", ", ": "))[1:-1]
    return "    " + re.sub(r' ?("[A-Z][A-Z0-9_]*": )', r"\n      \1", text) + ","


def example_block() -> str:
    """The generated airgap.env.example block: a comment and a commented line per key."""
    lines = [EXAMPLE_BEGIN, f"# --- {SECTION} ---",
             "# Set a key in this file or the environment; the task command line does not carry them.",
             "# Measured: a value away from the default leaves the configuration the release was",
             "# evaluated with, and validate and deploy name the key. docs/deploy.md#site-tunables"]
    for entry in sorted(TUNABLES, key=lambda item: item.name):
        if entry.models_only:
            continue
        measured = " Measured." if entry.klass == "measured" else ""
        lines.append(f"# {entry.description} Pods: {', '.join(entry.pods)}.{measured}")
        lifted = (f"; {shown(entry.minimum)} to {shown(entry.lifted_maximum)} with {entry.lifted_by}=true"  # type: ignore[arg-type]
                  if entry.lifted_by else "")
        if entry.unset_means:
            lines.append(f"# {entry.name}=    # {entry.shown_range()}{lifted}; unset {entry.unset_means}")
        else:
            lines.append(f"# {entry.name}={shown(entry.default)}    # {entry.shown_range()}")
    lines.append(EXAMPLE_END)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if len(args) == 2 and args[0] == "--describe":
            for line in describe(os.environ):
                print(args[1] + line)
        else:
            print("usage: tunables.py --describe PREFIX", file=sys.stderr)
            return 2
    except ValueError as exc:
        print_refusals(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
