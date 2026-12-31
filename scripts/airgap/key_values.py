"""The operator's keys as their rows read them (key_table.py): the one reading for the checks (model_config.py,
config_tool.py) and for the chart's values (map_values.py).

`Keys(values)[name]` is a key's value in its row's type or form (key_forms.py), the row's default while the key
is unset, or the key's one refusal. `block` puts the values at their rows' places in the chart. What no single
row says is a rule: a small function that takes the keys and yields the text of each thing it refuses.
`refusals` runs checks and keeps every text, so that the operator sees all errors at once."""

from __future__ import annotations

import functools
import os
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

try:
    from scripts.airgap import key_forms, tunables
    from scripts.airgap.key_table import OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME, OperatorKey
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import key_forms  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]
    from key_table import (  # type: ignore[no-redef]
        OPERATOR_KEYS,
        OPERATOR_KEYS_BY_NAME,
        OperatorKey,
    )

# A check takes the operator's keys as they were written and raises ValueError with what it refuses.
Check = Callable[[Mapping[str, str]], Any]

# Where the chart, or the pod, has the default itself: a key of these places is written only when it is set.
ONLY_WHEN_SET = ("models.reasoning.", "models.embedding.maxInputChars", "request", "openobserve.", "siteEval.",
                 "ingest.embed", "ingest.qdrantIngest", "zosRead.ftp.datasetForm", "zosRead.ftp.memberForm",
                 "toolResearch.pipeSecret.", "toolResearch.auditKey.secretName", "toolResearch.splunk.", "toolResearch.gitlab.")

# The parts of the chart with a switch. While all its switches are off, a part writes nothing and its files are not read.
SWITCHES = {"feedback.": ("FEEDBACK_ENABLED",), "openwebui.": ("OPENWEBUI_ENABLED",),
            "teamTools.splunk.": ("SPLUNK_GATEWAY_ENABLED",), "teamTools.gitlab.": ("GITLAB_GATEWAY_ENABLED",),
            "zosRead.": ("ZOS_READ_ENABLED",), "decompiler.": ("DECOMPILER_ENABLED",), "toolResearch.": ("TOOL_RESEARCH_ENABLED",),
            "siteTools.": ("SITE_TOOLS_ENABLED",)}
# What only an entry of a systems file has (systems_file.py): the form of each field, and its text while it is unset.
FIELDS = {"zosmf.host": ("z/OS host", ""), "zosmf.host_ip": ("IPv4", ""), "zosmf.port": ("port", "443"),
          "zosmf.code_page": ("code page", ""), "zosmf.ca_file": ("certificates", "")}


class Keys:
    """The operator's keys by name; `raw` holds them as they were written."""

    def __init__(self, raw: Mapping[str, str]) -> None:
        self.raw = raw

    def given(self, name: str) -> bool:
        return self.raw.get(name, "") != ""

    def __getitem__(self, name: str) -> Any:
        raw = self.raw.get(name, "")
        if name in tunables.BY_NAME:
            return tunables.BY_NAME[name].parse(raw, self.raw) if raw else tunables.BY_NAME[name].default
        if name in FIELDS:
            form, unset = FIELDS[name]
            return key_forms.READERS[form](name, raw or unset)
        row = OPERATOR_KEYS_BY_NAME[name]
        if row.form:
            return key_forms.READERS[row.form](name, raw or ("" if row.default is None else tunables.shown(row.default)))
        return key_forms.READERS[row.key_type](name, raw) if raw else row.default

    def readable(self, *names: str) -> Iterator[str]:
        """The keys among `names` that are not refused themselves: for a rule that judges each alone."""
        return (name for name in names if not refusals(self.raw, own(name)))

    def missing(self, *names: str) -> list[str]:
        """The keys among `names` that hold nothing. One that is refused itself is not missing."""
        return [name for name in self.readable(*names) if not self[name]]

    def off(self) -> tuple[str, ...]:
        """The parts of the chart that are switched off; a refused switch is none that is on."""
        return tuple(place for place, switches in SWITCHES.items() if not any(self[name] for name in self.readable(*switches)))


def refusals(values: Mapping[str, str], *checks: Check) -> list[str]:
    """Every text of `checks`, none twice."""
    said: dict[str, None] = {}
    for check in checks:
        try:
            check(values)
        except ValueError as exc:
            said.update(dict.fromkeys(tunables.texts_of(exc)))
    return list(said)


def require(values: Mapping[str, str], *checks: Check) -> None:
    said = refusals(values, *checks)
    if said:
        raise tunables.Refusals(said)


def rule(texts: Callable[[Keys], Iterable[str]]) -> Check:
    """The check of a rule. A key that is refused itself ends the rule that reads it, with the key's own text."""

    @functools.wraps(texts)
    def check(values: Mapping[str, str]) -> None:
        said: list[str] = []
        try:
            for text in texts(Keys(values)):
                said.append(text)  # noqa: PERF402 - the texts before a refused key count too
        except ValueError as exc:
            said.extend(tunables.texts_of(exc))
        if said:
            raise tunables.Refusals(said)

    return check


def own(*names: str) -> Check:
    """The check that each of these keys is unset or what its row says."""

    @rule
    def check(keys: Keys) -> Iterator[str]:
        for name in names:
            try:
                keys[name]
            except ValueError as exc:
                yield from tunables.texts_of(exc)

    return check


def rows_at(*places: str) -> Iterator[OperatorKey]:
    """The rows at these places of the chart, each a whole path or its beginning."""
    return (row for row in OPERATOR_KEYS if row.helm_path and row.helm_path.startswith(places))


def names_at(*places: str) -> tuple[str, ...]:
    return tuple(row.name for row in rows_at(*places))


def own_at(*places: str) -> Check:
    """`own` for the keys at these places. A file is read only while its part of the chart is on."""

    @rule
    def check(keys: Keys) -> Iterable[str]:
        off = keys.off()
        return refusals(keys.raw, own(*(row.name for row in rows_at(*places) if not (
            row.form in key_forms.FILES and (row.helm_path or "").startswith(off)))))

    return check


def block(values: Mapping[str, str], *places: str, without: tuple[str, ...] = ()) -> dict[str, Any]:
    """The chart's values at these places, as the rows say, but nothing of a part that is off. A value of None is none."""
    keys = Keys(values)
    without += keys.off()
    result: dict[str, Any] = {}
    for row in rows_at(*places):
        path = row.helm_path or ""
        if path.startswith(without) or path.startswith(ONLY_WHEN_SET) and not keys.given(row.name):
            continue
        value = keys[row.name]
        if value is not None:
            *parents, field = path.split(".")
            functools.reduce(lambda held, name: held.setdefault(name, {}), parents, result)[field] = value
    return result
