"""How the bridge writes a data set or member name on the FTP wire (site keys).

A form is operator text holding placeholders: `{dsn}` for the data set name and, in the
member form, `{member}` for the member (or the code-written member pattern of a listing).
The verb (RETR, LIST) stays in code. Placeholders receive only names that already passed the
bridge's name rule and allowlist, and a form may only quote or prefix that one name, so no
form names data the allowlist does not name:

- the data set form is `'{dsn}'`, optionally after `//`;
- the member form holds `({member})` directly after `{dsn}` inside the quotes, or directly
  after the closing quote, optionally after `//`.

`{dsn}` always follows the opening quote: an unquoted name is relative to the user's prefix
and a name after `/` is a z/OS UNIX path. Forms are filled with str.replace, never str.format.

Either key may instead be the word `auto` (ADR-0012 D2 as amended 2026-12-16): the bridge
process then tries the known forms of that kind in their fixed order, each once, on the same
session and for the same validated and allowlisted name, moving on only when the server
permanently refused the command itself; the first form that succeeds is learned and used alone
from then on. Every known form is a fully quoted name of that one data set, so no attempt can
name data the allowlist does not name. `NameForm.send` is the way a read or listing puts a name
on the wire; the site probe's fallback for a refused fixed form renders the same closed list.
"""

from __future__ import annotations

import contextvars
import re
import threading
from collections.abc import Callable
from functools import partial
from typing import Final

DATASET_FORM_ENV: Final = "MCP_FTP_DATASET_FORM"
MEMBER_FORM_ENV: Final = "MCP_FTP_MEMBER_FORM"
# The airgap.env keys the chart renders as the two bridge variables (named in probe key lines).
SITE_DATASET_FORM_KEY: Final = "ZOS_FTP_DATASET_FORM"
SITE_MEMBER_FORM_KEY: Final = "ZOS_FTP_MEMBER_FORM"
DEFAULT_DATASET_FORM: Final = "'{dsn}'"
DEFAULT_MEMBER_FORM: Final = "'{dsn}({member})'"
# The word that asks the bridge to find the working form at run time (per kind).
AUTO: Final = "auto"
FORM_MAX_CHARS: Final = 32
_DATASET_SHAPE: Final = re.compile(r"(?://)?'\{dsn\}'")
_MEMBER_SHAPE: Final = re.compile(r"(?://)?'\{dsn\}(?:\(\{member\}\)'|'\(\{member\}\))")

# Every form the shape rule admits, as (closed name, form), in the order `auto` and the site
# probe try them: the default first, so an unset key and `auto` send the same first command.
KNOWN_DATASET_FORMS: Final[tuple[tuple[str, str], ...]] = (
    ("default", DEFAULT_DATASET_FORM),
    ("default_after_slashes", "//" + DEFAULT_DATASET_FORM),
)
KNOWN_MEMBER_FORMS: Final[tuple[tuple[str, str], ...]] = (
    ("default", DEFAULT_MEMBER_FORM),
    ("default_after_slashes", "//" + DEFAULT_MEMBER_FORM),
    ("member_after_quote", "'{dsn}'({member})"),
    ("member_after_quote_after_slashes", "//'{dsn}'({member})"),
)


def check_form(key: str, form: str, *, member: bool) -> str:
    """`form` when it is `auto` or a valid data set (or member) form; else ValueError naming
    `key`, never the form's text."""
    message = (
        f"{key} must be a quoted name form of at most {FORM_MAX_CHARS} characters: "
        + ("{dsn} after the opening quote and ({member}) right after {dsn} or after the closing quote"
           if member else "{dsn} between two quotes")
        + ", optionally after //, and otherwise only the characters ' ( ) /"
    )
    # The shape admits each placeholder once and otherwise only ' ( ) /: no letter, blank or
    # control character can pass, and no second name.
    if form == AUTO:
        return form
    if len(form) > FORM_MAX_CHARS or (_MEMBER_SHAPE if member else _DATASET_SHAPE).fullmatch(form) is None:
        raise ValueError(message)
    return form


def render(form: str, dsn: str, member: str | None = None) -> str:
    """The wire name: `form` with its placeholders replaced by validated names. A form without
    `{dsn}` (the word `auto` included) is refused: it would send a name relative to the prefix."""
    if "{dsn}" not in form:
        raise ValueError("a name form must hold {dsn}")
    text = form.replace("{dsn}", dsn)
    return text.replace("{member}", member) if member is not None else text


class NameFormUse:
    """What one tool call sent: the closed name of the last form tried per kind, and how many
    name-bearing commands. Names and counts only, never a form's text or a data set name."""

    def __init__(self) -> None:
        self.commands = 0
        self.forms: dict[str, str] = {}
        self.auto = False

    def count(self, kind: str, token: str, *, auto: bool) -> None:
        self.commands += 1
        self.forms[kind] = token
        self.auto = self.auto or auto

    def line(self) -> str | None:
        """The bridge's log line for a call in which an `auto` kind wrote a name; else None."""
        if not self.auto:
            return None
        forms = " ".join(f"{kind}={token}" for kind, token in sorted(self.forms.items()))
        return f"mcp bridge: name forms {forms} commands={self.commands}"


def _accepted(_result: object) -> bool:
    return True


# What the `NameForm.send` attempt under way in this context learns when the server accepts its
# name-carrying RETR (`transfer_opened`); None when the attempt learns only from its result.
_ON_ACCEPT: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar(
    "name_form_on_accept", default=None
)


def transfer_opened() -> None:
    """The server accepted the name-carrying RETR of the attempt under way and opened its
    transfer: under `auto` that is the success that names the target, so its form is fixed for
    the process now, whatever the transfer does next (it may still be cut by the call's deadline,
    fail, or stop at its byte ceiling). A listing learns only from what it read. Outside an
    attempt that learns this way: nothing."""
    learn = _ON_ACCEPT.get()
    if learn is not None:
        learn()


def _never(_exc: BaseException) -> bool:
    return False


class FormRefused(Exception):
    """Raised by a `send` when the server permanently refused the name-carrying command itself,
    before its transfer opened; `reply` is the original exception, raised as it is whenever no
    other form is tried, so the client mapping stays today's."""

    def __init__(self, reply: BaseException) -> None:
        super().__init__("the name form was refused")
        self.reply = reply


class NameForm:
    """One kind's name form for the life of the bridge process: a fixed form, or `auto` with
    the form it learned. Thread-safe: concurrent first reads may each try forms, and the first
    success to arrive is the one learned; no later success replaces it."""

    def __init__(self, kind: str, configured: str, known: tuple[tuple[str, str], ...]) -> None:
        self.kind = kind
        self.configured = configured
        self._known = known
        self._lock = threading.Lock()
        self._learned: tuple[str, str] | None = None

    @property
    def auto(self) -> bool:
        return self.configured == AUTO

    @property
    def learned(self) -> str | None:
        """The closed name of the learned form; None while nothing is learned (or fixed)."""
        with self._lock:
            return self._learned[0] if self._learned else None

    def candidates(self) -> tuple[tuple[str, str], ...]:
        """The forms the next command may try, in order: one unless `auto` has learned nothing."""
        if not self.auto:
            token = {form: name for name, form in self._known}.get(self.configured, "configured")
            return ((token, self.configured),)
        with self._lock:
            learned = self._learned
        return (learned,) if learned is not None else self._known

    def _learn(self, token: str, form: str) -> None:
        with self._lock:
            if self._learned is None:
                self._learned = (token, form)

    def send[T](
        self,
        dsn: str,
        member: str | None,
        send: Callable[[str], T],
        *,
        use: NameFormUse | None = None,
        proves: Callable[[T], bool] = _accepted,
        missing: Callable[[BaseException], bool] = _never,
    ) -> T:
        """`send` the validated name in each candidate form until one is not refused (`send`
        raises `FormRefused` only for a permanent refusal of the name-carrying command itself).
        Any other failure ends the command as it would with a fixed form. A success that `proves`
        the form (the reply names the exact target) is learned under `auto`; one that does not
        is returned without learning. With the default `proves` (a RETR) the success is the
        server's accept: the form is learned when the transfer opens (`transfer_opened`), so a
        read cut after that still teaches it. All refused: the first refusal that says the name is
        `missing` (a not-found answer) is raised, else the first refusal (the default form's),
        so a server that cannot parse the default form still answers a missing name as missing."""
        candidates = self.candidates()
        refusals: list[BaseException] = []
        for token, form in candidates:
            name = render(form, dsn, member)
            if use is not None:
                use.count(self.kind, token, auto=self.auto)
            on_accept = partial(self._learn, token, form) if self.auto and proves is _accepted else None
            attempt = _ON_ACCEPT.set(on_accept)
            try:
                result = send(name)
            except FormRefused as refusal:
                if len(candidates) == 1:
                    raise refusal.reply from None
                refusals.append(refusal.reply)
                continue
            finally:
                _ON_ACCEPT.reset(attempt)
            if self.auto and proves(result):
                self._learn(token, form)
            return result
        raise next((exc for exc in refusals if missing(exc)), refusals[0])


class NameForms:
    """The data set and member forms of one bridge process (or one site probe run)."""

    def __init__(self, dataset_form: str, member_form: str) -> None:
        self.dataset = NameForm("dataset", dataset_form, KNOWN_DATASET_FORMS)
        self.member = NameForm("member", member_form, KNOWN_MEMBER_FORMS)

    def of(self, member: bool) -> NameForm:
        return self.member if member else self.dataset
