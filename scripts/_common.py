"""Settings for the CLI scripts: environment variables, optionally from a git-ignored .env."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def load_env(path: Path = ROOT / ".env") -> None:
    """Minimal KEY=VALUE loader; real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


def need(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"set {name} in the environment or in .env (see .env.example)")
    return value


def save_env(values: dict[str, str], path: Path = ROOT / ".env") -> None:
    """Insert or update KEY=VALUE lines in the git-ignored .env file."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(values)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in remaining.items()]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    path.chmod(0o600)
    os.environ.update(values)
