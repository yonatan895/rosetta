# The chart appends this file to docs_pipe.py while the operator names the authors of site tools (docs/adr/0036-site-tools.md, "Try"),
# so every other name here is docs_pipe.py's. Without authors it is in no ConfigMap.
#
# An author's program sends a draft of a tool with the author's own API key. From a key this Pipe takes nothing but "/try <draft>", for
# eight hours after the key was made; a browser's request goes the ordinary way with its bytes untouched. Whether a request came with a
# key, and when that was made, only Open WebUI knows (docs/adr/0007-open-webui-docs-front-end.md V2, the recorded exception): when a
# release of it does not say so any more, there is no draft and nothing else changes.

# ruff: noqa: TC004
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # for the checkers alone, which read this file by itself
    from charts.rosetta.files.openwebui.docs_pipe import (
        ZOS_AUDIT_HEADER,
        Any,
        AsyncIterator,
        Emitter,
        Pipe,
        _agent_client,
        _audit_headers,
        _group_headers,
        _tool_research_headers,
        httpx,
        json,
        time,
    )

DRAFT_PATH = "/v1/site-draft"
DRAFT_COMMAND = "/try "
DRAFT_KEY_S = 8 * 3600
DRAFT_REPLY_MAX_BYTES = 8 * 1024 * 1024
DRAFT_TOLD = {
    # this Pipe's own
    "only_drafts": "An API key can send a draft of a site tool here and nothing else.",
    "key_too_old": "Drafts are taken for 8 hours after the API key was made. Make a new key in Open WebUI under Settings, Account.",
    "not_known_to_be_a_key": "No draft was tried: this Open WebUI does not say whether a request came with an API key or when the key was "
                             "made. Tell the operators.",
    # the agent's
    "no_author": "Drafts are for the groups that the operator names as authors of site tools. If you were added to one, sign in again.",
    "draft_running": "A draft of yours is running. Wait for its answer.",
    "too_many_drafts": "You sent 30 drafts within an hour. Wait.",
    "invalid_request": "The draft could not be read. Send it with the try command of this release.",
    "draft_not_tried": "The draft was not tried: the service is busy or gives no answer. Try again.",
}


def _draft_told(code: object) -> str:
    code = code if isinstance(code, str) and code in DRAFT_TOLD else "draft_not_tried"
    return json.dumps({"code": code, "told": DRAFT_TOLD[code]})


async def _keys_made(user: object) -> list[object]:
    """When the user's API key was made, by Open WebUI's own table; raises when that table is another one."""
    from open_webui.internal.db import get_async_db_context  # type: ignore[import-not-found]
    from open_webui.models.users import ApiKey  # type: ignore[import-not-found]
    from sqlalchemy import select  # type: ignore[import-not-found]

    async with get_async_db_context() as db:
        return list((await db.execute(select(ApiKey.created_at).where(ApiKey.user_id == user["id"]))).scalars().all())  # type: ignore[index]


def _last_text(body: dict[str, Any]) -> str:
    messages = body.get("messages")
    last = messages[-1] if isinstance(messages, list) and messages else None
    text = last.get("content") if isinstance(last, dict) else None
    return text if isinstance(text, str) else ""


async def _draft_refused(how: object, text: str, user: object) -> str | None:
    """Why this request is no draft that may be sent, None for one that may. Whatever is not surely a key of the last hours is refused."""
    if how != "api_key":
        return "not_known_to_be_a_key"
    if not text.startswith(DRAFT_COMMAND):
        return "only_drafts"
    try:
        made = await _keys_made(user)
    except Exception:  # noqa: BLE001 - Open WebUI's database or a changed interface: no draft
        return "not_known_to_be_a_key"
    if len(made) != 1 or type(made[0]) is not int:
        return "not_known_to_be_a_key"
    return None if 0 <= time.time() - made[0] < DRAFT_KEY_S else "key_too_old"


_DocsPipe = Pipe


class Pipe(_DocsPipe):  # type: ignore[no-redef]
    async def pipe(
        self,
        body: dict[str, Any],
        __user__: dict[str, Any] | None = None,
        __event_emitter__: Emitter | None = None,
        __task__: str | None = None,
        __metadata__: dict[str, Any] | None = None,
        __request__: Any = None,
    ) -> str | AsyncIterator[dict[str, Any]]:
        how = getattr(getattr(__request__, "state", None), "auth_type", None)
        text = _last_text(body)
        if how == "jwt" or (how != "api_key" and not text.startswith(DRAFT_COMMAND)):
            return await super().pipe(body, __user__, __event_emitter__, __task__, __metadata__)
        refused = await _draft_refused(how, text, __user__)
        return _draft_told(refused) if refused else await self._draft(text[len(DRAFT_COMMAND):], __user__)

    async def _draft(self, draft: str, user: object) -> str:
        """The agent's answer to one draft, as it stands. The agent checks the signed groups; no model key goes with it."""
        audit = _audit_headers(user)
        headers = None if audit is None else _tool_research_headers(user, audit)
        if headers is None:
            return _draft_told("draft_not_tried")
        timeout = httpx.Timeout(self.valves.TIMEOUT_S, connect=min(10.0, self.valves.TIMEOUT_S))
        raw = b""
        try:
            async with _agent_client(self.valves.AGENT_URL, timeout, self._transport) as client:
                call = client.build_request("POST", DRAFT_PATH, json={"draft": draft}, headers=headers)
                call.headers.update(await _group_headers(user, DRAFT_PATH, headers[ZOS_AUDIT_HEADER], call.content))
                response = await client.send(call, stream=True)
                try:
                    async for chunk in response.aiter_bytes():
                        raw += chunk
                        if len(raw) > DRAFT_REPLY_MAX_BYTES:
                            return _draft_told("draft_not_tried")
                finally:
                    await response.aclose()
            answer = json.loads(raw)
        except (httpx.HTTPError, ValueError, RecursionError):
            return _draft_told("draft_not_tried")
        if response.status_code != 200 or not isinstance(answer, dict):
            return _draft_told(answer.get("code") if isinstance(answer, dict) else None)
        return json.dumps(answer, ensure_ascii=False)
