"""Local approvals for interpreter paths supplied by a project."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import platformdirs

from pdm import termui
from pdm.utils import atomic_open_for_write

TRUST_ROOT = Path(platformdirs.user_data_dir("pdm")) / "trusted-interpreters"


def _record(root: Path, python: Path) -> Path | None:
    # Look up the exact path before following any project-provided links.
    # Resolving the interpreter here would also trust arbitrary aliases to it.
    if not python.is_absolute() or python.drive.startswith("\\\\"):
        return None
    root = root.resolve()
    if TRUST_ROOT.resolve().is_relative_to(root):
        return None
    key = os.fsencode(root) + b"\0" + os.fsencode(python)
    return TRUST_ROOT / hashlib.sha256(key).hexdigest()


def _fingerprint(root: Path, python: Path) -> str:
    def identity(path: Path) -> tuple[int, ...]:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    # A venv may use a copy or a symlink. Check both the actual executable
    # and the environment it starts in, even if the executable is unchanged.
    project = root.stat()
    scripts = python.parent.stat()
    configs = (python.parent / "pyvenv.cfg", python.parent.parent / "pyvenv.cfg")
    return json.dumps(
        [
            project.st_dev,
            project.st_ino,
            str(python.resolve(strict=True)),
            identity(python),
            scripts.st_dev,
            scripts.st_ino,
            *(identity(cfg) if cfg.exists() else None for cfg in configs),
        ]
    )


def is_trusted_python(root: Path, python: Path) -> bool:
    try:
        record = _record(root, python)
        if record is None or record.is_symlink():
            return False
        approved = record.read_text(encoding="utf-8")
        return approved == _fingerprint(root, python)
    except (OSError, ValueError, RuntimeError):
        # Missing, broken or cyclic paths cannot establish trust.
        return False


def remember_python(root: Path, python: Path) -> None:
    """Remember a selection made by PDM or explicitly by the user."""
    try:
        record = _record(root, python)
        if record is None or not python.is_file():
            return
        with atomic_open_for_write(record) as f:
            f.write(_fingerprint(root, python))
    except (OSError, ValueError, RuntimeError) as exc:
        termui.logger.warning("Failed to remember interpreter %s: %s", python, exc)
