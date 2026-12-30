"""The model of the goals: the one that answers in the chat, behind the same gateway, with the worker's own key (ADR-0029).

It calls the tools in the form that the gateway takes as `tools` and gives back as `tool_calls`, read as a stream; `_call_form` and
`_reply` alone know that form. Its messages go back as they came, its thinking among them. When the gateway cannot answer now (no
connection, 402, 429 or 5xx) or answers in another form, the call is made again after a wait, without an end; anything else a person must
correct.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any

import httpx2

from rosetta.coding_loop.answer import THINKING
from rosetta.config import Settings, bearer_auth_headers
from rosetta.goals import texts
from rosetta.goals.limits import ANSWER_TOKENS
from rosetta.goals.loop import CUTS, Message, Reply, Stop
from rosetta.logs import error_type, json_log
from rosetta.model_args import chat_request_body

log = logging.getLogger("goals")
WAITS_S = (5.0, 15.0, 60.0, 180.0, 600.0)  # the last one again and again
ASK_ASIDE = 10  # tries, over about an hour: then the server is asked something small, to see whether it answers at all
_LATER = {402, 408, 425, 429}
CHECK = {"type": "function", "function": {
    "name": "echo", "description": "Gives the word back.",
    "parameters": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]}}}


class NoTools(RuntimeError):
    """The model server gives no tool calls, or does not take them back."""


def status_of(fault: Exception) -> int | None:
    """The code with which the gateway answered, None where it gave none."""
    return fault.response.status_code if isinstance(fault, httpx2.HTTPStatusError) else None


def _refused(status: int | None) -> bool:
    """A person must correct something first. All else may pass by itself."""
    return status is not None and status < 500 and status not in _LATER


def not_ready(fault: Exception) -> str:
    """Why no task can begin after a check that failed, with `{at}` for the time since when."""
    status = status_of(fault)
    if isinstance(fault, NoTools):
        return texts.NOT_READY.format(at="{at}", does=texts.NO_TOOLS)
    if _refused(status):
        return texts.NOT_READY.format(at="{at}", does=texts.REFUSES.get(status, texts.REFUSES[None]).format(code=status))
    return texts.MODEL_SILENT


def _call_form(tools: Sequence[Message], may_call: bool) -> dict[str, Any]:
    # The tools stay in the request when none may be called, so that the beginning of every request stays the same.
    return {"tools": list(tools), "tool_choice": "auto" if may_call else "none"} if tools else {}


async def _reply(chunks: AsyncIterator[Mapping[str, Any]]) -> Reply:
    content: list[str] = []
    thinking: dict[str, list[str]] = {}
    calls: dict[int, dict[str, Any]] = {}
    usage: Mapping[str, Any] = {}
    finish = ""
    async for chunk in chunks:
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or ():
            delta = choice.get("delta") or {}
            content.append(delta.get("content") or "")
            for key in THINKING:
                if isinstance(delta.get(key), str):
                    thinking.setdefault(key, []).append(delta[key])
            for part in delta.get("tool_calls") or ():
                call = calls.setdefault(part.get("index", len(calls)), {"name": "", "arguments": ""})
                function = part.get("function") or {}
                call["name"] = call["name"] or "" + (function.get("name") or "")  # as below a TypeError where it is no text
                call["arguments"] += function.get("arguments") or ""
            finish = choice.get("finish_reason") or finish
    if not finish:
        raise EOFError
    message: Message = {"content": "".join(content), **{key: "".join(parts) for key, parts in thinking.items() if any(parts)}}
    if calls:
        message["tool_calls"] = [{"id": f"call_{at}", "type": "function", "function": call} for at, call in sorted(calls.items())]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    return Reply(message, finish if finish in CUTS else "", usage.get("prompt_tokens") or 0, cached if isinstance(cached, int) else None, usage.get("completion_tokens") or 0)


class GoalModel:
    def __init__(self, settings: Settings, client: httpx2.AsyncClient, sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        """`ValueError` for settings that name no model or no key."""
        if not (settings.llm_base_url and settings.llm_api_key and settings.llm_model_reasoning):
            raise ValueError("LLM_BASE_URL, LLM_MODEL_REASONING and LLM_API_KEY must be set for goals")
        self._settings, self._client, self._sleep = settings, client, sleep
        self._url = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
        self._name, self._args = settings.llm_model_reasoning, settings.model_request_args()
        self.called = settings.llm_model_id or settings.llm_model_reasoning, (
            settings.llm_reasoning_effort_complex if settings.llm_effort_transport != "none" else "")  # for its user; no effort where none is sent
        self.silent_since: float | None = None  # when the gateway stopped to answer
        self._answer = min(ANSWER_TOKENS + settings.llm_thinking_reserve_tokens_complex, (settings.llm_goal_window_tokens or settings.llm_max_model_len) * 3 // 20)

    async def once(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool, most: int = 0) -> Reply:
        settings = self._settings
        body = chat_request_body(self._name, [dict(one) for one in messages], settings.llm_reasoning_effort_complex, settings.llm_temperature,
                                 stream=True, max_tokens=min(self._answer, most or self._answer), args=self._args) | _call_form(tools, may_call)

        async def chunks(reply: httpx2.Response) -> AsyncIterator[Mapping[str, Any]]:
            heard = time.monotonic()
            async for line in reply.aiter_lines():
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    return
                if data != line.strip():  # else a comment, or another field of the event
                    heard = time.monotonic()
                    yield json.loads(data)
                elif time.monotonic() - heard > settings.answer_timeout_s:
                    raise EOFError  # comments alone keep a connection open for ever, and are no answer

        async with self._client.stream(
                "POST", self._url, json=body, headers=bearer_auth_headers(settings.llm_api_key),
                timeout=httpx2.Timeout(settings.answer_timeout_s, connect=15.0)) as reply:
            reply.raise_for_status()
            try:
                return await _reply(chunks(reply))
            except (AttributeError, TypeError) as fault:
                raise ValueError("a part of the answer has another form") from fault

    async def ask(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool, most: int = 0) -> Reply:
        """The answer, in at most so many tokens where `most` names them, however long the gateway cannot give one; `Stop` when a person must act
        first."""
        tries = 0
        while True:
            try:
                reply = await self.once(messages, tools, may_call, most)
                self.silent_since = None
                return reply
            except httpx2.HTTPStatusError as fault:
                code = status_of(fault)
                if _refused(code):
                    raise Stop("model", texts.MODEL_REFUSED.format(code=code)) from None
                why = f"status {code}"
            except (httpx2.HTTPError, EOFError, ValueError) as fault:
                why = error_type(fault)
            self.silent_since = self.silent_since or time.time()
            wait = WAITS_S[min(tries, len(WAITS_S) - 1)]
            tries += 1
            if tries % ASK_ASIDE == 0 and await self._answers():
                self.silent_since = None
                raise Stop("model", texts.NOT_THIS_ONE.format(n=tries))
            log.warning(json_log("goals", "model_waits", why=why, wait_s=wait))
            await self._sleep(wait)

    async def _answers(self) -> bool:
        """Whether the server answers something small, so that its silence lies in one conversation."""
        try:
            await self.check()
        except httpx2.HTTPError, EOFError, ValueError, NoTools:
            return False
        return True

    async def check(self) -> None:
        """One call of a tool and its result, there and back. `NoTools` when the gateway does not carry both."""
        asked: list[Message] = [{"role": "user", "content": "Call the tool echo with the word ok."}]
        reply = await self.once(asked, [CHECK], True)
        try:
            call, = reply.message["tool_calls"]
            json.loads(call["function"]["arguments"])["word"]
        except (KeyError, ValueError, TypeError):
            raise NoTools from None
        answer = {"role": "tool", "tool_call_id": call["id"], "content": "ok"}
        try:
            await self.once([*asked, {"role": "assistant", **reply.message}, answer], [CHECK], True)
        except httpx2.HTTPStatusError as fault:
            if _refused(status_of(fault)):
                raise NoTools from None
            raise
