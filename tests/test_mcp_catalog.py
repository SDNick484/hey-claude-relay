import logging

import httpx2

from conftest import COOKBOOKS_BEARER, COOKBOOKS_NONE, MATINEE, TWO_SERVERS, FakeClock, load_toml, servers
from hey_claude_relay.config import ProfileConfig, Secrets
from hey_claude_relay.mcp_client import Catalog, ToolSpec, auth_headers, failure_kinds, server_url, status_recorder
from hey_claude_relay.profiles import EVERYTHING
from stubs import legacy_stub, sdk_stub


def where_is(title: str) -> str:
    """Say where a title is shelved."""
    return f"{title}: Shelf 2"


async def test_service_token_headers_reach_the_server_on_every_request():
    async with sdk_stub("matinee", {"search_collection": lambda query="": "[]"}) as stub:
        cat = await servers(MATINEE, stub).catalog()
    assert [s.claude_name for s in cat.specs] == ["matinee__search_collection"]
    assert stub.headers
    assert all(
        h["cf-access-client-id"] == "relay.access" and h["cf-access-client-secret"] == "s3cret" for h in stub.headers
    )
    assert all("authorization" not in h for h in stub.headers)


async def test_bearer_server_gets_its_token_and_no_access_headers():
    stub = legacy_stub("cookbooks", {"search_recipes": lambda a: {"hits": []}})
    cat = await servers(COOKBOOKS_BEARER, stub).catalog()
    assert cat.specs[0].label == "cookbooks.search_recipes" and cat.unavailable == ()
    assert all(h.get("authorization") == "Bearer tok-1" and "cf-access-client-id" not in h for h in stub.headers)


async def test_a_server_with_no_auth_gets_no_credentials():
    stub = legacy_stub("cookbooks", {"search_recipes": lambda a: {"hits": []}})
    await servers(COOKBOOKS_NONE, stub).catalog()
    assert stub.headers and all("authorization" not in h and "cf-access-client-id" not in h for h in stub.headers)


def test_auth_headers_by_mode():
    secrets = Secrets(cf_client_id="relay.access", cf_client_secret="s3cret", bearer={"COOKBOOKS_MCP_TOKEN": "tok-1"})
    by_name = {s.name: s for s in load_toml(MATINEE + COOKBOOKS_BEARER)[0].server}
    assert auth_headers(by_name["matinee"], secrets) == {
        "CF-Access-Client-Id": "relay.access",
        "CF-Access-Client-Secret": "s3cret",
    }
    assert auth_headers(by_name["cookbooks"], secrets) == {"Authorization": "Bearer tok-1"}
    assert auth_headers(load_toml(COOKBOOKS_NONE)[0].server[0], secrets) == {}


async def test_the_catalog_carries_what_claude_needs():
    async with sdk_stub("matinee", {"where_is": where_is}) as stub:
        cat = await servers(MATINEE, stub).catalog()
    spec = cat.specs[0]
    assert (spec.server, spec.name, spec.claude_name, spec.label) == (
        "matinee",
        "where_is",
        "matinee__where_is",
        "matinee.where_is",
    )
    tool = cat.tools()[0]
    assert tool["name"] == "matinee__where_is" and tool["description"] == "Say where a title is shelved."
    assert tool["input_schema"]["type"] == "object" and "title" in tool["input_schema"]["properties"]
    assert cat.find("matinee__where_is") is spec and cat.find("matinee__nope") is None and cat.find("where_is") is None


async def test_allow_and_deny_lists_are_globs():
    names = ("search_collection", "list_people", "get_movie", "rate_movie")
    async with sdk_stub("matinee", {n: (lambda: "x") for n in names}) as stub:
        toml = MATINEE + 'tools = ["search_*", "list_*", "get_*"]\ndeny = ["get_movie"]\n'
        cat = await servers(toml, stub).catalog()
    assert [s.name for s in cat.specs] == ["list_people", "search_collection"]


async def test_deny_alone_removes_from_everything():
    async with sdk_stub("matinee", {n: (lambda: "x") for n in ("a", "rate_movie", "add_movie")}) as stub:
        cat = await servers(MATINEE + 'deny = ["*_movie"]\n', stub).catalog()
    assert [s.name for s in cat.specs] == ["a"]


async def test_tools_are_listed_in_config_order_then_by_name():
    async with (
        sdk_stub("matinee", {"b": lambda: "x", "a": lambda: "x"}) as m,
        sdk_stub("house", {"z": lambda: "x"}) as h,
    ):
        cat = await servers(TWO_SERVERS, m, h).catalog()
    assert [t["name"] for t in cat.tools()] == ["matinee__a", "matinee__b", "house__z"]


async def test_a_name_claude_cannot_use_is_left_out(caplog):
    long_name = "t" * 70
    async with sdk_stub("matinee", {long_name: lambda: "x", "ok": lambda: "x"}) as stub:
        cat = await servers(MATINEE, stub).catalog()
    assert [s.name for s in cat.specs] == ["ok"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and long_name in warnings[0]


async def test_a_long_description_is_cut():
    def wordy():
        return "x"

    wordy.__doc__ = "d" * 5000
    async with sdk_stub("matinee", {"wordy": wordy}) as stub:
        cat = await servers(MATINEE, stub).catalog()
    assert cat.tools()[0]["description"] == "d" * 2000 + " ..."


async def test_a_large_catalog_is_reported(caplog):
    async with sdk_stub("matinee", {f"tool_{n:02d}": (lambda: "x") for n in range(61)}) as stub:
        cat = await servers(MATINEE, stub).catalog()
    assert len(cat.specs) == 61
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "61 tools" in warnings[0] and "tools" in warnings[0]


async def test_catalog_is_cached_for_the_ttl():
    clock = FakeClock()
    async with sdk_stub("matinee", {"a": lambda: "x"}) as stub:
        s = servers(MATINEE, stub, clock=clock)
        first = await s.catalog()
        seen = len(stub.headers)
        assert await s.catalog() == first and len(stub.headers) == seen
        clock.advance(301)
        await s.catalog()
        assert len(stub.headers) > seen


async def test_a_server_that_answers_a_login_page_is_unavailable_not_fatal(caplog):
    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok, sdk_stub("house", {"b": lambda: "x"}) as down:
        down.fail = True
        cat = await servers(TWO_SERVERS, ok, down).catalog()
    assert [s.server for s in cat.specs] == ["matinee"] and cat.unavailable == ("house",)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "house" in r.getMessage()]
    assert len(warnings) == 1 and "s3cret" not in caplog.text


async def test_a_server_with_no_route_is_unavailable_not_fatal():
    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok:
        cat = await servers(TWO_SERVERS, ok).catalog()  # nothing stands in for "house"
    assert [s.server for s in cat.specs] == ["matinee"] and cat.unavailable == ("house",)


async def test_a_failed_listing_is_tried_again_after_thirty_seconds():
    clock = FakeClock()
    async with sdk_stub("house", {"b": lambda: "x"}) as stub:
        stub.fail = True
        s = servers(TWO_SERVERS, stub, clock=clock)
        assert "house" in (await s.catalog()).unavailable
        stub.fail = False
        clock.advance(29)
        assert "house" in (await s.catalog()).unavailable
        clock.advance(2)
        assert "house" not in (await s.catalog()).unavailable


async def test_no_servers_is_an_empty_catalog():
    cat = await servers("").catalog()
    assert cat.specs == () and cat.unavailable == () and cat.tools() == []


async def test_listing_has_its_own_short_time_limit():
    import time

    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok, sdk_stub("house", {"b": lambda: "x"}) as stuck:
        stuck.hang = True
        started = time.perf_counter()
        cat = await servers("list_seconds = 0.2\n" + TWO_SERVERS, ok, stuck).catalog()
    assert time.perf_counter() - started < 3  # not the server's own 20 second timeout
    assert [s.server for s in cat.specs] == ["matinee"] and cat.unavailable == ("house",)


SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}}


async def test_a_tool_listed_twice_is_offered_once(caplog):
    listing = [
        {"name": "search_recipes", "description": "first", "inputSchema": SCHEMA},
        {"name": "search_recipes", "description": "second", "inputSchema": SCHEMA},
    ]
    stub = legacy_stub("cookbooks", {"search_recipes": lambda a: {}}, listing=listing)
    cat = await servers(COOKBOOKS_NONE, stub).catalog()
    assert [t["name"] for t in cat.tools()] == ["cookbooks__search_recipes"] and cat.tools()[0][
        "description"
    ] == "first"
    assert any("search_recipes" in r.getMessage() and "twice" in r.getMessage() for r in caplog.records)


async def test_a_tool_whose_schema_claude_would_refuse_is_left_out(caplog):
    listing = [
        {"name": "good", "inputSchema": SCHEMA},
        {"name": "either_or", "inputSchema": {"type": "object", "oneOf": [SCHEMA, SCHEMA]}},
        {"name": "any_of", "inputSchema": {"type": "object", "anyOf": [SCHEMA]}},
        {"name": "bare", "inputSchema": {"type": "object"}},
    ]
    stub = legacy_stub("cookbooks", {}, listing=listing)
    cat = await servers(COOKBOOKS_NONE, stub).catalog()
    assert [s.name for s in cat.specs] == ["bare", "good"]
    left_out = [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]
    assert len(left_out) == 2 and "either_or" in "".join(left_out) and "any_of" in "".join(left_out)


async def test_a_listing_the_client_cannot_read_makes_that_server_unavailable_only():
    # The MCP client itself refuses a tool list holding a schema that is not an object.
    stub = legacy_stub("cookbooks", {}, listing=[{"name": "odd", "inputSchema": {"type": "string"}}])
    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok:
        cat = await servers(MATINEE + COOKBOOKS_NONE, ok, stub).catalog()
    assert [s.label for s in cat.specs] == ["matinee.a"] and cat.unavailable == ("cookbooks",)


def _spec(server: str, name: str) -> ToolSpec:
    return ToolSpec(server, name, f"{server}__{name}", "", {"type": "object"})


CATALOG = Catalog(
    (_spec("house", "ha_get_state"), _spec("house", "ha_call_service"), _spec("matinee", "search")),
    ("cookbooks",),
)


def test_narrowed_catalog_offers_only_the_profiles_servers_and_tools():
    house_only = CATALOG.narrowed(ProfileConfig(name="shared", servers=("house",)))
    assert [s.label for s in house_only.specs] == ["house.ha_get_state", "house.ha_call_service"]
    lookups = CATALOG.narrowed(ProfileConfig(name="lookups", tools=("house.ha_get_*", "matinee.search")))
    assert [s.label for s in lookups.specs] == ["house.ha_get_state", "matinee.search"]
    assert CATALOG.narrowed(EVERYTHING) == CATALOG


def test_narrowed_catalog_keeps_only_the_profiles_unavailable_servers():
    assert CATALOG.narrowed(ProfileConfig(name="shared", servers=("house",))).unavailable == ()
    assert CATALOG.narrowed(ProfileConfig(name="food", servers=("cookbooks",))) == Catalog((), ("cookbooks",))
    assert CATALOG.narrowed(ProfileConfig(name="none", servers=())) == Catalog((), ())


COOKBOOKS_URL_ENV = """
[[server]]
name = "cookbooks"
url_env = "COOKBOOKS_MCP_URL"
auth = "none"
"""


async def test_a_server_whose_address_is_in_the_environment_is_reached_there():
    stub = legacy_stub("cookbooks", {"search_recipes": lambda a: {"hits": []}})
    env = {"COOKBOOKS_MCP_URL": "http://127.0.0.1:9002/mcp"}
    cat = await servers(COOKBOOKS_URL_ENV, stub, env=env).catalog()
    assert cat.specs[0].label == "cookbooks.search_recipes" and cat.unavailable == ()


async def test_the_address_from_the_environment_is_the_one_used():
    # The stub only answers on /mcp, so a different path in the variable must make the server unreachable.
    stub = legacy_stub("cookbooks", {"search_recipes": lambda a: {"hits": []}})
    env = {"COOKBOOKS_MCP_URL": "http://127.0.0.1:9002/elsewhere"}
    cat = await servers(COOKBOOKS_URL_ENV, stub, env=env).catalog()
    assert cat.specs == () and cat.unavailable == ("cookbooks",)


def test_server_url_is_the_configured_address_or_the_one_in_the_environment():
    cfg, secrets = load_toml(
        MATINEE + COOKBOOKS_URL_ENV, {"COOKBOOKS_MCP_URL": "https://ha.example.com/api/webhook/mcp_not-a-real-id"}
    )
    by_name = {s.name: s for s in cfg.server}
    assert server_url(by_name["matinee"], secrets) == "http://127.0.0.1:9001/mcp"
    assert server_url(by_name["cookbooks"], secrets) == "https://ha.example.com/api/webhook/mcp_not-a-real-id"


def test_failure_kinds_names_the_leaves_of_a_group_and_never_their_text():
    group = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [
            httpx2.ConnectError("secret-host.example.com refused"),
            ExceptionGroup("inner", [TimeoutError("took a while"), httpx2.ConnectError("again")]),
        ],
    )
    kinds = failure_kinds(group)
    assert kinds == "ConnectError, TimeoutError"
    assert "secret-host" not in kinds and "refused" not in kinds


def test_failure_kinds_of_a_plain_exception_is_its_type():
    assert failure_kinds(ValueError("secret value")) == "ValueError"


def test_failure_kinds_is_bounded():
    kinds = failure_kinds(ExceptionGroup("many", [type(f"Kind{i}", (Exception,), {})("x") for i in range(12)]))
    assert kinds.count(",") < 5 and kinds.endswith("...")


async def test_the_warning_for_an_unlisted_server_names_the_underlying_failure(caplog):
    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok:
        await servers(TWO_SERVERS, ok).catalog()  # nothing stands in for "house": the connection is refused
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "house" in r.getMessage()]
    assert len(warnings) == 1
    assert "ConnectError" in warnings[0] and "ExceptionGroup" not in warnings[0]
    assert "no stub is standing in" not in caplog.text  # the kind only, never the text


async def test_status_recorder_keeps_the_last_failed_mcp_request_and_ignores_the_rest():
    seen: dict[str, int] = {}
    record = status_recorder(seen, "house")
    post = httpx2.Request("POST", "https://mcp.example.com/mcp")
    stream = httpx2.Request("GET", "https://mcp.example.com/mcp")
    await record(httpx2.Response(403, request=post))
    assert seen == {"house": 403}
    await record(httpx2.Response(405, request=stream))  # the optional GET stream, which many servers refuse
    assert seen == {"house": 403}
    await record(httpx2.Response(200, request=post))  # the server is answering now
    assert seen == {}


async def test_the_warning_for_an_unlisted_server_gives_the_http_status(caplog):
    async with sdk_stub("matinee", {"a": lambda: "x"}) as ok, sdk_stub("house", {"b": lambda: "x"}) as down:
        down.fail = True  # answers the way Access answers a caller it does not admit: a 302
        await servers(TWO_SERVERS, ok, down).catalog()
    relay = [r.getMessage() for r in caplog.records if r.name == "hey_claude_relay.mcp_client" and "house" in r.message]
    assert len(relay) == 1 and "HTTP 302" in relay[0]
    assert "cloudflareaccess" not in relay[0]  # the status, never the location or the body
