# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Normalize legacy chat/stream seams once; never own or close the shared client."""
from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from typing import Protocol, cast, runtime_checkable

from rosetta.agent import turn_record
from rosetta.agent.answer import (
    REASON_MALFORMED_FRAME,
    REASON_MISSING_FINISH,
    TruncatedStreamError,
    as_chat_result,
)
from rosetta.agent.core_ports import ModelDone, ModelEvent, ModelToken
from rosetta.ports import (
    ChatMessage,
    ChatResult,
    LLMClient,
    ModelCredential,
    TokenUsage,
    maybe_await,
)


@runtime_checkable
class StreamingClient(Protocol):
    def chat_stream(
        self, messages: list[ChatMessage], reasoning_effort: str | None = None,
        temperature: float | None = None,
    ) -> AsyncIterator[Mapping[str, object]]: ...


class ModelAdapter:
    def __init__(self, client: LLMClient, credential: ModelCredential | None = None) -> None:
        self._client = client
        # One request's: this adapter is made per request, the client is shared.
        self._credential = credential

    def _cap(self, max_tokens: int | None) -> dict[str, int]:
        """Forward the output cap only to clients that declare it."""
        if max_tokens is None or getattr(self._client, "supports_max_tokens", False) is not True:
            return {}
        return {"max_tokens": max_tokens}

    def _auth(self) -> dict[str, ModelCredential]:
        """The request's credential, as an argument of the call, to clients that declare it."""
        if self._credential is None or getattr(self._client, "supports_credential", False) is not True:
            return {}
        return {"credential": self._credential}

    async def chat(
        self, messages: list[ChatMessage], reasoning_effort: str | None = None,
        temperature: float | None = None, max_tokens: int | None = None,
    ) -> ChatResult:
        """One model call, recorded in the turn's record under the kind its site named
        (agent/turn_record.py) with the cap actually forwarded."""
        cap = self._cap(max_tokens)
        call = turn_record.model_call(stream=False, cap=cap.get("max_tokens"),
                                      effort=reasoning_effort)
        return await self._chat(call, messages, reasoning_effort, temperature, cap)

    async def _chat(
        self, call: turn_record.ModelCall | None, messages: list[ChatMessage],
        reasoning_effort: str | None, temperature: float | None, cap: dict[str, int],
    ) -> ChatResult:
        error: BaseException | None = None
        try:
            with turn_record.attempt_scope(call):
                result = as_chat_result(await maybe_await(self._client.chat(
                    messages, reasoning_effort=reasoning_effort, temperature=temperature,
                    **cap, **self._auth(),
                )))
            if call is not None:
                call.result(result.finish_reason, result.usage, result.ttft_ms)
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            if call is not None:
                call.end(error)

    def stream(
        self, messages: list[ChatMessage], reasoning_effort: str, temperature: float,
        max_tokens: int | None = None,
    ) -> AsyncGenerator[ModelEvent]:
        """The streamed call; its kind is the one named where the stream is created, and it
        is recorded from its first frame request to its last byte."""
        return self._stream(turn_record.current_kind(), messages, reasoning_effort, temperature,
                            max_tokens)

    async def _stream(
        self, call_kind: str | None, messages: list[ChatMessage], reasoning_effort: str,
        temperature: float, max_tokens: int | None,
    ) -> AsyncGenerator[ModelEvent]:
        cap = self._cap(max_tokens)
        client = self._client
        call = turn_record.model_call(stream=isinstance(client, StreamingClient),
                                      cap=cap.get("max_tokens"), effort=reasoning_effort,
                                      kind=call_kind)
        if not isinstance(client, StreamingClient):
            result = await self._chat(call, messages, reasoning_effort, temperature, cap)
            yield ModelToken(result.content, result.ttft_ms)
            yield ModelDone(result.finish_reason, result.usage, result.ttft_ms)
            return
        stream = client.chat_stream(
            messages, reasoning_effort=reasoning_effort, temperature=temperature, **cap,
            **self._auth(),
        )
        frames = stream.__aiter__()
        tokens = 0
        done = False
        error: BaseException | None = None
        try:
            while True:
                # The call a recovery POST marks (turn_record.note_fallback), around one frame
                # read only: never held across this generator's own yield.
                with turn_record.attempt_scope(call):
                    try:
                        item = await anext(frames)
                    except StopAsyncIteration:
                        break
                if done or not isinstance(item, Mapping) or "error" in item:
                    raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
                kind = item.get("type")
                ttft = item.get("ttft_ms")
                if ttft is not None and (not isinstance(ttft, int) or isinstance(ttft, bool)):
                    raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
                if kind == "token":
                    delta = item.get("delta")
                    if not isinstance(delta, str):
                        raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
                    if delta:
                        tokens += 1
                        yield ModelToken(delta, ttft)
                elif kind == "done":
                    finish = item.get("finish_reason")
                    if finish is None:
                        raise TruncatedStreamError(tokens, REASON_MISSING_FINISH)
                    if not isinstance(finish, str) or not finish:
                        raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
                    usage = item.get("usage", TokenUsage())
                    if not isinstance(usage, TokenUsage):
                        raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
                    done = True
                    if call is not None:
                        # The terminal frame is the stream's last byte.
                        call.result(finish, usage, ttft)
                    yield ModelDone(finish, usage, ttft)
                else:
                    raise TruncatedStreamError(tokens, REASON_MALFORMED_FRAME)
            if not done:
                raise TruncatedStreamError(tokens, REASON_MISSING_FINISH)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                # Close the held upstream response on cancellation, never the shared HTTP pool.
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await cast(Callable[[], Awaitable[None]], close)()
            finally:
                if call is not None:
                    call.end(error)
