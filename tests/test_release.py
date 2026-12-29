"""The commit /healthz reports: the COMMIT file beside the running release, or the image's RELAY_COMMIT."""

import subprocess
import sys

import pytest

from conftest import client_for
from hey_claude_relay.app import create_app
from hey_claude_relay.release import commit_file

A = "0123456789abcdef0123456789abcdef01234567"
B = "89abcdef0123456789abcdef0123456789abcdef"


@pytest.fixture
def release(tmp_path, monkeypatch):
    """A release directory as ha-deploy lays it out, with this process running from its venv."""
    tree = tmp_path / "releases" / A
    (tree / "venv").mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(tree / "venv"))
    monkeypatch.delenv("RELAY_COMMIT", raising=False)
    return tree


async def healthz(app) -> dict:
    async with client_for(app) as c:
        r = await c.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["version"]
    return r.json()


async def test_healthz_reports_the_commit_file_and_reads_it_on_every_request(release, cfg, secrets):
    app = create_app(cfg, secrets)
    assert "commit" not in await healthz(app)
    (release / "COMMIT").write_text(f"{A}\nexample/hey-claude-relay\n")
    assert (await healthz(app))["commit"] == A
    (release / "COMMIT").write_text(f"{B}\n")
    assert (await healthz(app))["commit"] == B


async def test_healthz_answers_without_a_commit(release, cfg, secrets):
    assert set(await healthz(create_app(cfg, secrets))) == {"status", "version"}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "\n",
        "0123abc\n",
        f"{A}-dirty\nexample/hey-claude-relay\n",
        f"{A.upper()}\n",
        f"{A}0\n",
        f" {A}\n",
        f"example/hey-claude-relay\n{A}\n",
        "<script>\n",
        "unknown\n",
        "é" * 40,
    ],
)
async def test_a_malformed_commit_file_is_left_out_and_nothing_stands_in_for_it(
    release, monkeypatch, cfg, secrets, content
):
    monkeypatch.setenv("RELAY_COMMIT", B)
    (release / "COMMIT").write_text(content, encoding="utf-8")
    assert "commit" not in await healthz(create_app(cfg, secrets))


async def test_an_unreadable_commit_file_is_left_out(release, monkeypatch, cfg, secrets):
    monkeypatch.setenv("RELAY_COMMIT", B)
    (release / "COMMIT").mkdir()
    assert "commit" not in await healthz(create_app(cfg, secrets))


async def test_the_docker_image_reports_relay_commit(release, monkeypatch, cfg, secrets):
    app = create_app(cfg, secrets)
    monkeypatch.setenv("RELAY_COMMIT", B)
    assert (await healthz(app))["commit"] == B
    for malformed in ("0123abc", "<script>", B.upper(), f"{B}\n", ""):
        monkeypatch.setenv("RELAY_COMMIT", malformed)
        assert "commit" not in await healthz(app), malformed


async def test_the_commit_file_wins_over_relay_commit(release, monkeypatch, cfg, secrets):
    monkeypatch.setenv("RELAY_COMMIT", B)
    (release / "COMMIT").write_text(f"{A}\nexample/hey-claude-relay\n")
    assert (await healthz(create_app(cfg, secrets)))["commit"] == A


async def test_a_running_relay_keeps_naming_its_own_release_when_current_moves_on(
    release, tmp_path, monkeypatch, cfg, secrets
):
    """Otherwise the old process would report the new commit, and a deploy that never restarted would look done."""
    newer = tmp_path / "releases" / B
    (newer / "venv").mkdir(parents=True)
    (release / "COMMIT").write_text(f"{A}\n")
    (newer / "COMMIT").write_text(f"{B}\n")
    current = tmp_path / "current"
    current.symlink_to(release)
    monkeypatch.setattr(sys, "prefix", str(current / "venv"))
    app = create_app(cfg, secrets)
    current.unlink()
    current.symlink_to(newer)
    assert (await healthz(app))["commit"] == A


def test_the_commit_file_is_beside_the_venv(release):
    assert commit_file() == release.resolve() / "COMMIT"


def test_python_m_hey_claude_relay_is_the_command():
    out = subprocess.run(
        [sys.executable, "-m", "hey_claude_relay", "--help"], capture_output=True, text=True, timeout=60, check=True
    ).stdout
    assert out.startswith("usage: hey-claude-relay ") and "serve" in out and "check-config" in out
