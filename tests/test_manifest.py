"""deploy/app.toml and what it names, checked offline against ha-deploy's contract (docs/contract.md
in SDNick484/ha-deploy). CI's `release` job runs the deployer's own check and a real deploy.
"""

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "deploy/app.toml").read_text(encoding="utf-8")
MANIFEST = tomllib.loads(TEXT)
BUILD = (ROOT / "deploy/release/build.sh").read_text(encoding="utf-8")
REHEARSE = (ROOT / "deploy/release/rehearse.sh").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
SCHEMA_1 = {
    "schema",
    "service_user",
    "services",
    "init_scripts",
    "apk_packages",
    "data_dirs",
    "snapshot_exclude",
    "build",
    "migrate",
    "cron",
    "health_timeout_s",
    "ignore_paths",
}


def test_the_manifest_has_only_fields_of_schema_1():
    assert set(MANIFEST) <= SCHEMA_1
    assert MANIFEST["schema"] == 1


def test_the_service_and_its_user():
    assert MANIFEST["service_user"] == "relay"
    assert MANIFEST["services"] == ["hey-claude-relay"]
    assert MANIFEST["init_scripts"] == {"hey-claude-relay": "deploy/hey-claude-relay.initd"}
    initd = (ROOT / "deploy/hey-claude-relay.initd").read_text(encoding="utf-8")
    assert 'command_user="relay:relay"' in initd


def test_the_relay_is_stateless():
    # Conversations, replayed turns and lockouts live in memory: nothing to snapshot or migrate.
    assert MANIFEST["data_dirs"] == []
    assert not {"snapshot_exclude", "migrate", "cron"} & set(MANIFEST)


def test_the_build_is_an_argv_that_names_a_script_in_the_repo():
    assert MANIFEST["build"] == ["sh", "deploy/release/build.sh"]


def test_nothing_the_release_is_made_of_is_ignored():
    ignored = MANIFEST["ignore_paths"]
    for path in ignored:
        assert (ROOT / path).exists(), f"{path} is not in the repo"
        assert not path.startswith("/") and not path.endswith("/") and ".." not in path and "//" not in path
    made_of = [
        "pyproject.toml",
        "uv.lock",
        "LICENSE",
        "src/hey_claude_relay/app.py",
        "deploy/app.toml",
        "deploy/hey-claude-relay.initd",
        "deploy/hey-claude-relay.wrapper",
        "deploy/release/build.sh",
    ]
    for path in made_of:
        assert (ROOT / path).exists(), path
        assert not any(path == i or path.startswith(f"{i}/") for i in ignored), path


def test_the_manifest_is_generic():
    assert not re.search(r"https?://(?!github\.com/SDNick484/ha-deploy)|\b\d{1,3}(\.\d{1,3}){3}\b", TEXT)
    assert not re.search(r"(?i)token|secret|api_key|password", TEXT)


@pytest.mark.parametrize("script", ["build.sh", "rehearse.sh"])
def test_the_release_scripts_are_valid_sh(script):
    subprocess.run(["sh", "-n", str(ROOT / "deploy/release" / script)], check=True)


def test_the_build_never_downloads_an_interpreter_and_is_relocatable():
    assert 'python3 -m venv --copies "$HADEPLOY_OUT/venv"' in BUILD
    assert "UV_PYTHON_DOWNLOADS=never" in BUILD
    assert "--locked" in BUILD and "--no-dev" in BUILD and "--no-editable" in BUILD
    # ha-deploy copies files without their times, so bytecode checked by time would never be used.
    assert "--invalidation-mode unchecked-hash" in BUILD
    assert not re.search(r">\s*\"?\$HADEPLOY_OUT/COMMIT", BUILD)  # the deployer writes it


def test_the_build_uses_the_image_s_uv(tmp_path):
    line = next(line for line in BUILD.splitlines() if line.startswith("uv_version="))
    found = subprocess.run(
        ["sh", "-c", f'{line}\necho "$uv_version"'], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    image = re.search(r"ghcr\.io/astral-sh/uv:([0-9.]+)@", (ROOT / "Dockerfile").read_text()).group(1)
    assert found == image


def test_ci_rehearses_a_release_with_a_pinned_deployer_on_the_host_s_alpine():
    job = re.search(r"^  release:\n(.*?)(?=^  \S|\Z)", CI, re.M | re.S).group(1)
    assert "deploy/release/rehearse.sh" in job and '"$PWD:/src:ro"' in job
    image = re.search(r"alpine:3\.24@sha256:[0-9a-f]{64}", job).group(0)
    assert f"image: {image}" in CI  # the same image as alpine-install's
    assert re.search(r"^HA_DEPLOY_SHA=[0-9a-f]{40}$", REHEARSE, re.M)


def test_the_registry_line_names_checks_that_exist():
    """A name in checks= that no job has would keep every commit waiting (ci_missing)."""
    checks = re.search(r'^hey-claude-relay name=.* checks="([^"]+)"$', README, re.M).group(1).split(",")
    assert checks == ["release", "alpine-install (3.24)"]
    assert "name: alpine-install (${{ matrix.alpine }})" in CI and 'alpine: "3.24"' in CI
