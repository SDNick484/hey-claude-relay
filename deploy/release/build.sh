#!/bin/sh
# Build one release for ha-deploy's release mode (deploy/app.toml names this as `build`).
#
# ha-deploy runs it as the unprivileged user deploy-build-<project>, in a read-only export of the
# commit (no .git), with only PATH, HOME, HADEPLOY_OUT, and HADEPLOY_SHA set. Everything the relay
# needs to run goes into $HADEPLOY_OUT, which ha-deploy installs as
# /opt/hey-claude-relay/releases/<sha> and stamps with COMMIT (what /healthz reports). The output is
# the venv and the hey-claude-relay command's wrapper; this script must not write COMMIT itself.
#
# Unlike the installer and the Docker image, it uses the host's own Python: a release build may use
# the network for package indexes only, so uv is never allowed to download an interpreter.
#
# The release has to work from a different path than it was built in:
#   - `venv --copies`: a default venv links bin/python3 to /usr/bin/python3, a link that leaves
#     the tree, which ha-deploy refuses.
#   - the init script and the wrapper run `python -m hey_claude_relay`, never the console script:
#     its first line is the interpreter's build-time path.
# It starts nothing, so nothing outlives it.
set -eu
: "${HADEPLOY_OUT:?run by ha-deploy, or set HADEPLOY_OUT to an empty directory}"

# The uv the Docker image and the installer use: one pin, in the Dockerfile.
uv_version=$(sed -n 's|.*ghcr\.io/astral-sh/uv:\([0-9.]*\)@.*|\1|p' Dockerfile | head -n1)
[ -n "$uv_version" ] || { echo "build.sh: no uv version found in Dockerfile" >&2; exit 1; }

# setuptools writes build/ and *.egg-info beside the sources, and the export is read-only: build
# from a copy.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/src"
cp -R pyproject.toml uv.lock LICENSE src "$work/src/"
chmod -R u+w "$work/src"

python3 -m venv "$work/uv"
"$work/uv/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir "uv==$uv_version"

# The exact tree in uv.lock, with its hashes, and the relay itself, into the release's venv.
python3 -m venv --copies "$HADEPLOY_OUT/venv"
export UV_PYTHON_DOWNLOADS=never UV_PYTHON_PREFERENCE=only-system UV_LINK_MODE=copy UV_NO_PROGRESS=1
UV_CACHE_DIR="$work/cache" UV_PROJECT_ENVIRONMENT="$HADEPLOY_OUT/venv" \
  "$work/uv/bin/uv" sync --project "$work/src" --locked --no-dev --no-editable --quiet

# The relay cannot write to its release, so its bytecode has to be there already. ha-deploy copies
# files without their times: bytecode that is checked by time (the default) would never be used.
"$HADEPLOY_OUT/venv/bin/python" -m compileall -q -f --invalidation-mode unchecked-hash "$HADEPLOY_OUT/venv/lib"

# A dependency that does not load on this host stops the deploy here, before anything is switched.
"$HADEPLOY_OUT/venv/bin/python" -c 'import hey_claude_relay.app, uvicorn'

install -m 0755 deploy/hey-claude-relay.wrapper "$HADEPLOY_OUT/hey-claude-relay.wrapper"
