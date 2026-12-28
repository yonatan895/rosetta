# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The served reasoning models: a closed catalogue, fixed at start (docs/agent.md#served-models).

One agent process serves every model of the operator's models file. The first is the process's own
Settings, as with one model; LLM_MODELS carries the others, and each gets its own complete
Settings, client, token counter, digest and slots here. A request names a model by its id in that
file and never by a gateway name or an address.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import httpx2

from rosetta import levels
from rosetta.agent.admission import AdmissionController
from rosetta.config import Settings, bearer_auth_headers
from rosetta.levels import Level, Menu
from rosetta.logs import error_type, json_log
from rosetta.ports import LLMClient, Tokenizer

log = logging.getLogger("agent.served_models")

MODEL_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

# What the endpoint's model list says of one model. A report, never a gate: a gateway may hide a
# model it serves, and a list that cannot be read says nothing.
AVAILABLE, NOT_LISTED, SMALLER_WINDOW, UNKNOWN = "available", "not_listed", "smaller_window", "unknown"
DISCOVERY_INTERVAL_S = 60.0
DISCOVERY_TIMEOUT_S = 10.0

# With fewer tokens than this for its prompt no question can be asked: the instructions of the shortest
# prompt alone are longer, at six characters a token. Restated by scripts/airgap/model_config.py.
ANSWER_ROOM_LEAST = 400


@dataclass(frozen=True)
class ServedModel:
    """One model of the catalogue after the first, with nothing of another model in it."""

    id: str
    label: str
    settings: Settings
    llm: LLMClient
    tokenizer: Tokenizer
    settings_digest: str
    admission: AdmissionController


def other_model_settings(base: Settings) -> dict[str, tuple[str, Settings]]:
    """Each model of LLM_MODELS, id to (label, Settings), in the file's order.

    `keys` names every key a model may set. A key the model leaves out gets its default, not the
    first model's value; every other setting is the process's. Settings checks each model by its
    own rules, so a combination it refuses for one model is refused for any."""
    if not base.llm_models:
        return {}
    try:
        document = json.loads(base.llm_models)
        names = {str(key): str(key).lower() for key in document["keys"]}
        entries = [(str(item["id"]), str(item["label"]), dict(item["settings"])) for item in document["models"]]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("LLM_MODELS is not the list the deployment renders") from None
    fields = Settings.model_fields
    known = {*names} >= {key for _, _, chosen in entries for key in chosen} and {*names.values()} <= {*fields}
    ids = [name for name, _, _ in entries]
    if (not known or not base.llm_model_id or len({base.llm_model_id, *ids}) != len(ids) + 1
            or any(MODEL_ID.fullmatch(name) is None for name in ids)):
        raise RuntimeError("LLM_MODELS is not the list the deployment renders")
    shared = base.model_dump(exclude={"llm_models", *names.values()})
    return {
        name: (label, Settings(**{
            **shared, "llm_models": "", "llm_model_id": name,
            **{setting: chosen[key] if key in chosen else fields[setting].get_default(call_default_factory=True)
               for key, setting in names.items()},
        }))
        for name, label, chosen in entries
    }


def configured_levels(base: Settings, others: Collection[str]) -> Mapping[str, Level]:
    """What the answer levels mean here: LLM_LEVELS by the rule validate and deploy checked it with,
    the defaults without one. `others` are the ids of the served models after the first."""
    if not base.llm_levels:
        return levels.DEFAULTS
    try:
        return levels.read(json.loads(base.llm_levels), [base.llm_model_id, *others])
    except ValueError:
        raise RuntimeError("LLM_LEVELS is not the block the deployment renders") from None


def configured_menu(base: Settings, others: Collection[str]) -> Menu:
    """The models a request may name together with a level, each with what that level means for it: LLM_MENU
    by the rule of the models file's `menu` block; empty without one."""
    if not base.llm_menu:
        return {}
    try:
        block = {item["id"]: {name: {field: own[field] for field in ("effort", "plan_steps") if field in own}
                              for name, own in item["levels"].items()} for item in json.loads(base.llm_menu)}
        return levels.read_menu(block, [base.llm_model_id, *others], levels.DEFAULTS)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("LLM_MENU is not the list the deployment renders") from None


def require_answer_window(models: Sequence[Settings]) -> None:
    """Refuses to start on a reasoning model whose window its reserves fill, where every question
    would be refused; a window that fails one kind of question only is logged. Restated by
    scripts/airgap/model_config.py (require_answer_window)."""
    for item in models:
        if not item.llm_model_reasoning:
            continue
        left = item.llm_max_model_len - item.llm_reserved_output_tokens - item.llm_token_safety_margin
        simple = left - item.llm_thinking_reserve_tokens_simple
        complex_ = left - item.llm_thinking_reserve_tokens_complex
        if max(simple, complex_) < ANSWER_ROOM_LEAST:
            raise RuntimeError(
                f"{f'model {item.llm_model_id}: ' if item.llm_model_id else ''}LLM_MAX_MODEL_LEN is "
                f"{item.llm_max_model_len}, and the reserves leave no room in it for a question, whose "
                f"instructions take at least {ANSWER_ROOM_LEAST} tokens: "
                f"LLM_RESERVED_OUTPUT_TOKENS {item.llm_reserved_output_tokens}, "
                f"LLM_THINKING_RESERVE_TOKENS_SIMPLE {item.llm_thinking_reserve_tokens_simple}, "
                f"LLM_THINKING_RESERVE_TOKENS_COMPLEX {item.llm_thinking_reserve_tokens_complex} and a margin of "
                f"{item.llm_token_safety_margin}. Set LLM_MAX_MODEL_LEN to the window the model is served "
                "with, or lower the reserves")
        if min(simple, complex_) < ANSWER_ROOM_LEAST:
            log.warning(json_log("lifespan", "answer_window", model_id=item.llm_model_id,
                                 room_simple=simple, room_complex=complex_))


def listed_state(document: object, model: str, window: int) -> str:
    """What a /models document says of one model, by the rule of scripts/airgap/served_window.py:
    only max_model_len, which a vLLM server reports about itself, says that a window is smaller."""
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, list):
        return UNKNOWN
    cards = [item for item in data if isinstance(item, dict) and item.get("id") == model]
    if not cards:
        return NOT_LISTED
    served = [item.get("max_model_len") for item in cards]
    return SMALLER_WINDOW if any(type(size) is int and 0 < size < window for size in served) else AVAILABLE


class ModelDiscovery:
    """The endpoint's model list, asked again and again beside the requests and never by one."""

    def __init__(self, http: httpx2.AsyncClient, models: Sequence[Settings]) -> None:
        self._http = http
        self._models = tuple(models)
        self.states: Mapping[str, str] = {item.llm_model_id: UNKNOWN for item in self._models}
        self._failed = False

    async def refresh(self) -> None:
        # One endpoint and one key serve every model of the file.
        base = self._models[0]
        document: object = None
        try:
            async with asyncio.timeout(DISCOVERY_TIMEOUT_S):
                response = await self._http.get(
                    f"{(base.llm_base_url or '').rstrip('/')}/models",
                    headers=bearer_auth_headers(base.llm_api_key), timeout=DISCOVERY_TIMEOUT_S,
                )
            response.raise_for_status()
            document = response.json()
            self._failed = False
        except Exception as exc:  # noqa: BLE001 — a report; the endpoint's state stays unknown
            if not self._failed:  # once, not every minute
                log.warning(json_log("models", "model_list", error=error_type(exc)))
            self._failed = True
        states = {item.llm_model_id: listed_state(document, item.llm_model_reasoning or "", item.llm_max_model_len)
                  for item in self._models}
        if states != self.states:
            log.info(json_log("models", "model_list", **{f"model_{name}": state for name, state in states.items()}))
        self.states = states

    async def run(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(DISCOVERY_INTERVAL_S)
