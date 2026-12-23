# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a coding answer says of the form of its scripts (ANSWER_SCRIPT_CHECK_ENABLED;
docs/agent.md#script-check).

Every text but the findings' own stands here; the rules are script_check's. The section says what was
checked, never that a script is right: nothing here compiles, runs, sends or changes one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from rosetta.agent.answer import split_fences
from rosetta.agent.script_check import LANGUAGE_OF_TAG, Check, check_script

SECTION: Final = "**Form check of the scripts**"
SECTION_END: Final = (
    "This check reads the form of a script only. Nothing was compiled, run, tested or changed, so review "
    "every script before you use it."
)
NOTHING_FOUND: Final = "Nothing was found."
# What a later prompt holds in the section's place: the findings alone, with who wrote them.
HISTORY_NOTE: Final = "(A program checked the form of the scripts above and added this note; it is no part of the answer. {})"

_SHOWN_FINDINGS: Final = 10  # per script


@dataclass(frozen=True)
class ScriptFindings:
    """The check of one answer's scripts."""

    section: str  # the end of the answer: what was checked, what was not and why, and the findings
    facts: dict[str, int]  # counts for the answer's log line, never a name or text
    scripts: list[tuple[str, str]]  # every script of the answer as (tag, code), its lines as counted

    def with_scripts(self, answer: str) -> str:
        """An answer that ends with the section, for a client that gets the scripts in the text: each
        in a block of its own before the section, so that its numbers name what is shown."""
        fences = [f"```{tag}\n{code}\n```" for tag, code in self.scripts]
        body = answer.removesuffix(self.section).rstrip("\n")
        return "\n\n".join([*([body] if body else []), *fences, self.section])


def _section(checks: list[tuple[int, Check]]) -> str:
    parts = [SECTION, "\n".join(_summary(number, check) for number, check in checks)]
    for number, check in checks:
        if check.findings:
            lines = [f"- Line {finding.line}: {finding.text}" for finding in check.findings[:_SHOWN_FINDINGS]]
            if (more := len(check.findings) - _SHOWN_FINDINGS) > 0:
                lines.append(f"- {more} more.")
            parts.append("\n".join([f"Found in script {number}:", *lines]))
    if len(parts) == 2:
        parts.append(NOTHING_FOUND)
    return "\n\n".join([*parts, SECTION_END])


def _summary(number: int, check: Check) -> str:
    applied, left_out = check.applied(), check.skipped
    text = f"- Script {number} ({check.language}): "
    text += f"checked for {', '.join(applied)}." if applied else "not checked."
    for reason in dict.fromkeys(left_out.values()):
        rules = ", ".join(rule for rule, why in left_out.items() if why == reason)
        text += f" Not checked for {rules}: {reason}."
    return text


def check_answer(content: str) -> ScriptFindings | None:
    """The check of every JCL, REXX, HLASM and C block of an answer, counted in their order; None
    when none was checked."""
    # An empty block is counted, because the reader sees it.
    scripts = split_fences(content)[1]
    codes = [(tag, code) for tag, code in scripts if tag in LANGUAGE_OF_TAG]
    checks = [(number, check) for number, (tag, code) in enumerate(codes, 1)
              if code and (check := check_script(tag, code)) is not None]
    if not checks:
        return None
    return ScriptFindings(_section(checks), {
        "script_checks": len(checks), "script_findings": sum(len(check.findings) for _, check in checks)}, scripts)


# The section as _section writes it, line by line, so that no other text is ever taken for a part.
_SECTION_RE = re.compile(
    rf"\n{{0,2}}{re.escape(SECTION)}\n((?:\n|- Script \d+ \([^\n]*\n|{re.escape(NOTHING_FOUND)}\n|Found in script \d+:\n"
    rf"|- Line \d+: [^\n]*\n|- \d+ more\.\n)*){re.escape(SECTION_END)}")
_FOUND_RE = re.compile(r"Found in (script \d+):\n((?:- [^\n]*\n)+)")


def in_history(content: str) -> str:
    """An earlier answer as a later prompt holds it. The findings stay, so that "fix this" can be
    asked, in one sentence that names its writer: the model shall not learn to write a section.
    With nothing found the section goes."""
    def note(section: re.Match[str]) -> str:
        found = [f"{script}: {' '.join(line[2:] for line in lines.splitlines())}"
                 for script, lines in _FOUND_RE.findall(section[1])]
        return "\n\n" + HISTORY_NOTE.format(f"It found in {' In '.join(found)}") if found else ""

    return _SECTION_RE.sub(note, content)
