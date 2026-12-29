"""The commit the running relay was built from, for ``GET /healthz``.

Both native installs put a ``COMMIT`` file beside the venv the relay runs from: the installer in
``/opt/hey-claude-relay``, and ha-deploy's release mode in ``/opt/hey-claude-relay/releases/<sha>``.
Line 1 is the full commit; line 2, ``owner/name``, is not reported. The Docker image has no such
file and sets ``RELAY_COMMIT`` instead.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_MAX_BYTES = 512  # a commit and a repo name; more than this is some other file


def commit_file() -> Path:
    """Where this process's ``COMMIT`` is: beside its venv. Call it once, at startup.

    Resolved then, so a relay started through ``/opt/hey-claude-relay/current`` keeps naming the
    release it started from after ``current`` moves on. Only the file's content is read per request.
    """
    return Path(sys.prefix).resolve().parent / "COMMIT"


def read_commit(path: Path) -> str | None:
    """The commit in ``path``, or ``RELAY_COMMIT`` when there is no such file. None unless it is a full SHA.

    A file that is there but unusable is not made up for by the variable: that would name some
    other build.
    """
    try:
        with path.open("rb") as file:
            commit = file.read(_MAX_BYTES).split(b"\n", 1)[0].decode("ascii", "replace")
    except FileNotFoundError:
        commit = os.environ.get("RELAY_COMMIT", "")
    except OSError:
        return None
    return commit if _FULL_SHA.fullmatch(commit) else None
