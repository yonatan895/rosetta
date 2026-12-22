"""Redaction of logon secrets that z/OS batch input writes without a PASSWORD keyword
(ADR-0012 D6): FTP client logon lines, NETRC entries, Connect:Direct node ids, Teradata
LOGON, SQL CONNECT, user information in URLs and command-line passwords.

The keyword forms stay in ``bridge.py``. A positional secret has no key of its own, so it is
recognised by where it stands: the input of a step that runs the FTP client, or a block whose
first lines are followed by FTP subcommands only. Inside such a block an unsure word is redacted;
outside one, text is left alone. Every step reads a line a fixed number of times and every
pattern is bounded, so the cost grows with the length of the text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

REDACTED = "[REDACTED]"

# z/OS FTP client subcommands and their usual short forms: a logon ends at the first of them.
_SUBCOMMANDS = frozenset({
    "!", "?", "ACCT", "ACCOUNT", "APPEND", "APP", "ASCII", "ASC", "AS", "AUTH", "BIG5", "BINARY",
    "BIN", "BI", "BLOCK", "BYE", "CCC", "CD", "CDUP", "CLEAR", "CLOSE", "COMPRESS", "CPROTECT",
    "CWD", "DEBUG", "DELETE", "DEL", "DELIMIT", "DIR", "DISCONNECT", "DUMP", "EBCDIC", "EBC",
    "EUCKANJI", "EXIT", "FEATURE", "FILE", "GET", "GLOB", "HANGEUL", "HASH", "HELP", "IBMKANJI",
    "JIS78KJ", "JIS83KJ", "KSC5601", "LANGUAGE", "LCD", "LMKDIR", "LOCSITE", "LOCSTAT", "LPWD",
    "LS", "MDELETE", "MGET", "MKDIR", "MKFIFO", "MODE", "MPUT", "MVSGET", "MVSPUT", "NOOP", "OPEN",
    "PASS", "PASSIVE", "PRIVATE", "PROMPT", "PROTECT", "PROXY", "PUT", "PWD", "QUIT", "QUI",
    "QUOTE", "RECORD", "RENAME", "REN", "RESTART", "RMDIR", "SAFE", "SCHINESE", "SENDPORT",
    "SENDSITE", "SITE", "SJISKANJI", "SRESTART", "STATUS", "STREAM", "STRUCT", "SUNIQUE", "SYSTEM",
    "TCHINESE", "TRACE", "TSO", "TYPE", "UCS2", "USER", "VERBOSE",
})
# Subcommands without an operand: with one, where a user id is expected, it is a user id.
_NO_OPERAND = frozenset({
    "BLOCK", "CDUP", "COMPRESS", "FILE", "LPWD", "NOOP", "PRIVATE", "PWD", "RECORD", "SAFE",
    "STREAM", "SYSTEM",
})
# Subcommands that seldom start a line of anything else: what an unnamed block is known by.
_TELLING = frozenset({
    "APPEND", "ASCII", "BIN", "BINARY", "CD", "CDUP", "CWD", "DIR", "EBCDIC", "GET", "LCD",
    "LOCSITE", "LS", "MDELETE", "MGET", "MKDIR", "MPUT", "PROMPT", "PUT", "QUIT", "QUOTE",
    "SENDSITE", "SITE",
})
# A logon is at most a host, a user id, a password and an account, each on a line of its own.
_LOGON_LINES = 4
_LOGON_WORDS = 3
# How many lines after the first subcommand an unnamed block is judged by.
_JUDGED_LINES = 8

_WORD_RE = re.compile(r"'[^']*'|\"[^\"]*\"|\S+")
_SEQUENCE_RE = re.compile(r"(?<=\s)\d{8}\s*\Z")
_DD_RE = re.compile(r"(?i)//(\S*)\s+DD(?=\s|\Z)(?:\s+(\*|DATA)(?=[\s,]|\Z))?")
_STATEMENT_RE = re.compile(r"(?i)//(?:[^\s*]\S*)?\s+(?:EXEC|JOB|DD|PROC|PEND|SET|IF|ELSE|ENDIF|INCLUDE|JCLLIB|OUTPUT)\b")
_EXEC_RE = re.compile(r"(?i)//(?:[^\s*]\S*)?\s+EXEC\s+(.*)")
_FTP_PROGRAM_RE = re.compile(r"(?i)(?:\A|,)PGM\s*=\s*FTP(?=[\s,]|\Z)")
_PARM_RE = re.compile(r"(?i)\bPARM(?:DD)?(?:\.[^\s=]{1,17})?\s*=\s*(?:\(')?'?")
_DOTTED_HOST_RE = re.compile(r"[\w-]+(?:\.[\w-]+)+")
_OPERAND_CHARS = 1000
_FTP_INPUT_DDS = frozenset({"INPUT", "SYSIN"})

_NETRC_KEYS = frozenset({"login", "password", "account"})

# Connect:Direct SIGNON/SUBMIT/COPY ids: (userid,password[,new password]). A value the line end
# leaves open runs to its closing parenthesis within three lines, or to the end of the text.
_NODE_ID_RE = re.compile(
    r"(?i)\b((?:[PS]NODEID|USERID)\s{0,80}=\s{0,80}\(\s{0,80}(?:-\s{0,80})?"
    r"[^\s,()-][^\s,()]{0,127}\s{0,80}(?:-\s{0,80})?,)"
    r"(?:\"[^\"\n]*\"?|'[^'\n]*'?|[^)\n\"'])*(?:(?:\n[^)\n]{0,80}){1,3}(?=\)|\Z))?"
)
# Teradata utilities: .LOGON [tdpid/]userid,password[,'account'].
_LOGON_COMMA_RE = re.compile(
    r"(?i)(\.[ \t]{0,40}LOGON[ \t]{1,40}(?:[^\s/,;]{1,128}/)?|\bLOGON[ \t]{1,40}[^\s/,;]{1,128}/)"
    r"([^\s/,;]{1,128}[ \t]{0,40},[ \t]{0,40})(?:\"[^\"\n]*\"?|'[^'\n]*'?|[^;\n\"'])+"
)
# SQL: CONNECT TO x USER u USING p. A host variable or a parameter marker is no secret.
_USER_USING_RE = re.compile(
    r"(?i)\b(USER\s{1,80}\S{1,130}\s{1,80}USING\s{1,80})(?!:[A-Z]|\?(?:[\s;]|\Z))"
    r"(?:'(?:[^'\n]|'')*'?|\"[^\"\n]*\"?|[^\s;]+)"
)
_CONNECT_RE = re.compile(r"(?i)\bCONNECT\b")
_STATEMENT_END_RE = re.compile(r"(?i);|\bEND-EXEC\b")
_CONNECT_REACH = 200
# scheme://user:password@host, to the last @ of the word; host:port/... is no user:password.
_URL_USER_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^\s/:@'\"<>]{0,128}:)(?!\d{1,5}/)[^\s'\"<>]{1,256}(?=@)"
)
_URL_USER_CUT_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^\s/:@'\"<>]{0,128}:)[^\s'\"<>]{1,256}\Z")
_QUOTE_PASS_RE = re.compile(r"(?i)\b(QUOTE[ \t]{1,80}(?:PASS|ACCT)[ \t]{1,80})[^\n]+")

_TOOL_RE = re.compile(r"(?i)\b(?:(curl)|ldap(?:search|modify|add|delete|modrdn|exop|compare)|(sshpass))\b")
_CLI_VALUE = r"(?:\"[^\"\n]*\"?|'[^'\n]*'?|\S+)"
_CURL_USER_RE = re.compile(
    r"(\s(?:-u|-U|--user|--proxy-user)[ \t=]{0,40})"
    r"(?:(\"[^\"\n:]{1,128}:)[^\"\n]*|('[^'\n:]{1,128}:)[^'\n]*|([^\s:\"']{1,128}:)\S+)"
)
_LDAP_PASSWORD_RE = re.compile(rf"(\s-w[ \t]{{0,40}})(?!\?){_CLI_VALUE}")
_SSHPASS_RE = re.compile(rf"(\s-p[ \t]{{0,40}}){_CLI_VALUE}")

# The end of a line whose secret may stand on the next one: a tail may not start there.
_OPEN_WORD_RE = re.compile(r"(?i)\b(?:USING|ACCOUNT|ACCT|QUOTE)\Z")
_OPEN_USER_RE = re.compile(r"(?i)\bUSER\s{1,80}\S{1,130}\Z")
_OPEN_NODE_ID_RE = re.compile(r"(?i)\b(?:[PS]NODEID|USERID)\s{0,80}=\s{0,80}\(\Z")


def open_at_line_end(text: str, end: int) -> bool:
    """Whether a match of this module can run from the line ending at `end` into the next."""
    if text[max(0, end - 1) : end] == "\\" or _OPEN_WORD_RE.search(text, max(0, end - 8), end):
        return True
    line = text.rfind("\n", max(0, end - 220), end) + 1
    if _OPEN_USER_RE.search(text, line or max(0, end - 220), end):
        return True
    opened = text.rfind("(", max(0, end - 500), end)
    return opened > text.rfind(")", max(0, end - 500), end) and (
        _OPEN_NODE_ID_RE.search(text, max(0, opened - 170), opened + 1) is not None
    )


# What a logon expects on its next line. "host": a host, then a user id. "user": a user id, or a
# host where that is not known; a password follows either. "secret": every line up to the next
# subcommand may be one.
_Expect = Literal["host", "user", "password", "secret"]


@dataclass
class _Step:
    """The JCL step being read: whether it runs the FTP client, and its EXEC operands."""

    ftp: bool = False
    operands: str = ""

    def add(self, operands: str) -> None:
        """Take one line of EXEC operands; only the first _OPERAND_CHARS are looked at for PARM."""
        self.ftp = self.ftp or _FTP_PROGRAM_RE.search(operands) is not None
        if len(self.operands) <= _OPERAND_CHARS:
            self.operands += operands[:_OPERAND_CHARS]

    def expects(self) -> _Expect:
        """What the FTP client reads first: the host only when PARM surely names none."""
        parm = _PARM_RE.search(self.operands)
        if parm is None:
            return "host" if len(self.operands) <= _OPERAND_CHARS else "user"
        return "host" if self.operands.startswith("(", parm.end()) else "user"


def _words(line: str) -> list[str]:
    """The words of a line, a quoted string being one, without a sequence number in 73-80."""
    if 72 < len(line.rstrip()) <= 80:
        numbered = _SEQUENCE_RE.sub("", line[71:])[1:]
        line = line[:72] + numbered if line[:72].strip() else line
    return _WORD_RE.findall(line)


def _keep_words(line: str, keep: int) -> str:
    """The line with everything after its first `keep` words redacted."""
    for number, word in enumerate(_WORD_RE.finditer(line)):
        if number == keep:
            return f"{line[: word.start()]}{REDACTED}"
    return line


def _is_port(words: list[str], at: int) -> bool:
    return len(words) > at and words[at].isdigit() and len(words[at]) <= 5


class _Block:
    """One run of lines between JCL statements, screened in place."""

    def __init__(self, lines: list[str], start: int, end: int) -> None:
        self._lines = lines
        self._at = [i for i in range(start, end) if lines[i].strip()]
        self._words = [_words(lines[i]) for i in self._at]

    def _first(self, n: int) -> str:
        return self._words[n][0].upper()

    def _comment(self, n: int) -> bool:
        words = self._words[n]
        return words[0][0] == ";" and (len(words) > 1 or words[0] == ";")

    def _fits(self, n: int) -> bool:
        """A line of FTP client input after a logon: a subcommand, its continuation, a comment."""
        continued = n > 0 and self._words[n - 1][-1][-1] == "+"
        return continued or self._first(n) in _SUBCOMMANDS or self._comment(n)

    def screen(
        self, first: _Expect | None, *, in_stream: bool, input_dd: bool, middle: bool, cut: bool
    ) -> None:
        """Screen as FTP client input when `first` says what its first line holds, or when the
        lines show a logon. `in_stream`: the block is the data of a DD statement, named INPUT
        when `input_dd`; `middle`: it started before the text, so its first line may be any line
        of a logon; `cut`: it goes on after the text."""
        if first is not None:
            self._logon(0, first)
        elif self._shows_logon(in_stream=in_stream, input_dd=input_dd, middle=middle, cut=cut):
            self._logon(0, "secret" if middle else "user")
        else:
            self._embedded_logons(cut=cut)

    def _shows_logon(self, *, in_stream: bool, input_dd: bool, middle: bool, cut: bool) -> bool:
        logon = 0
        n = 0
        while n < len(self._at) and self._first(n) not in _SUBCOMMANDS:
            if self._first(n) == "FTP" and len(self._words[n]) > 1:
                return False  # TSO input: the FTP command itself opens the logon
            if not self._comment(n):
                logon += 1
                if logon > _LOGON_LINES or len(self._words[n]) > _LOGON_WORDS:
                    return False
            n += 1
        judged = range(n, min(len(self._at), n + _JUDGED_LINES))
        if any(self._words[i][-1].endswith(";") for i in judged):
            return False  # program source or SQL
        telling = sum(self._first(i) in _TELLING for i in judged)
        fitting = sum(map(self._fits, judged))
        if middle and telling:
            return True
        if (cut or middle) and judged.stop == len(self._at):
            # The subcommands may stand after the cut, which may also cut the last line short.
            whole_lines = judged[:-1] if cut else judged
            if all(map(self._fits, whole_lines)):
                return len(judged) > 0 or in_stream
        if input_dd and telling and 2 * fitting > len(judged):
            return True
        return 4 * fitting >= 3 * len(judged) and (telling >= 2 or (telling > 0 and len(judged) < 3))

    def _embedded_logons(self, *, cut: bool) -> None:
        """A logon inside other text (a here-document, a TSO FTP command): OPEN host, FTP host
        or USER, with an FTP subcommand (or the cut) within the lines a logon takes."""
        n = 0
        while n < len(self._at):
            words = self._words[n]
            word = words[0].upper()
            opens = len(words) > 1 and (
                (word == "USER" and words[1] != "=")
                or (word == "FTP" and len(words) <= 2 * _LOGON_WORDS)
                or (word == "OPEN" and _DOTTED_HOST_RE.fullmatch(words[1]) is not None)
            )
            # A password and an account may follow USER u; nothing follows USER u p.
            between = (0 if len(words) > 2 else 2) if word == "USER" else _LOGON_LINES
            near = range(n + 1, min(len(self._at), n + 2 + between))
            if opens and len(words) <= 2 * _LOGON_WORDS and (
                (cut and near.stop == len(self._at))
                or any(self._first(i) in _TELLING or self._first(i) == "PASS" for i in near)
            ):
                n = self._logon(n, None, stop=True)
            else:
                n += 1

    def _logon(self, n: int, expect: _Expect | None, *, stop: bool = False) -> int:
        """Play the lines from `n` as FTP client input; with `stop`, up to the subcommand after
        the logon, at most a logon's lines. Returns the next line's number."""
        end = min(len(self._at), n + 2 + _LOGON_LINES) if stop else len(self._at)
        while n < end:
            words = self._words[n]
            word = words[0].upper()
            index = self._at[n]
            n += 1
            if word in ("USER", "PASS", "ACCT", "ACCOUNT") and not (
                expect == "password" and len(words) == 1 and word != "PASS"
            ):
                self._redact(index, 2 if word == "USER" else 1)
                if word == "USER":
                    expect = "user" if len(words) == 1 else "password" if len(words) == 2 else "secret"
                else:
                    expect = "secret"
            elif word == "OPEN":
                self._redact(index, 3 if _is_port(words, 2) else 2)
                expect = "user" if len(words) > 1 else "host"
            elif word == "FTP" and expect is None and len(words) > 1:
                hosts = [w for w in words[1:] if w[0] not in "(-"]
                expect = "user" if hosts else "host"
            elif word in _SUBCOMMANDS and not (
                (expect == "password" and len(words) == 1)
                or (expect is not None and word in _NO_OPERAND and len(words) > 1)
            ):
                expect = None
                if stop:
                    return n
            elif expect is not None and not (self._comment(n - 1) and expect != "password"):
                expect = self._logon_line(index, words, expect)
        return n

    def _logon_line(self, index: int, words: list[str], expect: _Expect) -> _Expect:
        if expect == "host":
            self._redact(index, 2 if _is_port(words, 1) else 1)
            return "user"
        if expect == "user":
            self._redact(index, 1)
            return "password" if len(words) == 1 else "secret"
        self._redact(index, 0)
        return "secret"

    def _redact(self, index: int, keep: int) -> None:
        self._lines[index] = _keep_words(self._lines[index], keep)


def _screen_netrc(lines: list[str], *, leading: bool) -> None:
    """NETRC entries: the word after password or account, on the same line or the next."""
    inside, pending = leading, False
    for index, line in enumerate(lines):
        head = line.split(None, 3)[:3]
        if not head:
            continue
        first = head[0].lower()
        if not pending and first not in _NETRC_KEYS:
            inside = (first == "machine" and len(head) > 1 and (len(head) == 2 or head[2].lower() in _NETRC_KEYS)) or (
                first == "default" and len(head) > 1 and head[1].lower() == "login"
            )
        elif not inside:
            inside = first == "login" and len(head) == 3 and head[2].lower() in _NETRC_KEYS
        if not inside:
            continue
        out: list[str] = []
        done = 0
        value = False  # the next word is a value, not a key
        for word in _WORD_RE.finditer(line):
            if pending:
                out.append(line[done : word.start()] + REDACTED)
                done = word.end()
                pending = value = False
            elif value:
                value = False
            else:
                key = word.group().lower()
                pending = key in ("password", "account")
                value = key in ("machine", "login")
        if out:
            lines[index] = "".join(out) + line[done:]


def _screen_command_lines(lines: list[str]) -> None:
    """Passwords given to curl, the LDAP utilities and sshpass, over backslash continuations."""
    pattern: re.Pattern[str] | None = None
    for index, line in enumerate(lines):
        tool = _TOOL_RE.search(line)
        if tool:
            pattern = _CURL_USER_RE if tool.group(1) else _SSHPASS_RE if tool.group(2) else _LDAP_PASSWORD_RE
        if pattern is None:
            continue
        start = tool.end() if tool else 0
        # A leading blank stands for the line end of a continued line.
        lines[index] = line[:start] + pattern.sub(_kept_groups, " " + line[start:])[1:]
        if not line.rstrip().endswith("\\"):
            pattern = None


def _kept_groups(match: re.Match[str]) -> str:
    return "".join(group for group in match.groups() if group) + REDACTED


def _screen_ftp_input(lines: list[str], *, leading: bool, cut: bool) -> None:
    step = _Step()
    seen_step = False
    ddname = ""
    first: _Expect | None = None
    in_stream = input_dd = False
    start = 0
    for index in range(len(lines) + 1):
        line = lines[index] if index < len(lines) else ""
        statement = line.startswith("//")
        if index < len(lines) and not statement and not line.startswith("/*"):
            continue
        if index > start:
            _Block(lines, start, index).screen(
                first,
                in_stream=in_stream,
                input_dd=input_dd,
                middle=leading and start == 0,
                cut=cut and index == len(lines),
            )
        start = index + 1
        first, in_stream, input_dd = None, False, False
        if not statement or line.startswith("//*"):
            continue
        if run := _EXEC_RE.match(line):
            step = _Step()
            step.add(run.group(1))
            seen_step, ddname = True, ""
        elif dd := _DD_RE.match(line):
            ddname = dd.group(1).upper().rpartition(".")[2] or ddname
            in_stream = dd.group(2) is not None
            unread = leading and not seen_step  # the EXEC statement stood before the text
            input_dd = in_stream and (ddname == "INPUT" or (unread and ddname == "SYSIN"))
            if in_stream and (
                (step.ftp and ddname in _FTP_INPUT_DDS) or (unread and ddname in ("INPUT", ""))
            ):
                # An unnamed DD continues an input whose earlier part may hold the user id.
                first = ("user" if unread else step.expects()) if dd.group(1) else "secret"
        elif not _STATEMENT_RE.match(line) and seen_step and not ddname:
            step.add(line[2:].strip())


def redact_logons(text: str, *, leading: bool = False, cut: bool = False) -> str:
    """Redact the positional logon secrets in normalized z/OS text (line ends ``\n``).

    `leading`: the text starts inside a file, after a part that was not kept; `cut`: it ends
    before the file does. Near such an edge the lines that would show a logon may be missing,
    so a short run of logon-shaped lines is redacted there."""
    lines = text.split("\n")
    _screen_ftp_input(lines, leading=leading, cut=cut)
    _screen_netrc(lines, leading=leading)
    _screen_command_lines(lines)
    text = "\n".join(lines)
    text = _NODE_ID_RE.sub(rf"\1{REDACTED}", text)
    text = _LOGON_COMMA_RE.sub(rf"\1\2{REDACTED}", text)
    text = _QUOTE_PASS_RE.sub(rf"\1{REDACTED}", text)
    text = _URL_USER_RE.sub(rf"\1{REDACTED}", text)
    if cut:
        text = _URL_USER_CUT_RE.sub(rf"\1{REDACTED}", text)

    def connect(match: re.Match[str]) -> str:
        """Redact only in a CONNECT statement, whose keyword may stand before a cut start."""
        before = match.string[max(0, match.start() - _CONNECT_REACH) : match.start()]
        statement = _STATEMENT_END_RE.split(before)[-1]
        if _CONNECT_RE.search(statement) or (
            leading and match.start() < _CONNECT_REACH and statement == before
        ):
            return match.group(1) + REDACTED
        return match.group()

    return _USER_USING_RE.sub(connect, text)
