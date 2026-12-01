"""The relay as an MCP client: which tools exist, and calling them.

Each configured server is reached over Streamable HTTP with the credentials its ``auth`` mode
names. The Messages API's own MCP connector cannot be used here: it sends a bearer token only,
and a Cloudflare Access service token is a pair of headers.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

import anyio
import httpx2
from anyio.abc import TaskGroup
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from .config import ProfileConfig, Secrets, ServerConfig
from .conversations import Clock

log = logging.getLogger(__name__)

# What the Messages API accepts as a tool name.
_CLAUDE_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
FAILED_TTL_SECONDS = 30  # how soon a server that could not be listed is tried again
LARGE_CATALOG = 60  # more tools than this is worth a warning: every one is sent on every turn

MAX_RESULT_CHARS = 20000  # a tool result longer than this is cut before Claude sees it
TIMED_OUT = "The relay stopped waiting for this tool after {seconds:.2g} seconds. It may or may not have finished."
UNREACHABLE = "The relay could not reach the {server} server."
# For a call that was sent and then lost: it must not read as "it never happened", or it gets repeated.
LOST_MIDWAY = "The relay lost touch with the {server} server during this call. It may or may not have gone through."
REFUSED = "The {server} server refused the call: {reason}"
NOTHING = "(the tool returned nothing)"

# Tests wire a server to an in-memory stub through this; production passes None (the network).
TransportFor = Callable[[ServerConfig], httpx2.AsyncBaseTransport | None]


MAX_FAILURE_KINDS = 4


def failure_kinds(exc: BaseException) -> str:
    """What went wrong, as exception type names only, for a log line.

    A task group wraps whatever failed inside it in an ``ExceptionGroup``, which names nothing
    useful, so this looks through groups to the exceptions inside and lists each kind once, in the
    order met. The text of an exception can quote a URL or a response body, so it is never used.
    """
    kinds: list[str] = []

    def walk(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for inner in error.exceptions:
                walk(inner)
        elif (name := type(error).__name__) not in kinds:
            kinds.append(name)

    walk(exc)
    if len(kinds) > MAX_FAILURE_KINDS:
        return ", ".join(kinds[:MAX_FAILURE_KINDS]) + ", ..."
    return ", ".join(kinds)


def status_recorder(seen: dict[str, int], name: str) -> Callable[[httpx2.Response], Coroutine[Any, Any, None]]:
    """An HTTP response hook that remembers, in ``seen[name]``, the status of a server's last failed request.

    The MCP library folds a 4xx or 5xx into a generic error that no longer says which, so the
    status is taken here, from the response itself. Only the MCP requests (POST) count: many servers
    answer the optional GET stream with 405 as a matter of course. An answer below 300 clears it.
    """

    async def record(response: httpx2.Response) -> None:
        if response.request.method != "POST":
            return
        if response.status_code >= 300:
            seen[name] = response.status_code
        else:
            seen.pop(name, None)

    return record


def server_url(server: ServerConfig, secrets: Secrets) -> str:
    """Where a server is: its ``url``, or the address in the variable its ``url_env`` names."""
    if server.url is not None:
        return server.url
    assert server.url_env is not None  # config loading guarantees one of the two
    return secrets.urls[server.url_env]


def auth_headers(server: ServerConfig, secrets: Secrets) -> dict[str, str]:
    """The credentials a server's ``auth`` mode asks for, as request headers."""
    if server.auth == "cf-service-token":
        return {
            "CF-Access-Client-Id": secrets.cf_client_id or "",
            "CF-Access-Client-Secret": secrets.cf_client_secret or "",
        }
    if server.auth == "bearer" and server.token_env is not None:
        return {"Authorization": f"Bearer {secrets.bearer[server.token_env]}"}
    return {}


@dataclass(frozen=True)
class ToolSpec:
    """One tool on one server."""

    server: str
    name: str  # the server's own name for it
    claude_name: str  # what Claude sees: "<server>__<name>"
    description: str
    input_schema: dict[str, Any]

    @property
    def label(self) -> str:
        """The form used in ``tools_used`` and in logs: "<server>.<name>"."""
        return f"{self.server}.{self.name}"


@dataclass(frozen=True)
class Catalog:
    """Every tool the relay may offer right now, and the servers that could not be asked."""

    specs: tuple[ToolSpec, ...] = ()
    unavailable: tuple[str, ...] = ()

    def tools(self) -> list[dict[str, Any]]:
        """The tool list in the shape the Messages API takes, in a stable order."""
        listed = []
        for spec in self.specs:
            tool: dict[str, Any] = {"name": spec.claude_name, "input_schema": spec.input_schema}
            if spec.description:
                tool["description"] = spec.description
            listed.append(tool)
        return listed

    def find(self, claude_name: str) -> ToolSpec | None:
        return next((spec for spec in self.specs if spec.claude_name == claude_name), None)

    def narrowed(self, profile: ProfileConfig) -> Catalog:
        """What ``profile`` may see of this catalog: only its servers, and of those only its tools."""

        def wanted(server: str) -> bool:
            return profile.servers is None or server in profile.servers

        specs = tuple(
            spec
            for spec in self.specs
            if wanted(spec.server)
            and (profile.tools is None or any(fnmatch.fnmatchcase(spec.label, p) for p in profile.tools))
        )
        return Catalog(specs, tuple(name for name in self.unavailable if wanted(name)))


class McpServers:
    def __init__(
        self,
        servers: Sequence[ServerConfig],
        secrets: Secrets,
        *,
        ttl_seconds: float,
        clock: Clock = time.monotonic,
        transport_for: TransportFor | None = None,
        max_description_chars: int = 2000,
        list_seconds: float = 5,
    ) -> None:
        self._list_seconds = list_seconds
        self._servers = tuple(servers)
        self._secrets = secrets
        self._ttl = ttl_seconds
        self._clock = clock
        self._transport_for = transport_for
        self._failed_status: dict[str, int] = {}  # server name -> status of its last failed MCP request
        self._max_description = max_description_chars
        # name -> (fresh until, the server's tools, or None when it could not be reached)
        self._listed: dict[str, tuple[float, tuple[ToolSpec, ...] | None]] = {}
        self._lock = anyio.Lock()
        self.by_name = {server.name: server for server in self._servers}

    def session(self) -> TurnSession:
        """The connections for one turn: ``async with servers.session() as session: ...``."""
        return TurnSession(self)

    @asynccontextmanager
    async def connect(self, server: ServerConfig) -> AsyncIterator[Client]:
        """A connected MCP client for ``server``. Enter and leave it in the same task."""
        http = httpx2.AsyncClient(
            headers=auth_headers(server, self._secrets),
            transport=self._transport_for(server) if self._transport_for is not None else None,
            timeout=server.timeout_seconds,
            # Access answers a caller it does not admit with a redirect to its login page.
            # Following it would turn "not admitted" into a page of HTML.
            follow_redirects=False,
            event_hooks={"response": [status_recorder(self._failed_status, server.name)]},
        )
        async with http, Client(streamable_http_client(server_url(server, self._secrets), http_client=http)) as client:
            yield client

    def failure(self, server: str, exc: BaseException) -> str:
        """How a server failed, for a log line: the exception kinds, and the HTTP status if there was one."""
        kinds = failure_kinds(exc)
        status = self._failed_status.get(server)
        return kinds if status is None else f"{kinds}, HTTP {status}"

    async def catalog(self) -> Catalog:
        """The current tools. Each server's list is asked for again once it is older than the TTL."""
        async with self._lock:
            now = self._clock()
            stale = [s for s in self._servers if s.name not in self._listed or self._listed[s.name][0] <= now]
            if stale:
                async with anyio.create_task_group() as group:
                    for server in stale:
                        group.start_soon(self._refresh, server)
            specs: list[ToolSpec] = []
            unavailable: list[str] = []
            for server in self._servers:
                listed = self._listed[server.name][1]
                if listed is None:
                    unavailable.append(server.name)
                else:
                    specs.extend(listed)
        if stale and len(specs) > LARGE_CATALOG:
            log.warning(
                "%d tools are offered to Claude on every turn. A `tools` allow-list on the larger servers "
                "would make turns quicker and cheaper.",
                len(specs),
            )
        return Catalog(tuple(specs), tuple(unavailable))

    async def _refresh(self, server: ServerConfig) -> None:
        try:
            with anyio.fail_after(min(server.timeout_seconds, self._list_seconds)):
                async with self.connect(server) as client:
                    tools: list[Any] = []
                    cursor: str | None = None
                    while True:
                        page = await client.list_tools(cursor=cursor)
                        tools.extend(page.tools)
                        cursor = page.next_cursor
                        if not cursor:
                            break
        except Exception as exc:
            # The kinds of failure only: their text can quote a URL or a response body.
            log.warning(
                "MCP server %s could not be asked for its tools (%s)", server.name, self.failure(server.name, exc)
            )
            self._listed[server.name] = (self._clock() + FAILED_TTL_SECONDS, None)
            return
        self._listed[server.name] = (self._clock() + self._ttl, self._specs(server, tools))

    def _specs(self, server: ServerConfig, tools: Sequence[Any]) -> tuple[ToolSpec, ...]:
        specs = []
        seen: set[str] = set()
        for tool in sorted(tools, key=lambda t: str(t.name)):  # a stable sort: of two with one name, the first listed
            name = str(tool.name)
            if server.tools and not any(fnmatch.fnmatchcase(name, pattern) for pattern in server.tools):
                continue
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in server.deny):
                continue
            claude_name = f"{server.name}__{name}"
            if not _CLAUDE_NAME.fullmatch(claude_name):
                log.warning(
                    "Tool %s is left out: %r is not a name Claude can use", f"{server.name}.{name}", claude_name
                )
                continue
            # One tool Claude's API would refuse makes it refuse the whole request, on every turn.
            # So such a tool is left out here, loudly, and the rest stay usable.
            label = f"{server.name}.{name}"
            if name in seen:
                log.warning("Tool %s is listed twice by its server; the second is left out", label)
                continue
            schema = (
                tool.input_schema if isinstance(tool.input_schema, dict) and tool.input_schema else {"type": "object"}
            )
            if schema.get("type", "object") != "object" or any(key in schema for key in ("oneOf", "anyOf", "allOf")):
                log.warning(
                    "Tool %s is left out: its input schema is not a plain object, which Claude cannot take", label
                )
                continue
            seen.add(name)
            description = (tool.description or "").strip()
            if len(description) > self._max_description:
                description = description[: self._max_description] + " ..."
            specs.append(ToolSpec(server.name, name, claude_name, description, schema))
        return tuple(specs)


@dataclass(frozen=True)
class ToolOutcome:
    """What a tool call came to, as text for Claude. ``is_error`` marks a failure or a refusal."""

    text: str
    is_error: bool


def _outcome(result: Any) -> ToolOutcome:
    """A tool result as plain text: its text blocks, with anything that is not text named."""
    parts = []
    for block in result.content or []:
        kind = getattr(block, "type", "content")
        parts.append(block.text if kind == "text" else f"[{kind} omitted]")
    text = "\n".join(part for part in parts if part)
    if not text and result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + " [cut: the result was longer]"
    return ToolOutcome(text or NOTHING, bool(result.is_error))


@dataclass
class _Answer:
    """Where a link's task leaves the outcome of one call for the caller waiting on it."""

    done: anyio.Event = field(default_factory=anyio.Event)
    outcome: ToolOutcome | None = None


class _Link:
    """One connection to one server, kept open for the length of a turn.

    The MCP client must be entered and left in the same task, and a per-call timeout must not
    wrap that. So the connection lives in a task of its own; a call hands it a request and
    waits, and the wait is what gets timed.
    """

    def __init__(self, servers: McpServers, server: ServerConfig) -> None:
        self._servers = servers
        self._server = server
        self._send, self._receive = anyio.create_memory_object_stream[tuple[str, dict[str, Any], _Answer]](8)
        self._scope = anyio.CancelScope()
        self.open = True

    async def run(self) -> None:
        unreachable = ToolOutcome(UNREACHABLE.format(server=self._server.name), True)
        try:
            with self._scope:
                async with self._servers.connect(self._server) as client:
                    async for tool, arguments, answer in self._receive:
                        try:
                            answer.outcome = _outcome(await client.call_tool(tool, arguments))
                        except MCPError as exc:  # the server answered, and its answer was no
                            reason = str(exc)[:500]
                            answer.outcome = ToolOutcome(REFUSED.format(server=self._server.name, reason=reason), True)
                        except Exception:
                            # Sent, and then something broke: the server may well have acted on it.
                            # The link is done for; say so before the caller wakes and reuses it.
                            answer.outcome = ToolOutcome(LOST_MIDWAY.format(server=self._server.name), True)
                            self.open = False
                            raise
                        finally:
                            answer.done.set()
        except Exception as exc:
            # The kind of failure only: its text can quote a URL or a response body.
            log.warning(
                "MCP server %s could not be reached (%s)",
                self._server.name,
                self._servers.failure(self._server.name, exc),
            )
        finally:
            # Whatever ended the connection, nobody may be left waiting on it.
            self.open = False
            self._send.close()
            while True:
                try:
                    _, _, answer = self._receive.receive_nowait()
                except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
                    break
                answer.outcome = unreachable
                answer.done.set()
            self._receive.close()

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        answer = _Answer()
        try:
            await self._send.send((tool, arguments, answer))
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            return ToolOutcome(UNREACHABLE.format(server=self._server.name), True)
        await answer.done.wait()
        return answer.outcome or ToolOutcome(UNREACHABLE.format(server=self._server.name), True)

    def close(self) -> None:
        """Hang up, whatever the connection is doing."""
        self.open = False
        self._scope.cancel()


class TurnSession:
    """The MCP connections of one turn: opened on first use, one per server, closed together."""

    def __init__(self, servers: McpServers) -> None:
        self._servers = servers
        self._links: dict[str, _Link] = {}
        self._group: TaskGroup | None = None

    async def __aenter__(self) -> TurnSession:
        self._group = anyio.create_task_group()
        await self._group.__aenter__()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None:
        assert self._group is not None
        for link in self._links.values():
            link.close()
        self._group.cancel_scope.cancel()
        try:
            await self._group.__aexit__(exc_type, exc, tb)
        except BaseExceptionGroup as group:
            # A task group hands back whatever was raised inside it wrapped in a group. When that
            # is only the caller's own exception, let it go on as itself, so `except RelayError`
            # around a session still works.
            if exc is None or len(group.exceptions) != 1 or group.exceptions[0] is not exc:
                raise
        return False

    async def call(self, server: str, tool: str, arguments: Mapping[str, Any], *, timeout: float) -> ToolOutcome:
        """Call ``tool`` on ``server``. Never raises for a tool or transport failure: the outcome says so."""
        config = self._servers.by_name.get(server)
        if config is None or self._group is None:
            return ToolOutcome(UNREACHABLE.format(server=server), True)
        link = self._links.get(server)
        if link is None or not link.open:
            link = self._links[server] = _Link(self._servers, config)
            self._group.start_soon(link.run)
        try:
            with anyio.fail_after(timeout):
                return await link.call(tool, dict(arguments))
        except TimeoutError:
            link.close()  # the call may still be running there; the next one gets a fresh connection
            return ToolOutcome(TIMED_OUT.format(seconds=timeout), True)
