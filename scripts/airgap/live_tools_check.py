"""Does this agent pod offer the live tools that TOOL_RESEARCH_TOOLS lists? Check g of prove.sh, on stdin in an agent pod.

The agent reads the lists of its sources once, when it starts. So the process that serves is asked, and not its settings:
a request for live tools without a stream is refused before any search, model or source is asked, in one word where the
process has tools and in another where it has none. Only then are the sources asked for their lists, by the rule of the
agent: that tells an agent that started too early from a source that is still away. It prints no address and no secret."""
import asyncio
import logging
import secrets
import sys

import httpx2

from rosetta.agent.served_models import other_model_settings
from rosetta.config import Settings, load_settings
from rosetta.goals.service import reading

AGENT = "http://localhost:8080"
WRONG = "nobody gets a live tool from this agent pod: "
LATE = ("its sources list all {count} tools now, but it read their lists when it started, before one of them answered. "
        'Restart the agent (oc -n "$NAMESPACE" rollout restart deploy/rag-agent), wait until it is Ready and run prove again')
AWAY = ("a source does not list its tools (the reason is in the line above, docs/agent.md#what-a-turn-is-offered says what it "
        "means). Correct that, restart the agent and run prove again")


async def problem(settings: Settings, agent: httpx2.AsyncClient) -> str:
    """Why the process at the other end of `agent` offers no listed tool; "" when it offers them."""
    listed = settings.tool_research_tool_names()
    models = {None: settings, **{name: own for name, (_, own) in other_model_settings(settings).items()}}
    model = next((name for name, own in models.items() if any(map(own.offers_tool, listed))), "")
    if model == "":
        return "no model may use a tool that TOOL_RESEARCH_TOOLS lists"
    body = {"messages": [{"role": "user", "content": "prove"}], "tool_research": True, **({"model_id": model} if model else {})}
    try:
        reply = await agent.post("/v1/chat", json=body, headers={
            "X-Zos-Pipe-Secret": (settings.tool_research_entry_secret or "").strip(), "X-Zos-Audit-Tag": secrets.token_hex(32)})
        said = reply.json()["code"]
    except (httpx2.HTTPError, ValueError, KeyError, TypeError) as error:
        return f"it could not be asked ({type(error).__name__})"
    if said == "tool_research_stream_only":
        return ""
    if said != "tool_research_disabled":
        return f"it gave an answer that this check does not know (HTTP {reply.status_code})"
    async with reading(settings, agent) as sources:
        return LATE.format(count=len(listed)) if sources.catalogue else AWAY


async def main() -> str:
    logging.getLogger("agent").addHandler(logging.StreamHandler(sys.stderr))  # its line about the lists, with the reason
    logging.getLogger("agent").setLevel(logging.INFO)
    async with httpx2.AsyncClient(base_url=AGENT, timeout=60) as agent:
        return await problem(load_settings(), agent)


if __name__ == "__main__" and (said := asyncio.run(main())):
    sys.exit(WRONG + said)
