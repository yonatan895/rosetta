# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether a question may need a live source, from its words alone (docs/agent.md#answer-levels).

A chat at an answer level always may read a live source its user is permitted; whether the turn
spends a planning call on it is decided here, before any call. The words steer time and never
permission: a wrong word costs a planning call, or leaves a turn that answers from the manuals.
"""

from __future__ import annotations

import re
from typing import Final, Literal

from rosetta.agent.live_state import names_job_or_dataset
from rosetta.zos_names import BATCH_JOB_ID, names_apart

# live: it names a thing of the site, or a time; manuals: it asks what documentation says, and
# names nothing of the site; open: neither is clear.
Asks = Literal["live", "manuals", "open"]

_LIVE_WORDS: Final = re.compile(
    r"\b(?:our|ours|my|here|"
    r"now|today|tonight|yesterday|currently|at the moment|latest|most recent(?:ly)?|ago|"
    r"last (?:night|day|week|month|hour|run|ipl|time|\d+)|the last \w+ (?:hours?|days?|weeks?|minutes?)|"
    r"this (?:morning|afternoon|evening|week|month|site|system|lpar)|"
    r"splunk|gitlab|merge request|pipeline|repository|branch|commit|"
    r"from smf|did|(?:was|were)(?! issued| incomplete)|(?:has|have) (?:just )?(?:failed|ended|abended|stopped)|"
    r"(?:show|print|read|list|open|display|check|compare|see|get)(?: me)?(?: the| all)? (?:content|contents|members?|jobs?|logs?|files?|lines?)|"
    r"set to use|in (?:member|file)|from (?:the )?\w*lib)\b",
    re.IGNORECASE)
# Of these only the site has one: a job, step, member, procedure, system or transaction by name.
_NAMED: Final = re.compile(
    r"\b(?i:jobs?|jobname|steps?|members?|procs?|procedures?|systems?|lpar|transactions?|regions?|"
    r"programs?|users?|librar(?:y|ies)|projects?|queues?|volumes?) \"?[A-Z#$@][A-Z0-9#$@]{2,}\b"
    r"|\b[A-Z]{3,7}[0-9]{2}\b|\bon [A-Z][A-Z0-9]{2,7}\b|" + BATCH_JOB_ID)
_LIVE_HEBREW: Final = re.compile(
    r"שלנו|אצלנו|שלי|עכשיו|כרגע|היום|אתמול|אמש|הלילה|הבוקר|השבוע|האחרונ|תראה|תראי|הצג|הציגי|תקרא|קרא את|"
    r"נפל|רץ|רצה|ספלאנק|גיטלאב|לוג|מה יש ב")
# A question that names no site thing and holds one of these asks what the documentation says: a message
# or publication number, a word for a manual, a question about meaning, syntax or coding.
_DOCUMENTATION: Final = re.compile(
    r"\b[A-Z]{3,8}[0-9]{3,5}[A-Z]\b|\b[A-Z]{2}[0-9]{2}-[0-9]{4}\b|"
    r"(?i:\b(?:documented|documentation|manuals?|books?|excerpts?|publications?|syntax|versus|"
    r"(?:difference|trade-offs?) between|(?:completion|return|reason|error|abend) codes?|"
    r"(?:statement|parameters?|subparameters?|keywords?|operand) (?:mean|specify|accept|take|do|define)|"
    r"can be (?:coded|specified)|values can|possible values|does .{1,80} (?:mean|indicate|specify|stand for)|"
    r"per the (?:\w+ ){0,3}reference)\b)|"
    r"(?i:\A\W*(?:what (?:is|are) an?\b|explain what\b|define (?:the term|an?)\b|how (?:do|can|should) (?:i|you|one)\b|"
    r"how to\b|compare\b|(?:write|code|draft|construct) (?:an?|me|the|jcl|rexx|idcams)\b))|"
    r"\A\W*(?:מה זה|מה הפירוש|איך (?:כותבים|מגדירים|עושים))\b")


# Of a long message (a pasted log or program) the words at its two ends are looked at.
_END_CHARS: Final = 4000


def asks(message: str) -> Asks:
    """What the question is about, by its words: nothing of it reaches a source or a prompt."""
    question = names_apart(message if len(message) <= 2 * _END_CHARS else f"{message[:_END_CHARS]}\n{message[-_END_CHARS:]}")
    if (_LIVE_WORDS.search(question) or _NAMED.search(question) or _LIVE_HEBREW.search(question)
            or names_job_or_dataset(question)):
        return "live"
    return "manuals" if _DOCUMENTATION.search(question) else "open"
