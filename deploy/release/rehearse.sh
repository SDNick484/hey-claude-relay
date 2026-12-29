#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a
# throwaway Alpine container of the deploy host's release.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/deploy/release/rehearse.sh
#
# It installs ha-deploy (pinned below), then:
#   0. builds the one-file installer, runs it, configures the relay with placeholders and starts it,
#      with a marker in its settings (/etc/conf.d/hey-claude-relay) and in its configuration
#      (/etc/hey-claude-relay/relay.toml); /healthz reports the commit under test (A)
#   1. adopts the running install into release mode at A: `ha-deploy manifest-check` passes, the
#      build runs unprivileged, the service restarts from /opt/hey-claude-relay/current, /healthz
#      reports A, and both markers survive
#   2. deploys a second commit (B) and sees /healthz report B, and the relay running B
#   3. deploys a commit that cannot start (C) and sees the deployer put B back by itself
#   4. removes what the installer left (the old app, and the Python it downloaded) and checks that
#      the service and the hey-claude-relay command still work
#   5. runs the installer again and checks that it leaves the releases and the service alone
# Prints "ALL OK" last. It tests the commit that is checked out (HEAD), not uncommitted changes.
# What it cannot show: OpenRC as PID 1 (installer/e2e.sh has that), the real network, and the real
# settings. Placeholders only: nothing here reaches Claude, Cloudflare, or an MCP server.
set -eu

# The ha-deploy commit this was written against (docs/contract.md, schema 1). Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=0937d9738b5f4f50d03361e2a17309cc462715c3

ID=hey-claude-relay
SERVICE=hey-claude-relay
SVC_USER=relay
PKG=hey_claude_relay
DEST=/opt/hey-claude-relay
RUNTIME=/opt/hey-claude-relay-runtime
CLI=/usr/local/bin/hey-claude-relay
CONF=/etc/conf.d/hey-claude-relay
TOML=/etc/hey-claude-relay/relay.toml
LOG=/var/log/hey-claude-relay.log
HEALTH=http://127.0.0.1:8787/healthz
CHECKOUT=/srv/apps/hey-claude-relay
ORIGIN=/srv/origin/hey-claude-relay.git
WORK=/srv/origin/work
SETUP=/tmp/app/dist/setup-hey-claude-relay.sh
STATE=/var/lib/ha-deploy-status/$ID.json

step() { printf '\n==== %s\n' "$*"; }
dump() {
	# shellcheck disable=SC2012  # newest two by mtime; the deployer names these logs
	for f in $(ls -t /var/log/ha-deploy/$ID/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	for f in "$LOG" "$STATE"; do
		[ -f "$f" ] && { printf '\n---- %s\n' "$f"; tail -n 30 "$f"; }
	done
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
health_commit() {
	curl -s -m 5 "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit", ""))' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 150); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
# The running relay's pid, from /proc: busybox ps cuts long command lines short. The supervisor's
# own command line holds the relay's arguments too, so match on the interpreter coming first.
server_pid() {
	for d in /proc/[0-9]*; do
		if tr '\0' ' ' <"$d/cmdline" 2>/dev/null | grep -q "^[^ ]*/bin/python -m $PKG serve"; then
			echo "${d#/proc/}"
			return 0
		fi
	done
	return 0
}
# The relay runs as its own user, with the interpreter $1.
runs() {
	pid=$(server_pid)
	[ -n "$pid" ] || fail "the relay is not running, expected $1"
	exe=$(tr '\0' '\n' <"/proc/$pid/cmdline" | sed -n 1p)
	[ "$exe" = "$1" ] || fail "the relay runs '$exe', expected $1"
	[ "$(stat -c %U "/proc/$pid")" = $SVC_USER ] || fail "the relay runs as $(stat -c %U "/proc/$pid")"
}
# ... and from release $1, which current points at.
runs_release() {
	[ "$(readlink -f $DEST/current)" = "$DEST/releases/$1" ] || fail "current points at $(readlink -f $DEST/current)"
	runs "$DEST/current/venv/bin/python"
	cwd=$(su -s /bin/sh $SVC_USER -c "readlink /proc/$(server_pid)/cwd" 2>/dev/null) || cwd=unknown
	[ "$cwd" = "$DEST/releases/$1" ] || fail "the relay runs in $cwd, expected releases/$1"
}
markers_intact() {
	grep -q '^# rehearsal marker$' $CONF || fail "$1 lost the marker in $CONF"
	grep -q '^# rehearsal marker$' $TOML || fail "$1 lost the marker in $TOML"
	[ "$(settings_print)" = "$SETTINGS" ] || fail "$1 changed $CONF or $TOML"
}
settings_print() { sha256sum $CONF $TOML; stat -c '%n %a %U:%G' $CONF $TOML; }
# Everything about the releases that the installer must not change.
releases_print() {
	readlink $DEST/current
	find $DEST/releases -exec stat -c '%n %F %s %Y %a %U:%G' {} + | sort
}
# What is in /opt/hey-claude-relay, as one line: "current releases " once the old install is gone.
dest_holds() { find $DEST -mindepth 1 -maxdepth 1 | sed "s#^$DEST/##" | sort | tr '\n' ' '; }

step "What the host already has: OpenRC, git, curl"
apk add --no-cache openrc git curl python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# service `need`s) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc /etc/logrotate.d && touch /run/openrc/softlevel

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || { cat /tmp/ha-deploy-install.log; fail "ha-deploy's install.sh failed"; }

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory=/src -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/src/$PKG/__init__.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >$WORK/src/$PKG/__main__.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
# Root fetches each commit itself, from the registry's repo= on GitHub, where B and C (and in a pull
# request A) do not exist. In this container that address is the local origin: the fetch, and the
# refusal of a commit that is not on main, stay the deployer's own.
cat >/etc/gitconfig <<GIT
[url "file://$ORIGIN"]
	insteadOf = https://github.com/SDNick484/hey-claude-relay.git
[safe]
	directory = $ORIGIN
GIT
echo "A=$A B=$B C=$C"

step "0. the plain install (dist/setup-hey-claude-relay.sh), running, with a marker in both settings files"
cp -R /src /tmp/app # the installer is built into dist/, and /src is read-only
sh /tmp/app/installer/build.sh
sh $SETUP >/tmp/setup-0.log 2>&1 || { cat /tmp/setup-0.log; fail "the installer failed"; }
grep -q "NOT started" /tmp/setup-0.log || fail "an unconfigured relay was started"
# The placeholders CI's docker job uses. The deployer reads /healthz on loopback, and the installer's
# RELAY_BIND is this machine's own address: the one setting an owner has to look at before adopting.
sed -i -e "s/^ANTHROPIC_API_KEY=\$/ANTHROPIC_API_KEY=placeholder-not-a-real-key/" \
	-e "s/^CF_ACCESS_CLIENT_ID=\$/CF_ACCESS_CLIENT_ID=placeholder.access/" \
	-e "s/^CF_ACCESS_CLIENT_SECRET=\$/CF_ACCESS_CLIENT_SECRET=placeholder-not-a-real-secret/" \
	-e "s/^RELAY_BIND=.*/RELAY_BIND=0.0.0.0/" $CONF
echo "COOKBOOKS_MCP_TOKEN=placeholder-not-a-real-token" >>$CONF
hash=$(printf 'a throwaway phrase for ci\n' | $CLI hash-passphrase | cut -d= -f2-)
sed -i "s/^RELAY_PASSPHRASE_HASH=\$/RELAY_PASSPHRASE_HASH=$hash/" $CONF
echo '# rehearsal marker' >>$CONF
echo '# rehearsal marker' >>$TOML
SETTINGS=$(settings_print)
sh $SETUP >/tmp/setup-1.log 2>&1 || { cat /tmp/setup-1.log; fail "the installer's second run failed"; }
wait_commit "$A" || { cat /tmp/setup-1.log; fail "the plain install does not report A on $HEALTH ('$(health_commit)')"; }
runs "$DEST/.venv/bin/python"
[ "$(cat $DEST/COMMIT)" = "$(printf '%s\nSDNick484/hey-claude-relay' "$A")" ] || fail "$DEST/COMMIT is not A and the repo"
cmp -s /etc/init.d/$SERVICE $DEST/deploy/hey-claude-relay.initd || fail "/etc/init.d/$SERVICE is not the tracked one"
markers_intact "the installer"
# A host installed before release mode has an init script and a command that know only the plain
# layout. Adopting replaces the first; the second is a step of its own (README).
echo '# rehearsal: an older init script' >>/etc/init.d/$SERVICE
sed -i '/current/d; s/^\[ -x .* || //' $CLI
if grep -q current $CLI || ! $CLI check-config; then fail "could not write the older command"; fi
ok "the installer's service runs from $DEST/.venv and reports A"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="Hey Claude relay" mode=release repo=SDNick484/hey-claude-relay src=$CHECKOUT dest=$DEST service=$SERVICE user=$SVC_USER health=$HEALTH checks="release,alpine-install (3.24)"
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml" || fail "deploy/app.toml is not a valid manifest"
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" || fail "deploy/app.toml is outside the registry pins"
as_deploy "ha-deploy adopt $ID --sha $A" || fail "adopt failed"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
runs_release "$A"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
markers_intact adopt
grep -q "building $ID .* as deploy-build-$ID: " /var/log/ha-deploy/$ID/*-adopt.log || fail "the build did not run as deploy-build-$ID"
[ "$(sed -n 1p $DEST/current/COMMIT)" = "$A" ] || fail "COMMIT in the release is not A"
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/hey-claude-relay.initd || fail "adopt did not install the release's init script"
"$DEST/current/venv/bin/python" -c 'import sys; sys.exit(sys.base_prefix != "/usr")' || fail "the release does not run on Alpine's Python"
ok "adopted: the relay runs releases/A on $("$DEST/current/venv/bin/python" --version), health reports A, and both markers survive"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
runs_release "$B"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] || fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
markers_intact "the deploy of B"
ok "deployed B: health reports B, and the relay runs releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
runs_release "$B"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
markers_intact "the rollback"
ok "C was rolled back: health reports B, the relay runs releases/B, C is marked bad, and both markers survive"

step "4. without what the installer left: a restart, and the hey-claude-relay command"
install -m 755 $DEST/current/hey-claude-relay.wrapper $CLI
find $DEST -mindepth 1 -maxdepth 1 ! -name releases ! -name current -exec rm -rf {} +
rm -rf $RUNTIME
[ "$(dest_holds)" = "current releases " ] || fail "$DEST holds: $(dest_holds)"
rc-service $SERVICE restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
runs_release "$B"
[ "$($CLI check-config)" = "ok: $TOML" ] || fail "hey-claude-relay check-config does not work without the old install"
code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H 'content-type: application/json' \
	-d '{"turn_id":"rehearsal","text":"hello"}' "${HEALTH%/healthz}/v1/turn")
[ "$code" = 403 ] || fail "a turn without credentials answered $code, not 403"
ok "the service and the command need only $DEST/current"

step "5. the installer again, on the adopted host"
before=$(releases_print)
pid=$(server_pid)
sh $SETUP >/tmp/setup-5.log 2>&1 || { cat /tmp/setup-5.log; fail "the installer failed on an adopted host"; }
grep -q 'deployed by ha-deploy' /tmp/setup-5.log || { cat /tmp/setup-5.log; fail "the installer did not say the relay is deployed by ha-deploy"; }
[ "$(releases_print)" = "$before" ] && [ "$(dest_holds)" = "current releases " ] || fail "the installer changed $DEST"
[ ! -e $DEST.old ] && [ ! -e $RUNTIME ] || fail "the installer left $DEST.old or $RUNTIME"
[ "$(server_pid)" = "$pid" ] || fail "the installer restarted the relay"
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/hey-claude-relay.initd || fail "the installer replaced the init script"
cmp -s $CLI $DEST/current/hey-claude-relay.wrapper || fail "the installer did not refresh $CLI"
wait_commit "$B" || fail "after the installer health reports '$(health_commit)', expected B"
markers_intact "the installer, on an adopted host,"
! grep -q placeholder "$LOG" || fail "a secret reached the log"
ok "the installer left the releases, the init script, the settings, and the running relay alone"

rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'
