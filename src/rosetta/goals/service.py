"""The process of the goals (ADR-0029): one route for every order, for the agent alone, behind a token.

Errors carry fixed messages and codes, and the process log holds codes of tasks and counts, never a goal, a program or a text that was read.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx2
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from rosetta.agent import live_reads
from rosetta.agent.gitlab_gateway import GitLabGateway
from rosetta.agent.served_models import other_model_settings
from rosetta.agent.splunk_gateway import SplunkGateway
from rosetta.agent.zowe_mcp import build_zowe_mcp
from rosetta.config import Settings, load_settings
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log
from rosetta.goals.model import GoalModel
from rosetta.goals.page import SMALL, state_of
from rosetta.goals.place import Place
from rosetta.goals.reads import Listed, Sources, manuals
from rosetta.goals.worker import Order, Worker
from rosetta.logs import configure_logging, error_type, json_log
from rosetta.tool_names import ALL_SOURCES as SOURCE_TOOLS
from rosetta.zos_names import bare

log = logging.getLogger("goals")


def _told(ended: asyncio.Task[None]) -> None:
    """Why the worker ended, for the log of the process: its probe says only that it did."""
    if ended.cancelled() or (fault := ended.exception()) is None:
        return
    while isinstance(fault, BaseExceptionGroup):
        fault = fault.exceptions[0]
    log.error(json_log("goals", "worker_ended", error=error_type(fault), sqlite=getattr(fault, "sqlite_errorname", None)))


def _end_lost_groups(worker: Worker, order: Order) -> None:
    """A task at work reads and runs with the groups of its user's newest order that it holds. An order that was refused, or that asked for a
    list, is not there; so a group that the user has no more ends here."""
    for task, header in worker.log.all("task"):
        if header.body["owner"] == order.owner and state_of(worker.log.rows(task, *SMALL)) == "works" and not (
                set(worker.log.rows(task, "order")[-1].body["groups"]) <= set(order.groups)):
            worker.log.add(task, order.row())


def create_app(working: Callable[[], AbstractAsyncContextManager[Worker]], token: str) -> FastAPI:
    """`working` gives the worker for as long as the process runs."""
    if not token.strip():
        raise RuntimeError("GOALS_TOKEN is required")
    expected = f"Bearer {token.strip()}".encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with working() as worker:
            app.state.worker = worker
            app.state.tasks = [asyncio.create_task(worker.run()), asyncio.create_task(worker.tidy())]
            for task in app.state.tasks:
                task.add_done_callback(_told)
            try:
                yield
            finally:
                await worker.end(app.state.tasks)

    app = FastAPI(title="rosetta goals", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def error(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(status_code=status, content={"code": code, "message": message})

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return error(422, "invalid_request", "the order is not in the form that this service takes")

    @app.exception_handler(Exception)
    async def internal(_request: Request, exc: Exception) -> JSONResponse:
        log.error(json_log("goals", "order_failed", error=error_type(exc)))
        return error(500, "internal_error", "the order could not be handled")

    @app.get("/healthz", response_model=None)
    async def healthz(request: Request) -> dict[str, str] | JSONResponse:
        if any(one.done() and one.exception() for one in request.app.state.tasks):  # a restart goes on from the log
            return error(503, "not_working", "the worker ended through a fault")
        return {"status": "ok"}

    @app.post("/orders", response_model=None)
    async def orders(request: Request, order: Order) -> dict[str, Any] | JSONResponse:
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
            return error(401, "unauthorized", "a valid token is required")
        worker: Worker = request.app.state.worker
        found = worker.order(order)
        _end_lost_groups(worker, order)
        return found

    return app


@asynccontextmanager
async def reading(settings: Settings, client: httpx2.AsyncClient) -> AsyncIterator[Sources]:
    """What can be read here: the live sources as the agent has them, and the agent's own search."""
    wanted = {SOURCE_TOOLS.get(name) for name in settings.tool_research_tool_names()} if settings.tool_research_enabled else set()
    zowe = build_zowe_mcp(settings)
    splunk = SplunkGateway(settings.tool_research_splunk_url or "", settings.tool_research_splunk_secret or "") if "splunk" in wanted else None
    gitlab = GitLabGateway(settings.tool_research_gitlab_url or "", settings.tool_research_gitlab_secret or "") if "gitlab" in wanted else None

    async def listed() -> Listed:
        offers = await live_reads.start_splunk_offers(settings, splunk) if splunk else None
        schemas = await live_reads.start_gitlab_schemas(gitlab) if gitlab else None
        return (live_reads.LiveClients(zowe, splunk, offers or (), gitlab, schemas),
                await asyncio.to_thread(live_reads.start_tool_catalogue, settings, zowe, offers, schemas))

    try:
        yield Sources(settings, *await listed(), manuals(client, settings.goals_search_url) if settings.goals_search_url else None, listed)
    finally:
        if zowe is not None:
            zowe.close()


def its_model(settings: Settings) -> Settings:
    """The settings with the model that works on goals: one of the served ones by its id, or the first."""
    if settings.goals_model in ("", settings.llm_model_id):
        return settings
    others = other_model_settings(settings)
    if settings.goals_model not in others:
        raise RuntimeError("GOALS_MODEL names none of the served models")
    return others[settings.goals_model][1]


def limits_for(settings: Settings) -> Limits:
    """What a goal may take with this model."""
    limits = Limits()
    limits = replace(limits, window=settings.llm_goal_window_tokens or min(limits.window, settings.llm_max_model_len),
                     compact_at=settings.llm_goal_compact_at_tokens, thinking=settings.llm_thinking_reserve_tokens_complex)
    if limits.compact_at and not 32_768 <= limits.compact_at <= limits.fits:
        raise RuntimeError(f"LLM_GOAL_COMPACT_AT_TOKENS must be 0 or from 32768 to {limits.fits}, so that an answer and its results still fit")
    return limits


@asynccontextmanager
async def working(settings: Settings) -> AsyncIterator[Worker]:
    """The worker of this deployment, on the connectors of the systems where programs are written."""
    config = settings.several_systems()
    if config is None or not config.programs:
        raise RuntimeError("ZOS_SYSTEMS names no system on which programs are written, so there is nothing for the goals")
    tokens = {one.id: os.environ.get(one.token_variable, "").strip() for one in config.connectors}
    limits = limits_for(mine := its_model(settings))
    async with httpx2.AsyncClient(transport=httpx2.AsyncHTTPTransport(retries=settings.http_connect_retries)) as client:
        def place(system: str) -> Place:
            connector = config.connector_of(system)
            assert connector is not None  # of the programs' systems, each of which has one
            return Place(client, connector.url, tokens[connector.id], bare(system))

        async with reading(settings, client) as sources:
            rows = Log(settings.goals_store_path)
            try:
                yield Worker(rows, sources, limits, GoalModel(mine, client), place)
            finally:
                rows.close()


def app_from_env() -> FastAPI:
    """uvicorn entry point: `uvicorn --factory rosetta.goals.service:app_from_env`."""
    settings = load_settings()
    configure_logging(settings.log_level)
    return create_app(lambda: working(settings), settings.goals_token or "")
