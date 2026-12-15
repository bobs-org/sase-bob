"""Shared pytest isolation and the fake ``bob`` fixture."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_bob import FakeBob, FakeCli


@pytest.fixture(autouse=True)
def _isolate(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never touch the real ~/.sase or the live Bob vault.

    ``SASE_HOME`` points at a throwaway dir (sase refuses the real state home
    under tests), and ``BOB_DIR`` points at an empty fixture vault.
    ``SASE_PYTEST_SANDBOX_DIR`` is where sase's own pytest guard sends the
    temp files its macro loader writes.
    """
    monkeypatch.setenv("SASE_HOME", str(tmp_path_factory.mktemp("sase-home")))
    monkeypatch.setenv(
        "SASE_PYTEST_SANDBOX_DIR", str(tmp_path_factory.mktemp("sase-sandbox"))
    )
    monkeypatch.setenv("BOB_DIR", str(tmp_path_factory.mktemp("vault")))


@pytest.fixture
def vault() -> Path:
    import os

    return Path(os.environ["BOB_DIR"])


@pytest.fixture
def fake_bob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBob]:
    """A recorded-JSON ``bob`` first on PATH (no rules until you add some)."""
    fake = FakeBob(tmp_path / "fake-bob")
    env = fake.env()
    for key in ("PATH", "FAKE_BOB_SCENARIO", "FAKE_BOB_LOG"):
        monkeypatch.setenv(key, env[key])
    yield fake


@pytest.fixture
def use_config(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    """Make ``load_config()`` return a given ``bob_sase:`` block.

    The CLI otherwise asks the installed sase for the merged config, which
    would read the developer's own ~/.config/sase/sase.yml.
    """
    from bob_sase import config

    def install(block: Any) -> None:
        def fake_load(root: Mapping[str, Any] | None = None) -> config.BobSaseConfig:
            return config.parse_config(block, source="test config")

        monkeypatch.setattr(config, "load_config", fake_load)

    install(None)
    return install


def _prepend_path(monkeypatch: pytest.MonkeyPatch, fake: FakeCli) -> None:
    import os

    current = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", os.pathsep.join([str(fake.bin_dir), current]))


@pytest.fixture
def fake_sase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCli:
    """A recorded-JSON ``sase`` first on PATH (no rules until you add some)."""
    fake = FakeCli(tmp_path / "fake-sase", "sase")
    _prepend_path(monkeypatch, fake)
    return fake


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCli:
    """A recorded ``gh`` first on PATH, so tests never reach GitHub."""
    fake = FakeCli(tmp_path / "fake-gh", "gh")
    _prepend_path(monkeypatch, fake)
    return fake
