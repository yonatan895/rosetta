"""The model of the loop: the one that answers in the chat, behind the same gateway, with a key of the loop's own (ADR-0028).

The settings are the agent's, by their names, so a deployment says them once. Whatever goes wrong is an exception, which the loop takes as
an answer that did not come. No text of a prompt, an answer or the gateway is in one.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx2

from rosetta.coding_loop.answer import CUTS, block_of, thought_of
from rosetta.coding_loop.prompt import Prompt
from rosetta.config import Settings, bearer_auth_headers, new_http_client
from rosetta.model_args import chat_request_body

PROGRAM_TOKENS = 16_000  # about 1,500 lines of REXX, besides what the model needs to think
CALL_S = 600.0  # one call; a silence within it is bounded as in the chat
_CONNECT_S = 15.0


class GatewayModel:
    def __init__(self, settings: Settings) -> None:
        """`ValueError` for settings that name no model or no key."""
        if not (settings.llm_base_url and settings.llm_api_key and settings.llm_model_reasoning):
            raise ValueError("LLM_BASE_URL, LLM_MODEL_REASONING and LLM_API_KEY must be set where programs are written")
        self._settings, self.url = settings, f"{settings.llm_base_url.rstrip('/')}/chat/completions"
        self._name = settings.llm_model_reasoning
        self._args = settings.model_request_args()
        self._client = new_http_client(settings.answer_timeout_s, settings.http_connect_retries)

    def body(self, prompt: Prompt) -> dict[str, Any]:
        """The model is asked with the arguments with which it answers in the chat."""
        settings = self._settings
        return chat_request_body(
            self._name, [{"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user}],
            settings.llm_reasoning_effort_complex, settings.llm_temperature, stream=True, args=self._args,
            max_tokens=min(PROGRAM_TOKENS + settings.llm_thinking_reserve_tokens_complex, settings.llm_max_model_len // 2))

    def __call__(self, prompt: Prompt, within_s: float) -> str:
        """Read as a stream: a gateway ends a call that says nothing for long, and stops the model when the caller goes away. `Cut` for an
        answer that the server cut before its program was whole."""
        ends = time.monotonic() + min(within_s, CALL_S)
        parts: list[str] = []
        thought: list[str] = []
        ended = ""
        with self._client.stream(
                "POST", self.url, json=self.body(prompt), headers=bearer_auth_headers(self._settings.llm_api_key),
                timeout=httpx2.Timeout(min(within_s, self._settings.answer_timeout_s), connect=min(within_s, _CONNECT_S))) as reply:
            reply.raise_for_status()
            for line in reply.iter_lines():
                if time.monotonic() > ends:
                    raise TimeoutError
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    break
                if data == line.strip():  # a comment, or another field of the event
                    continue
                for choice in json.loads(data).get("choices") or ():
                    delta = choice.get("delta") or {}
                    parts.append(delta.get("content") or "")
                    thought.append(thought_of(delta))
                    ended = choice.get("finish_reason") or ended
        if not ended:
            raise EOFError("the answer came to no end")
        answer = "".join(parts)
        if ended in CUTS:
            # The end of a long thinking, in at most a quarter of the window: the request and the next answer need the rest.
            block_of(answer, ended=ended, thought="".join(thought)[-self._settings.llm_max_model_len * 5 // 8:])
        return answer
