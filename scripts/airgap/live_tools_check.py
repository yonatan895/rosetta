"""Does this agent pod offer the live tools that TOOL_RESEARCH_TOOLS lists? Check g of prove.sh, on stdin in an agent pod.

The process that serves is asked, and not its settings: `/healthz` says how many of the listed tools it offers and which
sources have given no list yet. The worker of the goals has a list of its own and is asked the same where it is on. A source that is late is waited for. It asks
no source itself, and prints no address and no secret."""
import json
import sys
import time
import urllib.request
from collections.abc import Mapping
from typing import Any

from rosetta.agent.investigation_texts import SOURCE_NAMES
from rosetta.agent.served_models import other_model_settings
from rosetta.config import Settings, load_settings

AGENT = "http://localhost:8080"
# How long a source may be late: longer than the longest pause before it is asked again (live_reads.LONGEST_PAUSE_S), and the pause in between.
WAIT_S, PAUSE_S = 90.0, 5.0
LATE = ("{who} offers {tools} of {listed} live tools, because these sources have given no list of their tools yet: {sources}. They are asked "
        "again at least once a minute, and this check waited for them; nothing needs a restart. "
        "A line tool_research_... in the log of {pod} has the reason. Run prove again when that source answers")
WRONG = ("{who} offers no live tool: {reason} (docs/agent.md#what-a-turn-is-offered says what that means). Correct that, restart "
         "{pod} and run prove again")


def problem(who: str, pod: str, health: Mapping[str, Any]) -> str:
    """Why the process with this `/healthz` does not offer every listed tool; "" when it does."""
    found = health.get("live_tools")
    if not found:
        return f"{who} does not say which live tools it offers"
    if found["tools"] == found["listed"]:
        return ""
    if late := found.get("late"):
        return LATE.format(who=who, pod=pod, sources=", ".join(SOURCE_NAMES[one] for one in late), **{key: found[key] for key in ("tools", "listed")})
    return WRONG.format(who=who, pod=pod, reason=found.get("reason"))


def problems(settings: Settings) -> list[str]:
    models = (settings, *(own for _, own in other_model_settings(settings).values()))
    if not any(own.offers_tool(name) for own in models for name in settings.tool_research_tool_names()):
        return ["no model may use a tool that TOOL_RESEARCH_TOOLS lists"]
    until = time.monotonic() + WAIT_S
    while True:
        found: list[str] = []
        late: set[str] = set()
        for who, pod, url in (("this agent pod", "the agent", AGENT), ("the worker of the goals", "rag-goals", settings.goals_url)):
            if url:
                try:
                    with urllib.request.urlopen(f"{url.rstrip('/')}/healthz", timeout=30) as reply:
                        health = json.load(reply)
                    found.append(problem(who, pod, health))
                    late.update((health.get("live_tools") or {}).get("late") or ())
                except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
                    found.append(f"{who} could not be asked ({type(error).__name__})")
        if not late or time.monotonic() >= until:
            return [one for one in found if one]
        print(f"    waiting for the tools of {', '.join(SOURCE_NAMES.get(one, one) for one in sorted(late))}", flush=True)
        time.sleep(PAUSE_S)


if __name__ == "__main__" and (said := problems(load_settings())):
    sys.exit("\n".join(said))
