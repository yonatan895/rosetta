"""Redaction of logon secrets that z/OS batch input writes (ADR-0012 D6): password operands of RACF,
TSO and IDCAMS commands, and the forms without a PASSWORD keyword: FTP client logon lines, NETRC
entries, Connect:Direct node ids, Teradata LOGON, SQL CONNECT, user information in URLs and
command-line passwords.

The key=value forms stay with each caller. A positional secret has no key of its own, so it is
recognised by where it stands: the input of a step that runs the FTP client, or a block whose
first lines are followed by FTP subcommands only. Inside such a block an unsure word is redacted;
outside one, text is left alone. Every step reads a line a fixed number of times and every
pattern is bounded, so the cost grows with the length of the text. The number of lines never
changes. This is the one owner of these rules, for the z/OS bridge and the GitLab gateway."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterator
from functools import partial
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
# Subcommands no shell, build file or program source starts a line with by habit: in a repository
# an unnamed block needs one of them too.
_TRANSFER = frozenset({
    "ASCII", "BINARY", "EBCDIC", "GET", "LCD", "LOCSITE", "MDELETE", "MGET", "MPUT", "PUT", "QUOTE",
    "SENDSITE",
})
_NAME_RE = re.compile(r"[\w$#@.\\:-]+")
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
_DOTTED_HOST_RE = re.compile(r"[\w-]+(?:\.[\w-]+)+")
_FTP_INPUT_DDS = frozenset({"INPUT", "SYSIN"})

# "SECOND PASS: READ THE FILE" is a run over data and no password: a number stands before it, and behind the
# colon a sentence that opens with one of these verbs and an article. All that this shows more is the verb. One that
# ends in a quote and a bracket may be the phrase of an operand.
_NO_RUN = (
    r"(?:(?<!\b(?:1st|2nd|3rd)[ \t])(?<!\b(?:first|third|final)[ \t])(?<!\b(?:second|fourth)[ \t])"
    r"|(?!pass[ \t]?:[ \t]{1,8}(?:assign|build|calculate|check|clear|close|collect|compare|copy|count|create|delete|fill|find|"
    r"load|match|merge|move|open|print|process|read|resolve|scan|select|sort|update|validate|write)"
    r"[ \t]{1,8}(?:the|an?|all|each|every)[ \t]{1,8}[a-z]+(?![\w#$@=:(/-]|[^'\"\n]{0,100}['\"]\))))"
)
# Password keywords as RACF, TSO and JCL spell them (any case): ADDUSER/ALTUSER/
# PASSWORD/LOGON operands, their NEW* forms, and PassTicket/session key operands.
PASSWORD_WORDS = (
    r"new(?:password|passwd|passphrase|phrase|pass|pw)|"
    rf"password|passwd|passphrase|phrase|{_NO_RUN}pass|pwd|pw|"
    r"keymasked|keyencrypted|sesskey"
)
# Key words of the key=value form, for each caller's own pattern.
VALUE_WORDS = (
    rf"{PASSWORD_WORDS}|secret|api[_-]?key|apikey|"
    r"auth[_-]?token|access[_-]?token|bearer[_-]?token|token|credential"
)
# VSAM (IDCAMS) and ACF2 keywords, which only take their value in brackets.
_OPERAND_WORDS = rf"{PASSWORD_WORDS}|(?:master|control|update|read)pw|pwphrase"
_STATEMENT_WORDS = r"(?:\.[ \t]{0,40})?logon|[ps]nodeid|user(?:id)?|using|quote|acc(?:oun)?t|curl|ldap\w*|sshpass"
# Every word that a screening rule starts with, or that stands before the last part of one.
KEY_WORDS = rf"{_OPERAND_WORDS}|token|bearer|basic|{_STATEMENT_WORDS}"
# The rest of a card after its continuation mark: blanks and a number in columns 73-80.
CARD_END = r"[ \t]{0,80}(?:\d{8}[ \t]{0,8})?\n"
MARK = rf"[-+\\]{CARD_END}"
# Between the words of a statement: blanks, and marks that take it on to the next card.
_BLANK = rf"(?:[ \t]|{MARK})"
_GAP = rf"(?:\s++|{MARK})"
_CARD_GAP = rf"(?:[ \t]{{1,80}}\d{{8}}(?=\s))?{_GAP}++"
# No value: the next card starts with an option, a symbol, a JCL line, a keyword, an operand, a label,
# a message or a sentence.
A_VALUE = (
    rf"(?!\s*+(?:[-+](?!{CARD_END})|[%)&]|/[/*]|(?:{KEY_WORDS})(?![^\s()=:,])"
    r"|=\w+['(]|[\w$#@]*\(|['\"]?[\w$#@.-]+['\"]?[ \t]*=[ \t]*[^\s=]|['\"]?[\w .-]+['\"]?:[\s'\"]"
    r"|[a-z]{3,5}\d{3,5}[a-z] \w|[a-z]+(?: [a-z]+){3}))"
)
# Between a key and its value: a mark that takes the statement on to the card with the value.
TO_VALUE = rf"(?:{MARK}{A_VALUE}[ \t]*+)"
# Behind the characters of a value: a mark that takes it on, for - only to column 1, as TSO does.
JOIN = rf"(?<![-+=:\s])(?<!{re.escape(REDACTED)})(?:[+\\]{CARD_END}[ \t]*+|-{CARD_END}(?![ \t])){A_VALUE}"
# Between a word and its value: a mark with a blank before it or behind it.
NEXT_WORD = rf"(?:(?<=\s){MARK}|{MARK}(?=[ \t])){A_VALUE}"
# What stands between Bearer or Basic and its token, and what makes up the token. On the next card a word
# with a colon is a key or a URL.
_NO_KEY = r"(?!\s*+\S*:)"
TO_TOKEN = rf"(?:\s++|{NEXT_WORD}{_NO_KEY})++"
TOKEN = rf"(?:{JOIN}{_NO_KEY}|[A-Za-z0-9._~+/=-])"

# What stands behind a password word and is no password: a word that a sentence, a heading or a declaration goes on with,
# and signs alone. Any word that is not in this list may be one.
_GOES_ON = (
    "a|about|accepted|access|address(?:es)?|after|again|against|aging|algorithm|all|already|also|always|an|and|any|appearing|are|area|as|asked|assigned|associated|at|"
    "attempt(?:s|ed)?|attribute[sd]?|authentication|authority|banned|be|because|becomes?|been|before|being|below|between|bits?|both|buffer|but|by|bytes?|call(?:s|ed)?|can|cannot|"
    "cards?|case|change(?:s|d|r)?|changing|char(?:acter)?s?|check(?:s|ed|er|ing)?|checking|combination|commands?|consists?|contains?|contents?|control|correct(?:ly)?|"
    "could|current(?:ly)?|data|datasets?|dates?|days?|dc|decrypt(?:ed|ion|s)?|definition|denial|descriptor|details?|display(?:ed|s)?|do|does|ds|during|each|either|else|"
    "encrypt(?:ed|ion|s)?|enforcement|ent(?:er|ered|ry|ries)|equ|etc|even|every|exists?|exits?|expir(?:ation|e|ed|es|ing|y)|facility|fail(?:s|ed|ure|ures)?|features?|"
    "fields?|files?|flags?|for|format|found|from|functions?|generation|given|guesses|had|handling|has|hash(?:ed|es|ing)?|have|having|here|history|hidden|how|however|"
    "if|ignored|in|incorrect|indicat(?:ion|ors?)|info|information|input|instead|interval|into|invalid|is|isn't|it|its|itself|just|keyed|keys?|last|later|length|levels?|"
    "like|limits?|lines?|list|location|management|mask(?:ed)?|match(?:es)?|maximum|may|messages?|might|minimum|mismatch|missing|mode|more|must|name|need(?:s|ed)?|"
    "never|new|no|nor|not|now|number|of|omitted|on|once|one|only|onto|operands?|options?|or|otherwise|out|output|over|panels?|param(?:eter)?s?|parm|part|per|phrases?|"
    "pic|picture|pointers?|plus|policy|policies|processing|program|prompt(?:s|ed|ing)?|protect(?:ed|ion|s)?|provided|quality|records?|refused|rejected|related|replied|"
    "request(?:s|ed)?|required|reset(?:s|ting)?|restrictions?|retry|return(?:s|ed)?|revalidation|revoked|right|routines?|rules?|same|saved|screens?|security|see|"
    "selection|settings?|shall|should|since|so|some|specif(?:y|ied)|starts?|status|still|stored|strings?|structure|such|supplied|support|switch|syntax|table|text|than|"
    "that|the|their|them|then|there|these|they|this|those|through|thus|to|together|too|twice|typed|typing|under|unchanged|unless|until|up|updated?s?|updating|upon|"
    "use[ds]?|using|utility|valid(?:ated|ation|ity)?|values?|variables?|verif(?:y|ies|ied|ication)|via|violations?|warnings?|was|were|what|when|where|whether|"
    "which|while|who|whose|will|with|within|without|words?|would|yet|you|your"
)
NO_PASSWORD_RE = re.compile(
    rf"(?i)(?:\(?(?:{_GOES_ON})(?:(?=[/-][a-z])|['\")\]]{{0,3}}[.,;:?!]{{0,3}}['\")]{{0,2}}(?=\s|\Z))"
    r"|[-*/+|=<>:^&.;,()'\"%?_!\\]{1,80}(?=\s|\Z)|(?<=[^\n]{72})\d{8}(?=\s|\Z))"
)
# A statement of assembler language that has a label. Some of them tell that a text is a program of it.
_ASSEMBLER_WORDS = (
    "AIF|AGO|ANOP|BALR?|BASR?|BCTR?|BE|BNE|BNZ|BZ|CLC|CLI|CNOP|CSECT|DC|DCB|DROP|DS|DSECT|EQU|EXEC|GBL[ABC]|ICM?|LA|LCL[ABC]|LH|LM|LR|LTORG|LTR|MVC|MVI|NI|OI|ROB|"
    "SET[ABC]|SLR|SR|STC|STH|STM|TM|TPUT|USING|WTO|XC|XR"
)
LABELLED = rf"[\w@#$&.]{{1,63}}[ \t]+(?:{_ASSEMBLER_WORDS})(?=\s)"
_ASSEMBLER_RE = re.compile(r"(?m)^(?-i:[A-Z@#$][\w@#$]{0,62})?[ \t]+(?:BALR|BASR|CLC|CSECT|DSECT|LA|LR|LTORG|MVC|MVI|STM|USING)[ \t]")


def is_assembler(text: str) -> bool:
    return sum(1 for _ in zip(range(3), _ASSEMBLER_RE.finditer(text), strict=False)) == 3


# A name that holds a word for a password is read once, from its start, and only when it has 128 characters or fewer: so the
# time grows with the length of the text. A name that ends like one of a length, a message or a switch is none.
PASSWORD_STEMS = r"PASS(?:W(?:OR|R)?D|PHRASE)|PASW(?:OR|R)?D|PSW(?:OR|R)?D"
_STEM_RE = re.compile(rf"(?i){PASSWORD_STEMS}|(?<![A-Z0-9])PASS(?![A-Z0-9])|PWD?(?![A-Z0-9])|PASS[ \t]")
_NAME_MAX = 128
_NO_FIELD = "LEN|LENGTH|MSG|MESSAGE|PROMPT|LABEL|HEADER|TITLE|SWITCH|FLAG|IND|ERR|ERROR|COUNT|CNT|ATTR"
_NO_KEY_NAME = (
    rf"{_NO_FIELD}|POLIC(?:Y|IES)|EXPIR\w{{0,10}}|FILE|PATH|RULES?|REQUIRED|ENABLED|DAYS|DATE|INTERVAL|HISTORY|MIN|MAX|MINIMUM|MAXIMUM|TYPE|HINT|OPTIONS?|"
    r"ATTEMPTS|RETRIES|RESET|CHANGED?"
)


def _named(chars: str, but: str) -> str:
    """A whole name of these characters that is named for a password and does not end with one of `but`."""
    stem = rf"(?:{PASSWORD_STEMS}|(?<![A-Z0-9])(?:PASS|PWD|PW)(?![A-Z0-9]))(?!S(?!{chars}))"
    upto = f"{chars}{{0,{_NAME_MAX}}}?"
    return rf"(?<!{chars})(?={upto}{stem})(?!{upto}(?:{but})(?!{chars})){chars}{{1,{_NAME_MAX}}}+"


# A field that is named for a password, and the value that a program gives it: VALUE of COBOL and INIT of PL/I, MOVE of a
# literal, DC and MVC of assembler language. Between the field and its VALUE stands no other word for a password.
_FIELD = _named(r"[\w$#@-]", _NO_FIELD)
_LITERAL = r"(?:'(?:[^'\n]|'')*+'?|\"(?:[^\"\n]|\"\")*+\"?)"
_LITERALS = rf"{_LITERAL}(?:(?:\n[^\n]{{6}}-[ \t]*+|[\s,]++(?:THRU\s++|THROUGH\s++)?(?:ALL\s++)?[XNGZ]{{0,2}}){_LITERAL})*+"
FIELD_VALUE_RE = re.compile(
    rf"(?i)({_FIELD}\s(?:[^.,;'\"PVI]|\.(?=\w)|P(?!ASS|ASW|SW|W)|(?<=\w)[VI]|[VI](?!ALUE|NIT)){{0,300}}+"
    rf"(?:VALUES?(?:\s++(?:IS|ARE))?|INIT(?:IAL)?\s*+\()\s*+(?:ALL\s++)?[XNGZ]{{0,2}})(?:{_LITERALS}|\d{{3,31}})"
)
_NO_TARGET = r"(?!(?:ADD|CALL|DISPLAY|ELSE|END-\w+|EXEC|GO|IF|MOVE|PERFORM|READ|SET|STRING|TO|WRITE)\b)"
_TO_FIELD = rf"\s++TO\s++(?:{_NO_TARGET}[\w$#@-]{{1,31}}+(?:\s*+\([^()\n]{{0,40}}\))?[\s,]++){{0,8}}?{_FIELD}"
_MOVED_RE = re.compile(rf"(?i)(?:(?<!')(?=')|(?<!\")(?=\")){_LITERAL}(?={_TO_FIELD})")
_MOVED_CUT_RE = re.compile(rf"(?i)(\bMOVE\s+(?:ALL\s+)?[XNGZ]{{0,2}}){_LITERAL}(?=\s*(?:T|TO(?:\s[^.'\"]{{0,200}})?)?\Z)")
_LABEL = rf"[\w$#@]{{0,60}}?(?:{PASSWORD_STEMS}|(?:(?<!BY)PASS|PWD?)(?=[ \t,(+]))(?![\w$#@]{{0,60}}?(?:{_NO_FIELD})(?![\w$#@]))"
_CONSTANT_RE = re.compile(
    rf"(?im)(^{_LABEL}[\w$#@]*[ \t]+DC[ \t]+|\bMVC[ \t]+{_LABEL}[^\s=']{{0,60}},=)(?:[^\s'\"]*+'(?:[^'\n]|'')*+'?)+"
)
_LITERAL_IN_RE = re.compile(rf"(?i)((?:X(?:L\d+)?)?){_LITERAL}|\b\d{{3,31}}\b")
# No value: blanks, one character or byte, a row of stars, and the same byte of no character all over.
_EMPTY_LITERAL_RE = re.compile(r"(?i)X(?:L\d+)?'(?:(?:00|40|FF)*|[0-9A-F]{2})'|(['\"])(?:[ \t]*|[^\n]|\*+)\1|0+")


def _hide_literals(match: re.Match[str]) -> str:
    """The literals of a match, without the words around them."""
    kept = match[1] if match.re.groups else ""
    return kept + _LITERAL_IN_RE.sub(
        lambda one: one.group() if _EMPTY_LITERAL_RE.fullmatch(one.group()) else (one[1] or "") + _marks(one.group()[len(one[1] or ""):]), match.group()[len(kept):])


def redact_fields(text: str, *, cut: bool = False) -> str:
    """Redact the value that a program gives a field named for a password."""
    if _STEM_RE.search(text) is None and not cut:
        return text
    for rule in (FIELD_VALUE_RE, _MOVED_RE, _CONSTANT_RE, *([_MOVED_CUT_RE] if cut else [])):
        text = rule.sub(_hide_literals, text)
    return text


# A quoted value; the byte cap or the end of a record can cut its closing quote off.
QUOTED = rf"\"(?:{MARK}|[^\"\n])*+\"?|'(?:{MARK}|[^'\n])*+'?"

# A key between quotes, as JSON, YAML and the texts of programs write it: the quote behind its word, which a string can
# double or escape; no secret (a truth value, nothing, or an object, whose own keys tell); and the value to its end.
KEY_QUOTE = r"\\{0,3}['\"]{1,2}"
NO_LITERAL = (
    r"(?!(?:true|false|null|none|~)(?:[ \t]*(?:[,;\n]|[}\])](?!\w))|[ \t]+(?:\#|//))"
    r"|(?:\\?\"\\?\"|\\?'\\?')[ \t]*(?:[,;}\])\n]|\Z)"
    r"|\[\s*\]|(?:\[\s*)?\{(?:\s*(?:\}|\\{0,3}['\"]{1,2}[\w.$-]{1,64}\\{0,3}['\"]{1,2}\s*:)|[ \t]*\n))"
)
_TO_ITS_QUOTE = r"(?:\"(?:\\[^\n]|[^\"\\\n])*+\"?)++|(?:'(?:\\[^\n]|[^'\\\n])*+'?)++"
KEYED_VALUE = (
    r"(?:\\\"(?:\\{3}\"|(?!\\\")[^\n])*+(?:\\\")?|\\'(?:\\{3}'|(?!\\')[^\n])*+(?:\\')?"
    r"|\"\"(?=[^\s,;}\])])(?:\"{4}|(?!\"\")[^\n])*+(?:\"\")?"
    rf"|{_TO_ITS_QUOTE}|\[(?:{_TO_ITS_QUOTE}|[^\]\"'{{]){{0,400}}+\]?"
    r"|(?:[^\s,;}\]]|[}\]](?![\s,;}\]]))++)"
)

# For a text whose values are hidden before it is screened: a value with a word that another rule needs, and so is left to
# the screen. Out of a value that its own quote closes, only a statement or an open sign leads on.
_RULE_WORD = rf"(?<![A-Z0-9#$@])(?:{KEY_WORDS}|{VALUE_WORDS}|connect)(?![A-Z0-9])"
LEADS_ON_RE = re.compile(
    rf"(?is)(?=\\?[\"'\[].*\w\\?[\"'\]]{{1,2}}\Z).*?(?:(?<![A-Z0-9#$@])(?:{_STATEMENT_WORDS}|connect)(?![A-Z0-9])|{_RULE_WORD}\s*[(=:])"
    rf"|(?!\\?[\"'\[].*\w\\?[\"'\]]{{1,2}}\Z)(?:-[upw]\b|.*?(?:://|{_RULE_WORD}))"
)

# Behind the sign and no value: the quote that ends the text around the key, nothing between quotes, one digit, and a function
# that an assignment calls.
_ARGUMENTS = r"\((?:[A-Z_@#$!?.&]+(?![\w])|\d{1,4}(?![\w])|'(?:[^\w'\n]{0,3}|\w)'|[ \t,()+*/|%-])*+(?=[\s;]|\*/|\Z)"
NO_VALUE = (
    r"(?:['\"](?:[);]|,(?:\s|[A-Z]{2,}=|\Z)|\.(?:\s|\Z)|[ \t]*+[*X]?[ \t]*+(?:\d{8}[ \t]*+)?(?:\n|\Z))|=*>(?=\s|\Z)|(?:''|\"\")(?=[\s,;)]|\Z)"
    rf"|\(?\d{{1,2}}\)|\d(?=[\s,;)]|\Z)|(?<==[ \t])[A-Z_@#$!?][\w@#$!?.]*{_ARGUMENTS}"
    rf"|(?<==)(?:BITXOR|COPIES|C2X|D2C|D2X|LEFT|POS|REVERSE|RIGHT|SPACE|STRIP|SUBSTR|TRANSLATE|TRIM|UPPER|WORD|WORDPOS|X2C){_ARGUMENTS}"
    rf"|(?:{KEY_QUOTE})?VALUE(?:{KEY_QUOTE})?\s*+[:=]|[|>][-+]?[ \t]*\n[ \t])"
)
NO_VALUE_RE = re.compile(rf"(?i){NO_VALUE}")
_COMPARED_RE = re.compile(r"(?i)(?:[=!]=|(?<!\w)(?:case|eq|in|is|when))[ \t]*['\"][\w$#@.-]*\Z")
# A value that YAML writes as a block below its key.
BLOCK = r"(?:[|>][-+]?[ \t]*\n[ \t]+)?"
# A key that is named for a password in a part of its name, as DB_PASSWORD or dbPassword are: with a sign, as a tag, or with its value in a
# key "value" beside it or below it. Not one that is named for a rule about passwords.
_KEY_NAME = _named(r"[\w$#@.-]", _NO_KEY_NAME)
_KEY_GAP = r"[ \t]*+(?:\n\s*+(?!-[ \t]|['\"]?[\w.-]{1,40}+['\"]?[ \t]{0,40}[:=]))?+"
# PASS, PWD and PW alone are plain keys, with a rule of their own.
_KEYED_RE = re.compile(
    rf"(?i)((?!(?<![\w$#@.-])(?:PASS|PWD|PW)(?![\w$#@.-])){_KEY_NAME}(?:{KEY_QUOTE})?{_KEY_GAP}[=:]{_KEY_GAP}{BLOCK})(?!{NO_VALUE}){NO_LITERAL}"
    rf"(?:\([^)\n]*+\)?|{KEYED_VALUE})"
)
_PAIR = (
    rf"(?:{KEY_QUOTE})?(?!VALUE\b)[\w.-]{{1,40}}+(?:{KEY_QUOTE})?\s*+[:=]\s*+"
    r"(?:\"[^\"\n]{0,400}+\"|'[^'\n]{0,400}+'|[^\s,{}\"'<>]{1,80}+)\s*+,?\s*+"
)
_BESIDE_RE = re.compile(
    rf"(?i)({_KEY_NAME}(?:{KEY_QUOTE})?\s*+[:=,]?(?:\s++|{TO_VALUE})*+\{{?\s*+(?:{_PAIR}){{0,3}}?(?:{KEY_QUOTE})?VALUE(?:{KEY_QUOTE})?\s*+[:=]\s*+)"
    rf"{NO_LITERAL}{KEYED_VALUE}"
)
_TAG = rf"{_KEY_NAME}(?:\s++(?:[\w.:-]{{1,40}}+=[^<>\n]{{0,200}}+)?)?>\s*+(?:<!\[CDATA\[)?"
_TAG_RE = re.compile(
    rf"(?i)({_TAG})(?:[^<\]]{{1,200}}+(?=(?:\]\]>)?</[\w.:-]{{0,60}}?(?:{PASSWORD_STEMS}|PWD|PW|PASS))|[^<\s\]]{{1,200}}+\Z)")
_TAG_CUT_RE = re.compile(rf"(?i)({_TAG})[^<\]]{{1,200}}+(?=(?:\]\]?>?)?(?:</?[\w.:-]{{0,60}})?\Z)")
# What follows a quote that is doubled in a quoted value.
_DOUBLED_RE = re.compile(rf"(?i)((?:{VALUE_WORDS})\s*+[=:]\s*+{re.escape(REDACTED)}(?:'|(?=[^'\n]{{0,80}}'')))(?=[^\s,;)'])[^'\n]*+'++")
# A key alone on a card of comment, and its value alone on the next one.
_COMMENTED_RE = re.compile(rf"(?im)^((?://\*|/\*|\*)[ \t]*(?:{PASSWORD_WORDS}|account)[ \t]*\n\s*+(?://\*|/\*|\*)[ \t]*)(?:{QUOTED}|[^\s*]\S*)(?=[ \t*/=+-]*$)")
KEYS_OVER_LINES = (FIELD_VALUE_RE, _KEYED_RE, _BESIDE_RE, _TAG_RE)


# No longer value is looked at for whether it is no secret: so what is left alone is read again a few times at most.
SHORT = 200


def opens_a_block(match: re.Match[str]) -> bool:
    """A comparison with the name of a key at the end of a line, as in `if key == "password":`: the next line is no value of it."""
    key = match[1].rstrip()
    if match.end() - match.end(1) > SHORT or re.search(r"['\"]|://", match.group()[len(match[1]):]):
        return False
    return key.endswith(":") and "\n" in match[1][len(key):] and _COMPARED_RE.search(_line_before(match.string, match.start())) is not None


def redact_keys(text: str, *, cut: bool = False) -> str:
    """Redact the value of a key that only a part of its name tells: of a tag, in a key "value", and behind a sign."""
    for rule in (_DOUBLED_RE, _USER_SLASH_RE, _COMMENTED_RE):
        text = hide_values(rule, text, statements=True)
    if _STEM_RE.search(text) is None:
        return text

    def no_secret(match: re.Match[str]) -> bool:
        return match.end() - match.end(1) <= SHORT and match.string.endswith(REDACTED, match.end(1), match.end()) or opens_a_block(match)

    for rule in (*([_TAG_CUT_RE] if cut else []), _TAG_RE, _BESIDE_RE, _KEYED_RE):
        text = hide_values(rule, text, no_secret, statements=True)
    return text


_NETRC_KEYS = frozenset({"login", "password", "account"})

# Connect:Direct SIGNON/SUBMIT/COPY ids: (userid,password[,new password]). A value the line end
# leaves open runs to its closing parenthesis within three lines, or to the end of the text.
_NODE_ID_RE = re.compile(
    rf"(?i)\b((?:[PS]NODEID|USERID){_GAP}*+={_GAP}*+\({_GAP}*+[^\s,()]{{0,128}}{_GAP}*+,)"
    rf"(?:{QUOTED}|[^)\n\"'])*(?:(?:\n[^)\n]{{0,80}}){{1,3}}(?=\)|\Z))?"
)
# Teradata utilities: .LOGON [tdpid/]userid,password[,'account'].
_LOGON_COMMA_RE = re.compile(
    rf"(?i)(\.[ \t]{{0,40}}LOGON{_BLANK}{{1,40}}(?:[^\s/,;]{{1,128}}/)?|\bLOGON{_BLANK}{{1,40}}[^\s/,;]{{1,128}}/)"
    rf"([^\s/,;]{{1,128}}{_BLANK}{{0,40}},{_BLANK}{{0,40}})(?:{QUOTED}|[^;\n\"'])+"
)
# USER=name/password and USERID=name/password, as a PARM has it.
_USER_SLASH_RE = re.compile(r"(?i)\b(USER(?:ID)?=[A-Z#$@&][\w#$@&.]{0,9}/)[^\s,;)'\"]+")
# SQL: CONNECT TO x USER u USING p. A host variable or a parameter marker is no secret.
_USER_USING_RE = re.compile(
    rf"(?i)\b(USER{_GAP}++\S{{1,130}}{_CARD_GAP}USING{_CARD_GAP})(?!:[A-Z]|\?(?:[\s;]|\Z))"
    rf"(?:(?:{QUOTED})+|[^\s;]+)"
)
_CONNECT_RE = re.compile(r"(?i)\bCONNECT\b")
_STATEMENT_END_RE = re.compile(r"(?i);|\bEND-EXEC\b")
_CONNECT_REACH = 200
# scheme://user:password@host, to the last @ of the word; host:port/... is no user:password.
_URL_USER_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^\s/:@'\"<>]{0,128}:)(?!\d{1,5}/)[^\s'\"<>]{1,256}(?=@)"
)
_URL_USER_CUT_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^\s/:@'\"<>]{0,128}:)[^\s'\"<>]{1,256}\Z")
_QUOTE_PASS_RE = re.compile(rf"(?i)\b(QUOTE{_BLANK}{{1,80}}(?:PASS|ACCT){_BLANK}{{1,80}})[^\n]+")

_TOOL_RE = re.compile(r"(?i)\b(?:(curl)|ldap(?:search|modify|add|delete|modrdn|exop|compare)|(sshpass))\b")
_COMMAND_RE = re.compile(rf"{_TOOL_RE.pattern}(?:\\{CARD_END}|[^\n])*+")
# A template field or a command substitution may hold blanks.
_CLI_WORD = r"(?:(?:\{\{[^}\n]{1,80}\}\}|\$\([^)\n]{1,80}\))\S*|\S+)"
_CLI_VALUE = rf"(?:{QUOTED}|{_CLI_WORD})"
_CURL_USER_RE = re.compile(
    rf"(\s(?:-u|-U|--user|--proxy-user)(?:=|{_BLANK}){{0,40}})"
    rf"(?:(\"[^\"\n:]{{1,128}}:)(?:{MARK}|[^\"\n])*+|('[^'\n:]{{1,128}}:)(?:{MARK}|[^'\n])*+|([^\s:\"']{{1,128}}:){_CLI_WORD})"
)
_LDAP_PASSWORD_RE = re.compile(rf"(\s-w{_BLANK}{{0,40}})(?!\?){_CLI_VALUE}")
_SSHPASS_RE = re.compile(rf"(\s-p{_BLANK}{{0,40}}){_CLI_VALUE}")

# TSO: LOGON userid/password[/newpassword].
_TSO_LOGON_RE = re.compile(
    rf"(?i)\b(LOGON{_GAP}++[A-Z#$@][A-Z0-9#$@]{{0,7}}/)(?:{JOIN}|[^\s/])*+(?:/(?:{JOIN}|[^\s/])*+)?"
)
# A value that only names a variable or a template field, as scripts in a repository write it. In
# single quotes a shell takes $NAME as it stands, so there it can be the secret itself.
_VARIABLE_RE = re.compile(
    r"\"?\$\w{1,80}\"?|[\"']?(?:\$\{[^}\s]{1,80}\}|\$\([^)\n]{1,80}\)|\{\{[^}\n]{1,80}\}\})[\"']?"
)


def mask(match: re.Match[str], *, code: bool = False) -> str:
    """The groups of a match kept, the rest redacted line by line."""
    kept = "".join(group for group in match.groups() if group)
    value = match.group()[len(kept) :]
    if code and "'" not in kept and _VARIABLE_RE.fullmatch(value.strip()):
        return match.group()
    return kept + _marks(value)


# A card that opens a statement of JCL, up to its operands.
_CARD_RE = re.compile(
    r"^//(?!\*)[^\s=,'\"()/*]{0,26}[ \t]+(?:JOB|EXEC|DD|PROC|PEND|SET|IF|ELSE|ENDIF|INCLUDE|JCLLIB|OUTPUT|CNTL|ENDCNTL|XMIT|COMMAND|NOTIFY|SCHEDULE|EXPORT)"
    r"(?!\S)[ \t]*+", re.MULTILINE
)
_OPERANDS_LINE_RE = re.compile(r"^//(?!\*)", re.MULTILINE)
_DATA_RE = re.compile(r"\n(?!//)")
_APOSTROPHE_RE = re.compile(r"(?<!')'(?!')(?=[),\s]|\Z)")
_CLOSING_RE = re.compile(r"['\")]*(?:,\S*)?")
# How far behind the line of a card that is looked at by itself a value of that line is read.
_CARD_REACH = 600


class _Statements:
    """The cards of a text that open a statement of JCL, and what stands among the operands of each."""

    def __init__(self, text: str) -> None:
        self._text = text
        self.cards = list(_CARD_RE.finditer(text)) if "//" in text else []
        self.begins = [card.start() for card in self.cards]
        self._quotes = [at for at, char in enumerate(text) if char == "'"] if self.cards else []
        self._data = [line.start() for line in _DATA_RE.finditer(text)] if self.cards else []

    def end(self, low: int, key: int, at: int, end: int) -> int:
        """Where a value ends that stands among operands from `low` on: before the apostrophe or the bracket that was opened ahead of its key."""
        text = self._text
        if bisect.bisect_left(self._data, low) < bisect.bisect_left(self._data, key):
            return end
        if (bisect.bisect_left(self._quotes, key) - bisect.bisect_left(self._quotes, low)) % 2 == 0:
            close = text.find(")", at, end)
            return end if close < 0 or text[at] in "('\"" or "(" in text[at:close] else close
        if text[at] == "'":
            line = text.find("\n", at, end)
            line = end if line < 0 else line
            close = text.rfind("'", at + 1, line)
            return line if close < 0 else close
        closing = _APOSTROPHE_RE.search(text, at, end)
        return closing.start() if closing else end


# The values that a rule finds from one place on whose keys begin before a second one, read up to a third one: the start of the key,
# and both ends of the value.
_Values = Callable[[int, int, int], Iterator[tuple[int, int, int]]]


def _redacted(text: str, spans: list[tuple[int, int]], *, cards: bool = False) -> str:
    """Each of these parts redacted line by line; parts that touch are one."""
    out: list[str] = []
    done = 0
    for low, high in sorted(spans):
        if high <= done:
            continue
        value = _marks(text[max(low, done) : high], cards=cards)
        out += [text[done:low], value] if low >= done else [value.removeprefix(REDACTED)]
        done = high
    return "".join(out) + text[done:]


def _around_statements(text: str, values: _Values, *, operands: bool) -> list[tuple[int, int]]:
    """The parts that a rule hides, without what its values take of statements of JCL: each of these is looked at by itself, and, with
    `operands`, so are the rest of the operands that a key stands among."""
    jcl = _Statements(text)
    spans: list[tuple[int, int]] = []
    todo, seen = [(0, len(text), len(text))], {0}
    while todo:
        for key, at, end in values(*todo.pop()):
            before = bisect.bisect_right(jcl.begins, key)
            card = jcl.cards[before - 1] if before else None
            own = jcl.end(card.end(), key, at, end) if operands and card else end
            back = jcl.begins[bisect.bisect_left(jcl.begins, at) : bisect.bisect_left(jcl.begins, own)]
            low = max(at, card.end()) if card else at
            if own < end:
                back += [own, *(line.start() for line in _OPERANDS_LINE_RE.finditer(text, own + 1, end))]
            for start in back:
                line = text.find("\n", start)
                line = len(text) if line < 0 else line
                word = _CLOSING_RE.match(text, start)
                stop = word.end() if start == own < end and word else line
                if low < start:
                    spans.append((low, start))
                low = max(low, stop)
                if start not in seen:
                    seen.add(start)
                    todo.append((start, stop, min(stop + _CARD_REACH, len(text))))
            if low < end:
                spans.append((low, end))
    return spans


def _hide(text: str, values: _Values, *, statements: bool, operands: bool = True) -> str:
    if statements:
        return _redacted(text, _around_statements(text, values, operands=operands), cards=True)
    return _redacted(text, [(at, end) for _, at, end in values(0, len(text), len(text))])


def hide_values(
    rule: re.Pattern[str], text: str, keep: Callable[[re.Match[str]], bool] = lambda match: False, *, code: bool = False, statements: bool = False
) -> str:
    """The value of each match of `rule` redacted as `mask` does, but of those that `keep` names. With `statements`, nothing of a
    statement of JCL is part of a value: so the steps of a job stay what they are."""
    def values(pos: int, limit: int, far: int) -> Iterator[tuple[int, int, int]]:
        while (match := rule.search(text, pos, far)) and match.start() < limit:
            at = match.start() + sum(len(group) for group in match.groups() if group)
            pos = max(match.end(), match.start() + 1)
            if at == match.end() or (code and mask(match, code=code) == match.group()):
                continue
            if keep(match):
                pos = max(at, match.start() + 1)
                continue
            yield match.start(), at, match.end()

    return text if rule.search(text) is None else _hide(text, values, statements=statements)


_GOES_ON_RE = re.compile(rf"[-+]{CARD_END}")
_LIST_GOES_ON_RE = re.compile(rf"[-+,]{CARD_END}")
_JCL_CARD_RE = re.compile(r"//[ \t]+")
# How often a value may go on to the next card, and from which width a JCL card is full.
VALUE_CARDS = 5
_JCL_WIDTH = 71
# Operand form PASSWORD(x) and list form PASSWORD=(old,new), up to the first value.
_OPERAND_OPEN = (
    rf"(?<![A-Z0-9#$@])(?P<word>{_OPERAND_WORDS})"
    rf"(?:(?P<list>\s{{0,8}}=\s{{0,8}}(?:{MARK}\s*)?)\([ \t]*|(?:\s*|[ \t]{{0,40}}[-+]{CARD_END}\s*)\(\s*)"
)
_OPERAND_OPEN_RE = re.compile(rf"(?i){_OPERAND_OPEN}")
# Values on one line up to the closing bracket: bare, quoted, or with the doubled quotes of a
# quoted JCL PARM. A quote the line leaves open stops the run.
_VALUES_RE = re.compile(
    r"(?:[^'\")\n]|''(?=[^')\s])(?:[^'\n]|'(?!'))*''|'(?:[^'\n]|'')*'|\"[^\"\n]*\")*+"
)
_QUOTED_REST_RES = {"'": re.compile(r"(?:[^'\n]|'')*+'"), '"': re.compile(r"[^\"\n]*+\"")}


def _value_end(text: str, opened: re.Match[str], limit: int, *, code: bool = False) -> int:
    """Where the values of an operand end: at its closing bracket, or where the last card they
    may go on to ends. A cut before the bracket ends them at the end of the text. In a
    repository's text (`code`) the quote that closes a string around the operand ends them too."""
    pos = opened.end()
    card = text.rfind("\n", max(0, opened.start() - _JCL_WIDTH - 9), opened.start()) + 1
    quote = ""
    for left in range(VALUE_CARDS, -1, -1):
        if quote and (rest := _QUOTED_REST_RES[quote].match(text, pos, limit)):
            pos, quote = rest.end(), ""
        if not quote:
            values = _VALUES_RE.match(text, pos, limit)
            pos = values.end() if values else pos
            if pos >= limit or text[pos] == ")":
                return pos
            quote = text[pos].strip()
            if code and quote and not text[pos - 1].isspace() and pos > opened.end():
                before = _line_before(text, opened.start())
                if before.count(quote) % 2:  # it closes the string that holds the operand
                    return pos
        end = text.find("\n", pos, limit)
        if end < 0:
            return limit
        low = max(card, end - 100)
        if next_card := _JCL_CARD_RE.match(text, end + 1, limit):
            jcl = text.startswith("//", card) and end - card >= _JCL_WIDTH
            goes_on = opened["list"] is not None or jcl
        else:
            mark = _LIST_GOES_ON_RE if opened["list"] is not None else _GOES_ON_RE
            goes_on = mark.search(text, low, end + 1) is not None
        if not goes_on or not left:
            return end
        card = end + 1
        pos = next_card.end() if next_card else card
    return pos


def _marks(value: str, *, cards: bool = False) -> str:
    """One mark for each line of a value, behind the blanks or the // the line starts with, and with `cards` behind the sign of a
    comment or of the end of data."""
    _, *others = value.split("\n")
    kept = [re.match(r"(?://\*?|/\*)?[ \t]*" if cards else r"(?://)?[ \t]*", line) for line in others]
    return "\n".join(
        [REDACTED, *(k.group() + REDACTED if k and k.end() < len(line) else line
                     for k, line in zip(kept, others, strict=True))]
    )


# In a repository password(x) is mostly a call, so there the operand needs a statement that takes
# one: a RACF, ACF2, Top Secret, TSO or IDCAMS command, a JCL PARM or a CLIST PROC. A statement
# goes on over a line that ends in - or +, or in a comma (REXX), and to a JCL card that is blank
# up to column 16, as the rest of a quoted PARM is.
_COMMAND_STEP_RE = re.compile(
    rf"(?i){_OPERAND_OPEN}"
    r"|(?P<command>(?<![\w#$@.-])(?:"
    r"(?:ADDUSER|ADDU|AU|ALTUSER|ALU|LOGON|RACDCERT|RDEFINE|RDEF|RALTER|RALT|ALTER|SUBMIT)"
    r"[\"']?[ \t]{1,40}(?=[\w#$@&(\"'*])"
    r"|(?:DEFINE|DEF)[ \t]{1,40}(?:CLUSTER|CL|ALTERNATEINDEX|AIX|PATH|USERCATALOG|UCAT)\b"
    r"|(?:PASSWORD|PW|PHRASE)[ \t]{1,40}(?=(?:USER|PASSWORD|PW|PHRASE)\()"
    r"|TSS[ \t]{1,40}[A-Z]{2,12}(?=\()"
    r"|(?-i:CHANGE|INSERT)[ \t]{1,40}(?!INTO\b)(?=(?-i:[A-Z0-9#$@*]{1,8}[ \t]|(?:USING|LIKE)\())"
    r"|PARM(?:\.\w{1,8})?=|PROC[ \t]{1,40}\d{1,2}[ \t]))"
    rf"|[-+,]{CARD_END}|\n(?=// {{13,80}}\S)"
    r"|(?P<end>[;\n])"
)
# Without that statement in view: an upper-case operand on a line that starts with operands.
_OPERANDS_BEFORE_RE = re.compile(r"[ \t]*[\"']?[ \t]*(?:[A-Z]{2,16}\((?:[^()\n]{0,80}\)[ \t]{1,40})?){0,8}")
_OPERANDS_AFTER_RE = re.compile(r"\)?[ \t]*(?:[-+\"'A-Z]|$)", re.MULTILINE)
_LITERAL_RE = re.compile(
    r"'(?:[^'\n]|'')+'?(?:[ \t]+'(?:[^'\n]|'')+'?)?"
    r"|[^\s,:=;()\"']{2,}(?:[ \t]+[^\s,:=;()\"']{2,})?[ \t]*"
)
# Not a literal: nothing, a prompt, a CLIST or JCL symbol, a placeholder.
_SYMBOL_RE = re.compile(
    r"(?P<quote>['\"]?)(?:(?:&[\w#$@]{1,80}\.?){1,8}|<[^<>\n]{1,80}>|\{\w{0,80}\}|%s|%\w{1,80}%)?(?P=quote)"
    r"|\*"
)
# A text that starts inside a value: its cards up to the closing bracket. What tells it from code is
# the closing quote of a phrase, a bare value alone on its card, or what follows the bracket.
_INSIDE_VALUE_RE = re.compile(
    rf"(?:[^'\"()\n]{{0,100}}[-+]{CARD_END}){{0,{VALUE_CARDS}}}"
    r"(?:(?:[^'\"()\n]{0,100}[^'\"()\s]'{1,2}|[ \t]{0,80}(?:'[^'\n]{1,100}'|[A-Z0-9#$@]{1,8}))"
    r"(?=\)[ \t]{1,40}(?:[A-Z]{3}|[-+][ \t]{0,80}$))"
    r"|(?:[^'\"()\n]{0,100}[^'\"()\s]'|[ \t]{0,80}[A-Z0-9#$@]{4,8})(?=\)[ \t]{0,80}$)"
    r"|//[ \t]{1,80}[A-Z0-9#$@]{4,8}(?=\)))",
    re.MULTILINE,
)
_OPERAND_REACH = 600
# In brackets behind a password word and no password: the length or the register of an assembler operand, a symbol that is
# named for one itself, and a remark. Behind the last part of a data set name stands a member.
_NO_OPERAND_RE = re.compile(
    rf"(?i)\s*(?:R?\d{{1,2}}|\*-\*|&[\w#$@]*(?:PASS|PSW|PW)[\w#$@]*\.?|(?-i:(?=[a-z]+[ \t]+[a-z]+(?!\w)))(?:{_GOES_ON})\s(?:[^'\"\w]|(?<!\w)[A-Z]+(?!\w))*)\s*"
)
_IN_DATA_SET_RE = re.compile(r"\bDSN(?:AME)?='?[\w$#@&.-]*\.\Z")


def redact_operands(
    text: str, *, leading: bool = False, cut: bool = False, code: bool = False, statements: bool = False
) -> str:
    """Redact the password operands of z/OS commands and JCL, up to the closing bracket and over
    continued cards. The caller's key=value rules come after it, since they take a list for one
    value, and `redact_logons`, whose arguments these are, comes last."""
    first = 0
    opening = ""
    if code and leading and (inside := _INSIDE_VALUE_RE.match(text)):
        first = inside.end()
        opening = _marks("\n" + inside.group())[len(REDACTED) + 1 :]
    if not _OPERAND_OPEN_RE.search(text, first):
        return opening + text[first:]
    text = text[first:]
    steps = _COMMAND_STEP_RE if code else _OPERAND_OPEN_RE

    def values(pos: int, limit: int, far: int) -> Iterator[tuple[int, int, int]]:
        in_command = False
        while (step := steps.search(text, pos, far)) and step.start() < limit:
            pos = step.end()
            if code and not step["word"]:
                if step["command"] or step["end"]:
                    in_command = step["command"] is not None
                continue
            if _IN_DATA_SET_RE.search(_line_before(text, step.start())):
                continue
            if not code or _holds_a_literal(text, step, in_command=in_command, cut=cut):
                end = _value_end(text, step, far, code=code)
                if code or end - pos > SHORT or not _NO_OPERAND_RE.fullmatch(text, pos, end):
                    yield step.start(), pos, end
                    pos = end

    return opening + _hide(text, values, statements=statements, operands=False)


def _holds_a_literal(text: str, step: re.Match[str], *, in_command: bool, cut: bool) -> bool:
    """Whether an operand in a repository's text holds a literal in a place that takes one."""
    listed = step["list"] is not None
    if not (in_command and not listed):
        if not step["word"].isupper():
            return False
        before = _line_before(text, step.start())
        if not listed and _OPERANDS_BEFORE_RE.fullmatch(before) is None:
            return False
    end = _value_end(text, step, min(len(text), step.end() + _OPERAND_REACH), code=True)
    value = _GOES_ON_RE.sub(" ", text[step.end() : end]).strip()
    if _is_variable(text, step.start(), value, end):
        return False
    return (
        in_command
        or listed
        or (
            _LITERAL_RE.fullmatch(value) is not None
            and (_OPERANDS_AFTER_RE.match(text, end) is not None or (cut and end == len(text)))
        )
    )


def _line_before(text: str, at: int) -> str:
    low = max(0, at - _OPERAND_REACH)
    return text[max(low, text.rfind("\n", low, at) + 1) : at]


def _is_variable(text: str, at: int, value: str, end: int) -> bool:
    words = [value] if _VARIABLE_RE.fullmatch(value) else re.split(r"[\s,]+", value)
    if all(_SYMBOL_RE.fullmatch(word) or _VARIABLE_RE.fullmatch(word) for word in words):
        return True
    quote = value[:1]
    if quote not in ("'", '"') or value[1:2] in ("'", '"') or " " in value:
        return False
    # REXX: "PASSWORD("pw")" closes its string before the name of a variable and opens it after.
    after = text[end : end + _OPERAND_REACH].partition("\n")[0]
    return _line_before(text, at).count(quote) % 2 == 1 and after.count(quote) % 2 == 1


# The rules above that can run over a line end.
OVER_LINES = (_OPERAND_OPEN_RE, _NODE_ID_RE, _LOGON_COMMA_RE, _TSO_LOGON_RE, _QUOTE_PASS_RE, _USER_USING_RE, _COMMAND_RE)


def hidden_to(rule: re.Pattern[str], text: str, at: int) -> int:
    """Where what `rule` hides from `at` on ends, or 0 when it hides nothing there. A name is read from its start."""
    if rule in KEYS_OVER_LINES:
        low = max(0, at - _NAME_MAX)
        while at > low and (text[at - 1].isalnum() or text[at - 1] in ("_$#@-" if rule is FIELD_VALUE_RE else "_$#@-.")):
            at -= 1
    match = rule.match(text, at)
    if match and rule is _OPERAND_OPEN_RE:
        return _value_end(text, match, len(text))
    return match.end() if match else 0


# What a logon expects on its next line. "host": a host, then a user id. "user": a user id, or a
# host where that is not known; a password follows either. "secret": every line up to the next
# subcommand may be one.
_Expect = Literal["host", "user", "password", "secret"]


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

    def __init__(self, lines: list[str], start: int, end: int, *, code: bool) -> None:
        self._lines = lines
        self._code = code
        self._script = False  # inside a shell script's logon, where a variable is no secret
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
            self._embedded_logons(in_stream=in_stream, cut=cut)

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
                if self._code and logon == 1 and not _NAME_RE.fullmatch(self._words[n][0]):
                    return False  # no host or user id
            n += 1
        judged = range(n, min(len(self._at), n + _JUDGED_LINES))
        if any(self._words[i][-1].endswith(";") for i in judged):
            return False  # program source or SQL
        telling = sum(self._first(i) in _TELLING for i in judged)
        fitting = sum(map(self._fits, judged))
        if self._code and not input_dd:
            if not any(self._first(i) in _TRANSFER for i in judged):
                return False
        elif middle and telling:
            return True
        if (cut or middle) and judged.stop == len(self._at):
            # The subcommands may stand after the cut, which may also cut the last line short.
            whole_lines = judged[:-1] if cut and not self._code else judged
            if all(map(self._fits, whole_lines)):
                return len(judged) > 0 or (input_dd if self._code else in_stream)
        if input_dd and telling and 2 * fitting > len(judged):
            return True
        return 4 * fitting >= 3 * len(judged) and (telling >= 2 or (telling > 0 and len(judged) < 3))

    def _embedded_logons(self, *, in_stream: bool, cut: bool) -> None:
        """A logon inside other text (a here-document, a TSO FTP command): OPEN host, FTP host
        or USER, with an FTP subcommand (or the cut) within the lines a logon takes."""
        self._script = self._code and not in_stream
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
                (
                    cut
                    and near.stop == len(self._at)
                    and (not self._code or (n > 0 and self._first(n - 1) in ("FTP", "OPEN")))
                )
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
        line = self._lines[index]
        secrets = [word.group() for word in _WORD_RE.finditer(line)][keep:]
        if not (self._script and all(map(_VARIABLE_RE.fullmatch, secrets))):
            self._lines[index] = _keep_words(line, keep)


def names_a_card(text: str, key: int, at: int) -> bool:
    """Whether a word at `at` is no password behind the one at `key`, but the name or the operation of a statement of JCL."""
    line = text.rfind("\n", max(0, at - SHORT), at) + 1
    card = _CARD_RE.match(text, line)
    return card is not None and at < card.end() and (at == line or key == line + 2)


def _screen_netrc(lines: list[str], *, leading: bool, code: bool, statements: bool) -> None:
    """NETRC entries: the word after password or account, on the same line or the next."""
    inside, pending = leading, False
    for index, line in enumerate(lines):
        head = line.split(None, 3)[:3]
        if not head or (statements and line.startswith("//") and not line.startswith("//*")):
            continue
        first = head[0].lower()
        if inside and code and index == 0 and len(head) > 2 and first != "login":
            inside = False  # a sentence, not an entry whose start was cut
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
            numbered = word.start() == 72 and word.end() == 80 and word.group().isdigit()
            if pending and (numbered or word.group() in ("=", ":")):
                continue
            if pending:
                out.append(line[done : word.start()] + REDACTED)
                pending = value = False
                done = word.end()
                if word.group().startswith("("):  # a list of values
                    done = len(line)
                    break
            elif value:
                value = False
            else:
                key = word.group().lower()
                pending = key in ("password", "account")
                value = key in ("machine", "login")
        if out:
            lines[index] = "".join(out) + line[done:]


def _redact_command(command: re.Match[str], *, code: bool) -> str:
    """Passwords given to curl, the LDAP utilities and sshpass, over backslash continuations."""
    text = command.group()
    first: dict[re.Pattern[str], int] = {}
    for tool in _TOOL_RE.finditer(text):
        first.setdefault(_CURL_USER_RE if tool[1] else _SSHPASS_RE if tool[2] else _LDAP_PASSWORD_RE, tool.end())
    for pattern, at in reversed(first.items()):
        text = text[:at] + pattern.sub(partial(mask, code=code), text[at:])
    return text


def _screen_ftp_input(lines: list[str], *, leading: bool, cut: bool, code: bool) -> None:
    seen_step = ftp = False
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
            _Block(lines, start, index, code=code).screen(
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
            ftp = _FTP_PROGRAM_RE.search(run.group(1)) is not None
            seen_step, ddname = True, ""
        elif dd := _DD_RE.match(line):
            ddname = dd.group(1).upper().rpartition(".")[2] or ddname
            in_stream = dd.group(2) is not None
            unread = leading and not seen_step  # the EXEC statement stood before the text
            input_dd = in_stream and (
                ddname == "INPUT" or (unread and not code and ddname == "SYSIN")
            )
            if in_stream and (
                (ftp and ddname in _FTP_INPUT_DDS) or (unread and ddname in ("INPUT", ""))
            ):
                # The first line is a host or, when PARM names the host, a user id. PARM may be on
                # a continued card or in the call of a procedure, so what follows that line is
                # always hidden. An unnamed DD continues an input that may have begun a logon.
                first = "user" if dd.group(1) else "secret"
        elif not _STATEMENT_RE.match(line) and seen_step and not ddname:
            ftp = ftp or _FTP_PROGRAM_RE.search(line[2:].strip()) is not None


def redact_logons(
    text: str, *, leading: bool = False, cut: bool = False, code: bool = False, statements: bool = False
) -> str:
    """Redact the positional logon secrets in normalized z/OS text (line ends ``\n``).

    `leading`: the text starts inside a file, after a part that was not kept; `cut`: it ends
    before the file does. Near such an edge the lines that would show a logon may be missing,
    so a short run of logon-shaped lines is redacted there. `code`: the text is a repository's or
    a build log's, cut only at line ends, where shell, build files and prose share words with FTP
    input: a block no JCL names needs a transfer subcommand, and a variable is no secret."""
    lines = text.split("\n")
    _screen_ftp_input(lines, leading=leading, cut=cut, code=code)
    _screen_netrc(lines, leading=leading, code=code, statements=statements)
    text = _COMMAND_RE.sub(partial(_redact_command, code=code), "\n".join(lines))
    for pattern in (_NODE_ID_RE, _LOGON_COMMA_RE, _TSO_LOGON_RE, _QUOTE_PASS_RE, _URL_USER_RE):
        text = hide_values(pattern, text, code=code, statements=statements)
    if cut and not code:
        text = _URL_USER_CUT_RE.sub(mask, text)

    def no_connect(match: re.Match[str]) -> bool:
        """Redact only in a CONNECT statement, whose keyword may stand before a cut start."""
        before = match.string[max(0, match.start() - _CONNECT_REACH) : match.start()]
        statement = _STATEMENT_END_RE.split(before)[-1]
        return not (_CONNECT_RE.search(statement) or (leading and match.start() < _CONNECT_REACH and statement == before))

    return hide_values(_USER_USING_RE, text, no_connect, code=code, statements=statements)
