from pathlib import Path

import pytest

from conftest import EXAMPLE_ENV
from hey_claude_relay.config import ConfigError, load_config, prompt_text


def load(tmp_path, text, env=None):
    p = tmp_path / "relay.toml"
    p.write_text(text)
    return load_config(p, env or {})


def test_defaults_are_the_spec_values(tmp_path):
    cfg, _ = load(tmp_path, "")
    assert (cfg.model, cfg.idle_minutes, cfg.max_rounds, cfg.turn_seconds) == ("claude-sonnet-5-5", 15, 8, 45)


def test_unknown_key_stops_startup(tmp_path):
    with pytest.raises(ConfigError, match="modle"):
        load(tmp_path, 'modle = "x"\n')


def test_access_needs_an_audience_and_a_caller(tmp_path):
    with pytest.raises(ConfigError, match="audiences"):
        load(
            tmp_path,
            '[access]\nteam_domain = "example.cloudflareaccess.com"\naudiences = []\nservice_tokens = ["a.access"]\n',
        )


def test_prompt_file_is_relative_to_the_config(tmp_path):
    cfg, _ = load(tmp_path, 'prompt_file = "voice.md"\n')
    assert cfg.prompt_file == tmp_path / "voice.md"


def test_secrets_stay_out_of_repr(tmp_path):
    _, secrets = load(tmp_path, "", {"ANTHROPIC_API_KEY": "sk-test-123", "CF_ACCESS_CLIENT_SECRET": "hunter2"})
    assert secrets.anthropic_api_key == "sk-test-123"
    assert "sk-test-123" not in repr(secrets) and "hunter2" not in repr(secrets)


def test_example_config_loads():
    cfg, _ = load_config(Path("relay.example.toml"), EXAMPLE_ENV)
    assert cfg.access is not None and cfg.access.team_domain == "example.cloudflareaccess.com"


def test_a_missing_file_says_which(tmp_path):
    with pytest.raises(ConfigError, match="relay.toml"):
        load_config(tmp_path / "relay.toml", {})


def test_broken_toml_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="relay.toml"):
        load(tmp_path, "model = \n")


def test_a_bad_value_names_the_key_and_not_the_value(tmp_path):
    with pytest.raises(ConfigError, match="max_rounds") as e:
        load(tmp_path, 'max_rounds = "s3cret-looking-value"\n')
    assert "s3cret-looking-value" not in str(e.value)


def test_blank_environment_values_count_as_unset(tmp_path):
    _, secrets = load(tmp_path, "", {"ANTHROPIC_API_KEY": "  "})
    assert secrets.anthropic_api_key is None


def test_without_prompt_file_the_bundled_prompt_is_used(tmp_path):
    cfg, _ = load(tmp_path, "")
    assert cfg.prompt_file is None
    assert "read aloud" in prompt_text(cfg)


def test_a_custom_prompt_file_is_read(tmp_path):
    (tmp_path / "voice.md").write_text("Speak like a pirate.\n")
    cfg, _ = load(tmp_path, 'prompt_file = "voice.md"\n')
    assert prompt_text(cfg) == "Speak like a pirate."


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_a_missing_or_empty_custom_prompt_is_a_config_error(tmp_path, content):
    if content is not None:
        (tmp_path / "voice.md").write_text(content)
    cfg, _ = load(tmp_path, 'prompt_file = "voice.md"\n')
    with pytest.raises(ConfigError, match="voice.md"):
        prompt_text(cfg)


@pytest.mark.parametrize(
    "key, table",
    [
        ("audiences", 'audiences = [""]\nservice_tokens = ["a.access"]\n'),
        ("service_tokens", 'audiences = ["aud-1"]\nservice_tokens = ["  "]\n'),
        ("service_tokens", 'audiences = ["aud-1"]\nservice_tokens = ["a.access", ""]\n'),
    ],
)
def test_a_blank_entry_in_an_allow_list_is_refused(tmp_path, key, table):
    # A blank entry must never become "anything without a name is allowed".
    with pytest.raises(ConfigError, match=key):
        load(tmp_path, '[access]\nteam_domain = "example.cloudflareaccess.com"\n' + table)


def test_allow_list_entries_are_trimmed(tmp_path):
    table = 'audiences = [" aud-1 "]\nservice_tokens = ["a.access "]\n'
    cfg, _ = load(tmp_path, '[access]\nteam_domain = "example.cloudflareaccess.com"\n' + table)
    assert cfg.access.audiences == ("aud-1",) and cfg.access.service_tokens == ("a.access",)


SERVER = '[[server]]\nname = "cookbooks"\nurl = "https://mcp.example.com/mcp"\n'
CF = {"CF_ACCESS_CLIENT_ID": "relay.access", "CF_ACCESS_CLIENT_SECRET": "s3cret"}


def test_a_server_is_read_with_its_lists(tmp_path):
    cfg, _ = load(
        tmp_path, SERVER + 'auth = "none"\ntools = ["search_*"]\ndeny = ["search_all"]\ntimeout_seconds = 5\n'
    )
    server = cfg.server[0]
    assert (server.name, server.auth, server.tools, server.deny, server.timeout_seconds) == (
        "cookbooks",
        "none",
        ("search_*",),
        ("search_all",),
        5,
    )


def test_bearer_needs_token_env_and_its_variable(tmp_path):
    with pytest.raises(ConfigError, match="token_env"):
        load(tmp_path, SERVER + 'auth = "bearer"\n')
    with pytest.raises(ConfigError, match="COOKBOOKS_MCP_TOKEN"):
        load(tmp_path, SERVER + 'auth = "bearer"\ntoken_env = "COOKBOOKS_MCP_TOKEN"\n')
    _, secrets = load(
        tmp_path, SERVER + 'auth = "bearer"\ntoken_env = "COOKBOOKS_MCP_TOKEN"\n', {"COOKBOOKS_MCP_TOKEN": "t"}
    )
    assert secrets.bearer == {"COOKBOOKS_MCP_TOKEN": "t"} and "COOKBOOKS_MCP_TOKEN" not in repr(secrets)


def test_token_env_only_goes_with_bearer(tmp_path):
    with pytest.raises(ConfigError, match="token_env"):
        load(tmp_path, SERVER + 'auth = "none"\ntoken_env = "COOKBOOKS_MCP_TOKEN"\n')


@pytest.mark.parametrize(
    "env, missing", [({}, "CF_ACCESS_CLIENT_ID"), ({"CF_ACCESS_CLIENT_ID": "x"}, "CF_ACCESS_CLIENT_SECRET")]
)
def test_service_token_server_needs_both_variables(tmp_path, env, missing):
    with pytest.raises(ConfigError, match=missing):
        load(tmp_path, SERVER + 'auth = "cf-service-token"\n', env)
    load(tmp_path, SERVER + 'auth = "cf-service-token"\n', CF)


def test_duplicate_server_names_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="cookbooks"):
        load(tmp_path, (SERVER + 'auth = "none"\n') * 2)


@pytest.mark.parametrize("name", ["Has_Underscore", "UPPER", "-leading", "a__b", "", "x" * 33])
def test_a_server_name_must_be_usable_as_a_prefix(tmp_path, name):
    with pytest.raises(ConfigError, match="name"):
        load(tmp_path, f'[[server]]\nname = "{name}"\nurl = "https://mcp.example.com/mcp"\nauth = "none"\n')


@pytest.mark.parametrize("url", ["mcp.example.com/mcp", "ftp://mcp.example.com/mcp", ""])
def test_a_server_url_must_be_http(tmp_path, url):
    with pytest.raises(ConfigError, match="url"):
        load(tmp_path, f'[[server]]\nname = "a"\nurl = "{url}"\nauth = "none"\n')


def test_an_unknown_auth_mode_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="auth"):
        load(tmp_path, SERVER + 'auth = "oauth"\n')


def test_the_two_time_limits_must_fit_what_clients_wait(tmp_path):
    with pytest.raises(ConfigError, match="60"):
        load(tmp_path, "turn_seconds = 55\nwrapup_seconds = 10\n")
    load(tmp_path, "turn_seconds = 48\nwrapup_seconds = 10\n")


@pytest.mark.parametrize("line", ["turn_seconds = inf", "idle_minutes = nan", "claude_seconds = inf", 'model = ""'])
def test_values_that_make_no_sense_are_refused(tmp_path, line):
    with pytest.raises(ConfigError, match=line.split(" ")[0]):
        load(tmp_path, line + "\n")


RESERVED = ["ANTHROPIC_API_KEY", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "RELAY_PASSPHRASE_HASH"]


@pytest.mark.parametrize("name", RESERVED)
def test_token_env_cannot_name_one_of_the_relays_own_secrets(tmp_path, name):
    # Otherwise that secret would be sent to the MCP server as its bearer token.
    with pytest.raises(ConfigError, match="token_env"):
        load(tmp_path, SERVER + f'auth = "bearer"\ntoken_env = "{name}"\n', {name: "value"})


def test_the_access_service_token_is_only_sent_over_https(tmp_path):
    plain = '[[server]]\nname = "a"\nurl = "http://mcp.example.com/mcp"\nauth = "cf-service-token"\n'
    with pytest.raises(ConfigError, match="https"):
        load(tmp_path, plain, CF)
    load(tmp_path, plain.replace("http://mcp.example.com", "http://127.0.0.1:9001"), CF)  # this machine is fine
    load(tmp_path, plain.replace("http://", "https://"), CF)


# A server's url may come from the environment (url_env), for an address that is itself a secret,
# such as a webhook whose path is the only credential.
URL_ENV = '[[server]]\nname = "cookbooks"\nurl_env = "COOKBOOKS_MCP_URL"\nauth = "none"\n'
WEBHOOK = "https://ha.example.com/api/webhook/mcp_not-a-real-id"


def test_url_env_reads_the_address_from_the_environment(tmp_path):
    cfg, secrets = load(tmp_path, URL_ENV, {"COOKBOOKS_MCP_URL": WEBHOOK})
    assert cfg.server[0].url is None and cfg.server[0].url_env == "COOKBOOKS_MCP_URL"
    assert secrets.urls == {"COOKBOOKS_MCP_URL": WEBHOOK}
    assert WEBHOOK not in repr(secrets) and WEBHOOK not in repr(cfg)


def test_a_server_needs_a_url_or_a_url_env(tmp_path):
    with pytest.raises(ConfigError, match="url_env"):
        load(tmp_path, '[[server]]\nname = "cookbooks"\nauth = "none"\n')


def test_a_server_cannot_have_both_a_url_and_a_url_env(tmp_path):
    with pytest.raises(ConfigError, match="url_env"):
        load(tmp_path, URL_ENV + 'url = "https://mcp.example.com/mcp"\n', {"COOKBOOKS_MCP_URL": WEBHOOK})


def test_the_variable_named_by_url_env_must_be_set(tmp_path):
    with pytest.raises(ConfigError, match="COOKBOOKS_MCP_URL"):
        load(tmp_path, URL_ENV)


def test_a_bad_address_in_the_environment_names_the_variable_and_not_the_value(tmp_path):
    with pytest.raises(ConfigError, match="COOKBOOKS_MCP_URL") as err:
        load(tmp_path, URL_ENV, {"COOKBOOKS_MCP_URL": "not-an-address-secret-xyz"})
    assert "not-an-address-secret-xyz" not in str(err.value)


def test_the_access_service_token_is_not_sent_over_http_to_an_address_from_the_environment(tmp_path):
    toml = URL_ENV.replace('"none"', '"cf-service-token"')
    with pytest.raises(ConfigError, match="https") as err:
        load(tmp_path, toml, {**CF, "COOKBOOKS_MCP_URL": "http://ha.example.com/api/webhook/secret-path-xyz"})
    assert "secret-path-xyz" not in str(err.value)
    load(tmp_path, toml, {**CF, "COOKBOOKS_MCP_URL": WEBHOOK})
    load(tmp_path, toml, {**CF, "COOKBOOKS_MCP_URL": "http://127.0.0.1:9001/mcp"})  # this machine is fine


@pytest.mark.parametrize("name", RESERVED)
def test_url_env_cannot_name_one_of_the_relays_own_secrets(tmp_path, name):
    # Otherwise that secret would be read as an address and could end up in an error or a log.
    with pytest.raises(ConfigError, match="url_env"):
        load(tmp_path, URL_ENV.replace("COOKBOOKS_MCP_URL", name), {name: WEBHOOK})
