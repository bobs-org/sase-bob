"""The world of whole ticks never runs on this machine's own ledger."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bob_sase.ledger import Ledger
from fakes.tick_world import World


@pytest.mark.parametrize("sase_home", [None, "~/.sase"])
def test_a_world_on_the_real_ledger_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sase_home: str | None
) -> None:
    """What a test sees that runs without the sandbox of ``conftest.py``."""

    def connect(*_args: Any, **_values: Any) -> Ledger:
        raise AssertionError("this test opens no ledger")

    monkeypatch.setattr(Ledger, "connect", connect)
    if sase_home is None:
        monkeypatch.delenv("SASE_HOME")
    else:
        monkeypatch.setenv("SASE_HOME", sase_home)
    with pytest.raises(RuntimeError, match="real dispatch ledger"):
        World(tmp_path)
