"""Filesystem locations bob-sase reports on (it never writes the vault)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

#: bob's own fallback when ``BOB_DIR`` is unset.
DEFAULT_VAULT_DIR = "~/bob"


def vault_dir(env: Mapping[str, str] | None = None) -> Path:
    """The Bob vault root bob will use: ``$BOB_DIR``, else ``~/bob``."""
    source = os.environ if env is None else env
    raw = source.get("BOB_DIR", "").strip() or DEFAULT_VAULT_DIR
    return Path(raw).expanduser()


__all__ = ["DEFAULT_VAULT_DIR", "vault_dir"]
