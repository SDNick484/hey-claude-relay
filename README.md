# hey-claude-relay

A small service that takes one line of text (what someone said), runs a Claude conversation
with tools from your own MCP servers, and returns a short plain-text reply meant to be read
aloud. It was built as the back end of a voice assistant for the car: the phone app sends what
the driver said and speaks what comes back. Anything that can send a line of text can use it.

The relay is where the server list, the API key, the voice rules and the safety rules live, so
adding an MCP server is a config edit here and no client changes.

> **Status:** feature-complete, one milestone per pull request; the deployment guide is the last
> piece. The design is in
> [`docs/superpowers/specs/`](docs/superpowers/specs/2026-11-23-hey-claude-car-design.md) and
> the build plan in [`docs/superpowers/plans/`](docs/superpowers/plans/2026-11-23-hey-claude-relay.md).

## API

This is the contract clients build against.

Every request carries the caller's Cloudflare Access service token in the `CF-Access-Client-Id`
and `CF-Access-Client-Secret` headers. Access turns that into a signed
`Cf-Access-Jwt-Assertion`, which the relay verifies.

### `POST /v1/turn`

```json
{ "turn_id": "uuid chosen by the client",
  "text": "what the driver said",
  "conversation_id": "optional, omit to start a conversation",
  "client": "android-auto",
  "secret": false,
  "profile": "optional, one of the profiles this caller may use" }
```

`200`:

```json
{ "conversation_id": "...",
  "reply": "plain text to be read aloud",
  "expect_secret": false,
  "tools_used": ["matinee.search"] }
```

- `turn_id` makes retries safe. A repeated `turn_id` returns the stored response and runs
  nothing again. Responses are stored for 10 minutes.
- `expect_secret: true` means the reply asked for the passphrase. The client sends the next
  message as a normal turn on the same conversation, with `"secret": true`, and must not
  display or keep its text.
- `secret` is optional and defaults to `false`. A turn sent with `"secret": true` is never
  passed to Claude, stored or logged, whatever state the relay is in. If the relay holds no
  call for that conversation, it answers `200` with a spoken line saying nothing was done.
- An unknown or expired `conversation_id` starts a new conversation and returns the new id.
  It is not an error.
- `profile` is optional. Omitted, the turn runs under the caller's first profile. A profile the
  caller's service token may not use, or one that does not exist, is `403` with code
  `unauthorized`, and nothing runs. A relay with no profiles configured ignores the field.
- A conversation keeps the profile it started with. A turn that names another profile on an
  existing conversation starts a new one and returns its id.
- Replay and conversations belong to the caller: another caller's `turn_id` never answers with
  this caller's reply, and another caller's `conversation_id` is treated as unknown.

The response is a single JSON body with no streaming. Clients should allow 60 seconds.

### Errors

Errors are JSON with a 4xx or 5xx status:

```json
{ "error": { "code": "upstream_timeout", "spoken": "Claude took too long to answer. Try again in a moment." } }
```

Read `spoken` aloud when it is present. Decide what to do from `code`, not from the HTTP status:

| `code` | Status | Meaning |
| --- | --- | --- |
| `unauthorized` | 403 | no valid Access assertion, a service token that is not on the allow-list, or a `profile` this caller may not use |
| `bad_request` | 400 (404, 405) | the request could not be understood |
| `upstream_timeout` | 504 | Claude did not answer in time |
| `upstream_error` | 502 | Claude could not be reached |
| `rate_limited` | 429 | too many turns; try again shortly |
| `internal` | 500 | a fault in the relay |

### `POST /v1/conversations/{id}/end`

Forgets a conversation. Answers `204`.

### `GET /healthz`

Answers before any authentication: `{"status": "ok", "version": "...", "commit": "..."}`.

`commit` is the full 40-character commit the relay was built from, and is left out when that is not
known. A native install reads it, on every request, from the first line of the `COMMIT` file beside
the venv the relay runs from. The Docker image has no such file and reports its `RELAY_COMMIT`
variable (the `GIT_COMMIT` build argument). When there is a `COMMIT` file it wins: `RELAY_COMMIT` is
not looked at, even if the file is malformed.

## Running it

With [uv](https://docs.astral.sh/uv/):

```sh
uv sync
cp relay.example.toml relay.toml
vim relay.toml
stty -echo; read -r ANTHROPIC_API_KEY; stty echo; export ANTHROPIC_API_KEY   # typed unseen, kept out of history
uv run hey-claude-relay check-config
uv run hey-claude-relay serve          # 127.0.0.1:8787
curl -s http://127.0.0.1:8787/healthz
```

In Docker (Alpine):

```sh
docker build --build-arg GIT_COMMIT="$(git rev-parse HEAD)" -t hey-claude-relay .
docker run --rm -p 127.0.0.1:8787:8787 --env-file .env \
  -v "$PWD/relay.toml:/config/relay.toml:ro" hey-claude-relay
```

`relay.toml` holds settings; secrets come from the environment (`.env` is gitignored) and are
never written to a file in this repository. `relay.example.toml` documents every key.

| Variable | What it is |
| --- | --- |
| `ANTHROPIC_API_KEY` | the key turns are billed to |
| `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET` | the relay's own Access service token, sent to servers with `auth = "cf-service-token"` |
| the name in a server's `token_env` | that server's bearer token, for `auth = "bearer"` |
| the name in a server's `url_env` | that server's address, when the address is itself a secret (a webhook URL) |
| `RELAY_PASSPHRASE_HASH` | the line printed by `hey-claude-relay hash-passphrase`; needed when a gate requires a passphrase |

## How a turn runs

1. The caller's Access assertion is verified, and a repeated `turn_id` is answered from memory.
2. A new conversation reads the voice prompt and asks each configured server for its tools. It
   keeps both for its whole life, so an edit to either takes effect in the next conversation.
3. Claude is called with the conversation and the tools. When it asks for tools, the relay runs
   them and returns the results, for up to 8 rounds and 45 seconds in all.
4. At either limit the relay asks once more with tools switched off and adds "I ran out of time
   before I could finish." That is a `200`, not an error.
5. The reply is stripped of markdown and returned.

A server that cannot be reached does not fail the turn: its tools are missing, or its calls
come back as errors, and Claude says it could not reach it.

## What a voice may and may not do

Two layers. The servers enforce what an automated caller may do at all (for servers built on
`mcp-server-shared`, the tiers in `MCP_AUTOMATION_TIERS`). The relay adds rules of its own,
because only it knows the caller is a voice in a car. They are code: every tool call Claude asks
for is checked before anything is sent, and nothing Claude reads can change the answer.

- **Tool lists.** Per server, `tools` is an allow-list and `deny` a deny-list, both globs. A tool
  that is not offered is refused even if Claude asks for it by name.
- **Services.** Some servers have one tool that can call anything (Home Assistant's
  `ha_call_service`). `service_from` tells the relay which tool that is and how to read the
  service out of a call, e.g. `{ ha_call_service = "{domain}.{service}" }`. Then:
  - `deny_services` are refused, always.
  - `allow_services`, when set, are the only services allowed. Use it. A deny-list alone is easy
    to walk around: `cover.toggle` is not `cover.open_cover`, `lock.open` is not `lock.unlock`.
  - A call whose service cannot be read (a raw escape hatch, a missing field) is refused.
  - `service_args` lists the other arguments such a call may carry. A call with any argument
    beyond those and the template's own is refused, so a second way of saying what to do
    (`ws_command`) cannot ride along with an allowed service.
  - A server with `service_from` or a gate must have a `tools` list, and a rule that names a tool
    or service that could never match stops startup.
  - Letter case and stray spaces are ignored when matching.
  - Leave tools whose actions are not services (such as `ha_bulk_control`) off the `tools` list:
    these rules cannot see through them.
- **Gates.** A `[[gate]]` names a tool call and the checks it needs. A matching call is held by
  the relay, not run:
  1. `near-home`: the relay asks a server where you are (`[near_home]`). Not near means a spoken
     refusal and no passphrase prompt.
  2. `passphrase`: the reply is "Say your passphrase." with `expect_secret: true`. The next
     message on that conversation is the attempt, whatever it says. It is normalised (case,
     punctuation, spacing, digits as words), compared in constant time with the salted hash in
     `RELAY_PASSPHRASE_HASH`, and goes nowhere else: not to Claude, not into the conversation,
     not into any log at any level. A match runs the held call once. A miss drops it.
  - The held call expires after 30 seconds. A message that arrives later is still swallowed,
    not compared, and answered with "that took too long".
  - "Cancel", "never mind", "stop" or "no" drops the call without counting as a miss.
  - Three misses lock every gated action for 15 minutes.
  - One call can be held per conversation.

- **Profiles.** A `[[caller]]` is one service token and the profiles it may use; a `[[profile]]`
  is the rules for one place (the phone, an office, a room anyone may use). The request names the
  profile, and the caller's token decides which names it may use.
  - A profile only takes away: `servers`, `tools` (`"server.tool"` globs) and `allow_services`
    narrow what the server sections allow, and a profile naming anything they do not allow
    stops startup. On every call both the server's rules and the profile's apply.
  - `gated = "refuse"` refuses any call that matches a gate, with no near-home check and no
    passphrase prompt, so a room speaker can never be asked for the phrase. `gated = "allow"`
    holds it as above. Once a gate exists, every profile must say which.
  - Wrong passphrases are counted per caller: misses on a room speaker do not lock the phone out.
  - A profile may have its own `prompt_file`.
  - Without `[[caller]]` and `[[profile]]` tables the relay behaves as one caller with every rule
    above, as before. Without `[access]`, this machine is the one caller and may use every profile.

What a gate is for: stopping a misheard command, or text inside a tool result, from doing
something that matters. What it is not: protection from someone who has heard the phrase said
in the car. The real credential is the caller's Access service token, and the speech recogniser
hears the phrase too.

To make the hash (the phrase is never an argument, so it does not land in shell history):

```sh
uv run hey-claude-relay hash-passphrase          # or: docker run --rm -it hey-claude-relay hash-passphrase
```

Choose three or more words, no numbers, and nothing you would say in the car for another reason.

Turns are logged one line each: conversation (first eight characters), client, caller, profile
(`-` when none are configured), outcome, rounds, tools and duration. What was said and what was answered are logged only at
`RELAY_LOG_LEVEL=debug`, and a turn marked `secret` is never logged at any level.

Without an `[access]` table the relay serves this machine only: it refuses to start on any
address but loopback, and refuses any request that a proxy forwarded, that is addressed to
another host, or that a web page on another site sent. `--insecure-no-auth` lifts the first
two for a test on a trusted LAN; reach the relay by IP address then, because it still refuses
requests addressed to a host name and cross-site requests.

## Configuration reference

Everything is in `relay.toml` except secrets. An unknown key stops startup. `relay.example.toml`
has every key with comments.

| Key | Default | Meaning |
| --- | --- | --- |
| `model` | `claude-sonnet-5-5` | the Claude model |
| `effort` | `low` | how hard the model thinks: `low`, `medium`, `high`, `xhigh`, `max`; set `"none"` for a model that has no such setting |
| `max_tokens` | `16000` | the most one reply (thinking included) may use |
| `idle_minutes` | `15` | a conversation is forgotten after this long without a turn |
| `max_turns` | `40` | past this many turns a conversation keeps only its newest half |
| `prompt_file` | unset | your own voice prompt, a path beside `relay.toml`; unset uses the prompt that ships with the relay |
| `max_rounds` | `8` | rounds of tool calls in one turn |
| `turn_seconds` | `45` | time for the tool loop of one turn, tool listing included |
| `wrapup_seconds` | `10` | time for the one last call after a limit; with `turn_seconds` it must stay under 58 |
| `claude_seconds` | `30` | the longest one call to Claude may take |
| `list_seconds` | `5` | how long a server gets to list its tools when a conversation starts |
| `tools_ttl_seconds` | `300` | how long a server's tool list is remembered |
| `max_text_chars` | `2000` | a longer `text` is a `bad_request` |
| `turns_per_minute` | `30` | more than this answers `rate_limited` |
| `max_description_chars` | `2000` | a longer tool description is cut there |
| `[access]` `team_domain`, `audiences` | none | the Access application in front of the relay; without the table the relay serves this machine only |
| `[access]` `service_tokens` | none | the service-token client IDs allowed to call the relay, for a config with no `[[caller]]`; use one or the other, not both |
| `[[caller]]` `name`, `token`, `profiles` | none | a service token (its client ID) allowed to call the relay, and the profiles it may use, the first being its default |
| `[[profile]]` `name`, `gated` | none | a rule set a caller may choose; `gated` is `allow` or `refuse`, required once a `[[gate]]` exists |
| `[[profile]]` `servers`, `tools`, `allow_services` | all, all, none | what the profile keeps of the server sections: server names, `"server.tool"` globs, service globs; they can only narrow |
| `[[profile]]` `prompt_file` | the relay's | voice instructions for this profile, a path beside `relay.toml` |
| `[[server]]` `name`, `url`, `auth` | required | an MCP server; `auth` is `cf-service-token`, `bearer` or `none` |
| `[[server]]` `url_env` | none | instead of `url`: the environment variable holding the server's address, for an address that is a secret; set one of `url` and `url_env`, not both |
| `[[server]]` `token_env` | none | with `auth = "bearer"`: the environment variable holding that server's token |
| `[[server]]` `tools`, `deny` | all, none | allow-list and deny-list of tool names (globs) |
| `[[server]]` `timeout_seconds` | `20` | the longest one tool call on that server may take |
| `[[server]]` `service_from`, `allow_services`, `deny_services` | none | see "What a voice may and may not do" |
| `[[gate]]` `server`, `match`, `require` | none | a held action and its checks: `near-home`, `passphrase` |
| `[near_home]` `server`, `tool`, `arguments`, `result_path`, `states` | none | how the relay checks where you are |
| `[gates]` `hold_seconds`, `max_misses`, `lockout_minutes` | `30`, `3`, `15` | timing for gated actions |

Environment (never in a file in git): `ANTHROPIC_API_KEY`, `CF_ACCESS_CLIENT_ID`,
`CF_ACCESS_CLIENT_SECRET`, `RELAY_PASSPHRASE_HASH`, and each server's `token_env` and `url_env` variables. Also
`RELAY_CONFIG`, `RELAY_BIND`, `RELAY_PORT` (where to find the config and where to listen; the
image sets the first and passes `--bind 0.0.0.0 --port 8787`, which win over the other two) and `RELAY_LOG_LEVEL` (`info`, or `debug` to log what was said and answered).

## Deploying

The relay runs natively on Alpine (an LXC container or a VM, under OpenRC) or as one container
on any Docker host. Either way it is published through a Cloudflare tunnel behind its own Access
application. The numbered steps after the two ways in are the ones that need your accounts and
your secrets. Nothing here asks you to put a secret anywhere but the host's secrets file and the
phone app's settings (the smoke test in step 9 reads the phone's token into one shell, unseen).

### Natively on Alpine

On a machine with this repository, build the installer, a single self-extracting script. Then
copy it to the Alpine host and run it there as root. With Proxmox, for container `<CT_ID>`:

```sh
./installer/build.sh
pct push <CT_ID> dist/setup-hey-claude-relay.sh /root/setup-hey-claude-relay.sh
pct exec <CT_ID> -- sh /root/setup-hey-claude-relay.sh
```

The installer is safe to run again; that is also how you upgrade. It:

- adds `python3` and `py3-pip` with apk, then the same `uv` the Docker image uses, which installs
  Python 3.13 and exactly the dependencies in `uv.lock` (Alpine's own Python can be older than
  the relay needs). This step needs PyPI and GitHub; if it fails during an upgrade, the
  previous version goes back in place and is started again;
- runs the relay as the unprivileged user `relay` under OpenRC's `supervise-daemon`;
- copies `relay.example.toml` to `/etc/hey-claude-relay/relay.toml` the first time, and never
  replaces it after that;
- adds any missing setting to `/etc/conf.d/hey-claude-relay` without changing one you have set;
- starts the relay, and adds it to the default runlevel, only once `check-config` passes. On a
  first install that means it stops after installing and lists what to set;
- leaves the app, the init script and the running service alone on a host that ha-deploy has
  adopted (see [Continuous deployment](#continuous-deployment)). There it only refreshes the
  `hey-claude-relay` command, adds missing settings and sets up log rotation.

| Where | What |
| --- | --- |
| `/etc/hey-claude-relay/relay.toml` | the settings; a `prompt_file` goes beside it |
| `/etc/conf.d/hey-claude-relay` | secrets, the listen address (`RELAY_BIND`, `RELAY_PORT`), root only; the steps below call it `.env` |
| `hey-claude-relay` | the command, with the service's settings: `check-config`, `hash-passphrase` |
| `/var/log/hey-claude-relay.log` | the log |
| `/opt/hey-claude-relay`, `/opt/hey-claude-relay-runtime` | the app; uv and its Python |

`RELAY_BIND` starts as the host's LAN address, where a tunnel running elsewhere (or in Docker)
can reach it. Set it to `127.0.0.1` if cloudflared runs on the same host outside Docker. Every
line in the secrets file reaches the relay, so a server's `token_env` is one more line there.
`sh setup-hey-claude-relay.sh --uninstall` removes the app and the service and keeps
`/etc/hey-claude-relay` and the secrets file.

With the native install, the numbered steps change in four places:

| Step | Instead of | Do this |
| --- | --- | --- |
| 3, 5, 6, 7 | `vim .env` | `vim /etc/conf.d/hey-claude-relay` |
| 7 | `docker run --rm -it hey-claude-relay hash-passphrase` | `hey-claude-relay hash-passphrase` |
| 8 | `docker compose run --rm relay check-config` | `hey-claude-relay check-config` |
| 9 | `docker compose up -d` | run the installer again |

### With Docker

On the host, get the code and build the image:

```sh
git clone https://github.com/SDNick484/hey-claude-relay.git && cd hey-claude-relay
docker build --build-arg GIT_COMMIT="$(git rev-parse HEAD)" -t hey-claude-relay .
cp relay.example.toml relay.toml
cp compose.example.yaml compose.yaml
touch .env && chmod 600 .env
```

Each step below puts a value in `relay.toml` (settings) or `.env` (secrets). Open them with
`vim relay.toml` and `vim .env` as you go. `.env` holds `KEY=value` lines with no quotes; a value
containing `$`, `#` or a quote needs care, because Compose treats those specially.

1. **An Access application for the relay.** In Cloudflare Zero Trust, add a self-hosted
   application for the relay's hostname (say `relay.example.com`) with one policy whose action
   is *Service Auth*. Put its AUD tag (shown on the application's overview page) in `[access] audiences` and your team domain
   (`<team>.cloudflareaccess.com`) in `[access] team_domain`.
2. **A service token for the phone.** Create a service token and add it to that policy. Put its
   Client ID (it ends in `.access`) as the `token` of the `phone` `[[caller]]` in `relay.toml`
   (or, with no callers or profiles, in `[access] service_tokens`). Its Client ID and Client
   Secret go into the phone app's settings and nowhere else.
3. **A second service token, for the relay itself.** This is what the relay shows your MCP
   servers. It is not a caller of the relay: never add it to the relay's own Access policy, to a
   `[[caller]]`, or to `[access] service_tokens`. In `.env`:

   ```sh
   CF_ACCESS_CLIENT_ID=<the relay token's Client ID>
   CF_ACCESS_CLIENT_SECRET=<the relay token's Client Secret>
   ```
4. **Admit the relay on each server behind Access.** For every `[[server]]` with
   `auth = "cf-service-token"`:
   - add the relay's token to that server's Access policy (action *Service Auth*);
   - on servers built on `mcp-server-shared`, add its Client ID to `MCP_ALLOWED_SERVICE_TOKENS`,
     and where the relay should do more than read, set
     `MCP_AUTOMATION_TIERS=read,power-off,everyday`. A server only sees a setting its init
     script exports: check that `MCP_AUTOMATION_TIERS` is in the export list.
   - a third-party server (Home Assistant's) has no tiers. There the relay's own `tools`,
     `allow_services`, `deny_services` and `[[gate]]` rules are the control, so set them with care.
5. **A server with its own token.** For `auth = "bearer"`, put that server's token in `.env`
   under the name its `token_env` gives:

   ```sh
   COOKBOOKS_MCP_TOKEN=<that server's token>
   ```

   A server whose address is itself a secret, such as a Home Assistant MCP webhook
   (`https://ha.example.com/api/webhook/mcp_<id>`), takes `url_env = "HA_MCP_URL"` in its
   `[[server]]` instead of `url`, and the address goes in `.env` the same way:

   ```sh
   HA_MCP_URL=<that server's full address>
   ```

   `check-config` names the variable if it is missing or is not an `http://` or `https://`
   address, and never prints its value. `auth = "cf-service-token"` still needs `https://`.
6. **An Anthropic API key.** Turns are billed to it. In `.env`:

   ```sh
   ANTHROPIC_API_KEY=<the key>
   ```
7. **The passphrase**, if a gate requires one. Run this, type the phrase twice (it is not shown),
   and paste the one line it prints into `.env`:

   ```sh
   docker run --rm -it hey-claude-relay hash-passphrase
   ```

   Three or more words, no numbers, and nothing you would say in the car for another reason.
8. **Your configuration.** Finish the two files, then let the relay check them, in the same
   container setup it will run in:

   ```sh
   vim relay.toml      # hosts, servers, service lists, the gate, [near_home]
   vim compose.yaml    # the published address: where the tunnel's route will point
   docker compose run --rm relay check-config
   ```

   `check-config` prints `ok:` and the config path, or one line saying what to fix. It names keys and variables,
   never their values.
9. **Start it, route it, test it.**

   ```sh
   docker compose up -d
   curl -s http://127.0.0.1:8787/healthz     # use the address you published on
   ```

   Add a public hostname to the tunnel (Zero Trust, Networks, Tunnels) from the relay's hostname
   to that address. Then run the smoke test from any machine as the phone would call: with the
   **phone's** token, not the relay's from `.env`. Type the two values unseen so they stay out of
   shell history, and close that shell afterwards:

   ```sh
   export RELAY_URL=https://relay.example.com
   stty -echo; read -r CF_ACCESS_CLIENT_ID; read -r CF_ACCESS_CLIENT_SECRET; stty echo
   export CF_ACCESS_CLIENT_ID CF_ACCESS_CLIENT_SECRET
   sh scripts/smoke.sh
   ```

   Type these lines one at a time, not pasted as one block: each `read` takes the next line you
   type, so a pasted block feeds it the next command instead. `read` only sets a shell variable;
   the `export` line is what lets `smoke.sh` see it, so do not skip it (after an `unset`, it is
   needed again). `env | grep -c '^CF_ACCESS_CLIENT_'` printing `2` confirms both are exported.
   Without them the script sends no credentials, and every request gets Access's `302`.

   It prints one `ok` line per check and sends two real turns to Claude.

To update: `git pull`, then on Alpine build the installer again and run it on the host; with
Docker, build the image again and `docker compose up -d`. An Alpine host can also be updated for you
on every merge: see [Continuous deployment](#continuous-deployment). A restart forgets conversations, held
calls and the lockout, which is by design.

If something is wrong, the log (`/var/log/hey-claude-relay.log` on Alpine, `docker compose logs
relay` with Docker) has one line per turn and one per refusal.
Refusals name the reason (no assertion, an unlisted token, a bad audience) and never the token.

## Continuous deployment

[ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode can build, deploy, verify, and roll
back every green merge to `main` on an Alpine host that already runs the native install. This
repository meets its contract (`docs/contract.md` there):

- **`deploy/app.toml`** is the manifest: the `relay` user, the `hey-claude-relay` service and its init
  script, two Alpine packages, and the build command. The relay keeps its state in memory, so
  `data_dirs` is empty and nothing is snapshotted. Nothing in the file is host specific.
- **`deploy/release/build.sh`** is the build. It runs unprivileged from a read-only export of the
  commit and makes a relocatable venv from the host's own Python (3.13 or later: Alpine 3.24 has 3.14)
  with exactly the dependencies in `uv.lock`. It downloads from PyPI only, never an interpreter.
  ha-deploy installs the result as `/opt/hey-claude-relay/releases/<commit>` with a `COMMIT` file, and
  points `/opt/hey-claude-relay/current` at the running one.
- **One init script for both ways in**, `deploy/hey-claude-relay.initd`. It runs
  `/opt/hey-claude-relay/current/venv/bin/python -m hey_claude_relay serve` when there is a current
  release, and the installer's `/opt/hey-claude-relay/.venv` otherwise. The `hey-claude-relay` command
  chooses the same way.
- **Settings stay where they are.** `/etc/conf.d/hey-claude-relay` and `/etc/hey-claude-relay/relay.toml`
  are never written by a deploy.
- **CI rehearses it.** The `release` job runs `deploy/release/rehearse.sh`: a plain install, then a real
  adopt, deploy, and rollback with ha-deploy pinned to a commit, on the deploy host's Alpine release.

The registry line on the host (`/etc/ha-deploy/projects.conf`), with `<owner>` the GitHub owner and
`<port>` this host's own `RELAY_PORT`:

```
hey-claude-relay name="Hey Claude relay" mode=release repo=<owner>/hey-claude-relay src=/srv/apps/hey-claude-relay dest=/opt/hey-claude-relay service=hey-claude-relay user=relay health=http://127.0.0.1:<port>/healthz checks="release,alpine-install (3.24)"
```

**The relay must listen on loopback.** The deployer checks health on `127.0.0.1`, and the installer
sets `RELAY_BIND` to the host's LAN address, where loopback gets no answer. Set `RELAY_BIND=0.0.0.0`
(the relay refuses that without an `[access]` table), or `127.0.0.1` if cloudflared runs on the same
host outside Docker. Otherwise every deploy fails its health check.

Adopting a host that runs the native install, once:

1. Merge, and wait for CI on `main`.
2. On the host, clone the repository as `deploy`:
   `su -s /bin/sh deploy -c 'git clone https://github.com/<owner>/hey-claude-relay /srv/apps/hey-claude-relay'`.
3. As root, check that the relay will answer on loopback: `vim /etc/conf.d/hey-claude-relay` and set
   `RELAY_BIND` as above. Adopting restarts the relay, which is when it takes effect.
4. As root, add the line above to the registry, with this host's port: `vim /etc/ha-deploy/projects.conf`.
5. Check it, then reload:

   ```sh
   su -s /bin/sh deploy -c 'ha-deploy manifest-check /srv/apps/hey-claude-relay/deploy/app.toml --project hey-claude-relay'
   rc-service ha-deploy reload
   ```
6. Adopt, watching each step:

   ```sh
   su -s /bin/sh deploy -c 'ha-deploy adopt hey-claude-relay --sha "$(git -C /srv/apps/hey-claude-relay rev-parse HEAD)"'
   ```

   Release zero is built from that commit, so it must be one that has `deploy/app.toml`. An install
   older than that cannot be adopted at its own commit, which is why `--sha` names `main` here.
7. Confirm the commit, and that the service still starts at boot:

   ```sh
   curl -s http://127.0.0.1:<port>/healthz
   rc-update show default | grep hey-claude-relay     # if missing: rc-update add hey-claude-relay default
   ```
8. Refresh the `hey-claude-relay` command, so that it runs the current release too:
   `install -m 755 /opt/hey-claude-relay/current/hey-claude-relay.wrapper /usr/local/bin/hey-claude-relay`.
9. Later, once it has run from `current` for a while, remove what the old install left, the Python it
   downloaded included. Do step 8 first: an older command stops working without these files.

   ```sh
   find /opt/hey-claude-relay -mindepth 1 -maxdepth 1 ! -name releases ! -name current -exec rm -rf {} +
   rm -rf /opt/hey-claude-relay-runtime
   hey-claude-relay check-config
   ```

After that, do not run a copy of the installer built before release mode was added: it would move
`/opt/hey-claude-relay` aside, releases and all. One built from a current `main` is safe.

## Adding a Home Assistant speaker

The relay side of a speaker at home: a token of its own, and the profiles it may use. These steps
need your Cloudflare account and your host, so they are yours. The token's secret goes into Home
Assistant's integration settings and nowhere else; never into a file in this repository.

1. **A service token for Home Assistant.** In Cloudflare Zero Trust, create a new service token
   (say "relay home-assistant") and add it to the relay's Access application policy, the one with
   action *Service Auth* from step 1 of "Deploying". In the policy, add the token to the
   Service Token selector under **Include**, next to the phone's. Do not use "Any Access Service
   Token", which would admit every token in the account, the relay's own included, and do not
   put it under **Require**, which needs every selector to match. Keep the Client Secret in your
   password manager until step 6.
2. **Its caller and the profiles.** `vim relay.toml` on the host
   (`/etc/hey-claude-relay/relay.toml` on Alpine) and copy the `[[caller]]` and
   `[[profile]]` tables from `relay.example.toml`:
   - the `phone` caller's `token` is the phone token's Client ID (move it out of
     `[access] service_tokens` and delete that line: one or the other, not both);
   - the `home-assistant` caller's `token` is the new token's Client ID, with
     `profiles = ["office", "shared"]`;
   - keep `gated = "refuse"` on `office` until Home Assistant is known to keep the passphrase out
     of its chat log and pipeline debug history;
   - check that `shared`'s `servers` and `allow_services` are what anyone in that room may do.
3. **Check it.** `hey-claude-relay check-config` on Alpine, `docker compose run --rm relay
   check-config` with Docker. It prints `ok:` or the key to fix.
4. **Deploy.** On Alpine, `rc-service hey-claude-relay restart`. With Docker, `git pull`, build
   the image again as in "Deploying", then `docker compose up -d`.
5. **Smoke test as Home Assistant.** From any machine, with the **Home Assistant** token typed
   unseen as in step 9 of "Deploying":

   ```sh
   export RELAY_URL=https://relay.example.com
   stty -echo; read -r CF_ACCESS_CLIENT_ID; read -r CF_ACCESS_CLIENT_SECRET; stty echo
   export CF_ACCESS_CLIENT_ID CF_ACCESS_CLIENT_SECRET
   sh scripts/smoke.sh --profile shared
   sh scripts/smoke.sh --profile office
   ```

   Both print `All checks passed.` Then, as a check that the token cannot claim more,
   `sh scripts/smoke.sh --profile personal` must fail with `HTTP 403` and the relay's JSON
   `unauthorized`. Close that shell afterwards.

   Type the lines one at a time and keep the `export` (see step 9 of "Deploying"). If every run
   fails with `HTTP 302` already at `/healthz`, Access never accepted the credentials, and the
   relay did not see the request. Check that `env | grep -c '^CF_ACCESS_CLIENT_'` prints `2`,
   then look at the token's **Last Seen** under Service credentials in Zero Trust: "Not Seen
   Yet" means no request has carried a valid pair, whatever the policy says.
6. **Hand the token to Home Assistant.** Its Client ID and Client Secret go into the
   `hey-claude-ha` integration's setup, with the relay's URL, and nowhere else.

## Development

```sh
uv sync
uv run pytest               # no test needs a real server, a real API key or the network
uv run ruff check .
uv run ruff format --check .
uv run mypy
docker run --rm -v "$PWD:/src:ro" alpine:3.24 sh /src/deploy/release/rehearse.sh   # what CI's release job runs
```

The rehearsal tests the commit that is checked out, not uncommitted changes, and needs a plain clone
(in a linked worktree `.git` points outside the mount).

## License

MIT. See [LICENSE](LICENSE).
