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
"""

from __future__ import annotations

import re
from typing import Final

DATASET_FORM_ENV: Final = "MCP_FTP_DATASET_FORM"
MEMBER_FORM_ENV: Final = "MCP_FTP_MEMBER_FORM"
# The airgap.env keys the chart renders as the two bridge variables (named in probe key lines).
SITE_DATASET_FORM_KEY: Final = "ZOS_FTP_DATASET_FORM"
SITE_MEMBER_FORM_KEY: Final = "ZOS_FTP_MEMBER_FORM"
DEFAULT_DATASET_FORM: Final = "'{dsn}'"
DEFAULT_MEMBER_FORM: Final = "'{dsn}({member})'"
FORM_MAX_CHARS: Final = 32
_DATASET_SHAPE: Final = re.compile(r"(?://)?'\{dsn\}'")
_MEMBER_SHAPE: Final = re.compile(r"(?://)?'\{dsn\}(?:\(\{member\}\)'|'\(\{member\}\))")

# The forms the site probe tries, once each, when the configured form is refused: (name, form).
KNOWN_DATASET_FORMS: Final[tuple[tuple[str, str], ...]] = (
    ("default", DEFAULT_DATASET_FORM),
    ("default_after_slashes", "//" + DEFAULT_DATASET_FORM),
)
KNOWN_MEMBER_FORMS: Final[tuple[tuple[str, str], ...]] = (
    ("default", DEFAULT_MEMBER_FORM),
    ("default_after_slashes", "//" + DEFAULT_MEMBER_FORM),
    ("member_after_quote", "'{dsn}'({member})"),
)


def check_form(key: str, form: str, *, member: bool) -> str:
    """`form` when it is a valid data set (or member) form; else ValueError naming `key`,
    never the form's text."""
    message = (
        f"{key} must be a quoted name form of at most {FORM_MAX_CHARS} characters: "
        + ("{dsn} after the opening quote and ({member}) right after {dsn} or after the closing quote"
           if member else "{dsn} between two quotes")
        + ", optionally after //, and otherwise only the characters ' ( ) /"
    )
    # The shape admits each placeholder once and otherwise only ' ( ) /: no letter, blank or
    # control character can pass, and no second name.
    if len(form) > FORM_MAX_CHARS or (_MEMBER_SHAPE if member else _DATASET_SHAPE).fullmatch(form) is None:
        raise ValueError(message)
    return form


def render(form: str, dsn: str, member: str | None = None) -> str:
    """The wire name: `form` with its placeholders replaced by validated names."""
    text = form.replace("{dsn}", dsn)
    return text.replace("{member}", member) if member is not None else text
