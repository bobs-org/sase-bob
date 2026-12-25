"""Shared pytest isolation and the fake ``bob`` fixture."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_bob import FakeBob, FakeCli


@pytest.fixture(autouse=True)
def _isolate(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Never touch the real ~/.sase or the live Bob vault.

    ``SASE_HOME`` points at a throwaway dir (sase refuses the real state home
    under tests), and ``BOB_DIR`` points at an empty fixture vault.
    ``SASE_PYTEST_SANDBOX_DIR`` is where sase's own pytest guard sends the
    temp files its macro loader writes.

    These are not set through the test's own ``monkeypatch``: a test that undoes its
    patches would then go on in the real home.
    """
    with pytest.MonkeyPatch.context() as sandbox:
        sandbox.setenv("SASE_HOME", str(tmp_path_factory.mktemp("sase-home")))
        sandbox.setenv(
            "SASE_PYTEST_SANDBOX_DIR", str(tmp_path_factory.mktemp("sase-sandbox"))
        )
        sandbox.setenv("BOB_DIR", str(tmp_path_factory.mktemp("vault")))
        yield


@pytest.fixture(autouse=True)
def _section_fields(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the section probe, so no test depends on which sase is installed.

    Unit tests draft the way a current sase makes the bridge draft. Tests of
    the older layout ask for ``no_section_fields``. ``contract`` and ``e2e``
    tests keep the real probe, because they run the installed sase.
    """
    from bob_sase import sase_api

    if any(request.node.get_closest_marker(name) for name in ("contract", "e2e")):
        return
    monkeypatch.setattr(sase_api, "task_type_sections_available", lambda: True)


@pytest.fixture(autouse=True)
def _no_bead_cancels(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Play a sase that cannot stop a canceled bead's agents.

    A test of canceled tasks passes a ``FakeBeadCancels`` instead. ``contract``
    and ``e2e`` tests keep the real probe, because they run the installed sase.
    """
    from bob_sase import sase_api

    if any(request.node.get_closest_marker(name) for name in ("contract", "e2e")):
        return
    monkeypatch.setattr(sase_api, "bead_cancel_available", lambda: False)


@pytest.fixture
def no_section_fields(_section_fields: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Draft as if the installed sase predates section fields."""
    from bob_sase import sase_api

    monkeypatch.setattr(sase_api, "task_type_sections_available", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_bead_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never lease a real machine-owned bead store from a test.

    The dispatch tick defaults to :class:`bob_sase.sase_api.SaseBeads`; a test
    that forgot to pass a fake must fail closed instead of drafting a bead in
    a live project store. Contract tests that exercise the lease path patch
    in their own fake store.
    """
    import functools

    import sase.bead.background_store as background_store

    real = background_store.writable_bead_store_for_machine

    @functools.wraps(real)  # keeps the real signature for contract tests
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tests never lease a real bead store")

    monkeypatch.setattr(background_store, "writable_bead_store_for_machine", refuse)


@pytest.fixture(autouse=True)
def _no_real_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never post a real SASE notification from a test.

    Harvest defaults to :class:`bob_sase.sase_api.SaseNotifier`; a test that
    forgot a fake notifier must fail closed instead of writing the inbox.
    """
    import functools

    import sase.notifications.store as store

    real = store.upsert_notification

    @functools.wraps(real)
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tests never post a real notification")

    monkeypatch.setattr(store, "upsert_notification", refuse)


@pytest.fixture(autouse=True)
def _no_real_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never submit a real ``sase bead work`` launch from a test.

    The launch gate defaults to :class:`bob_sase.sase_api.SaseLauncher`; a test
    that forgot a fake launcher must fail closed instead of starting a worker.
    """
    import functools

    import sase.bead.task_launch as task_launch

    real = task_launch.submit_task_launch_for_project

    @functools.wraps(real)  # keeps the real signature for contract tests
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tests never submit a real task launch")

    monkeypatch.setattr(task_launch, "submit_task_launch_for_project", refuse)


@pytest.fixture(autouse=True)
def _no_real_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real approved-launch journal from a test.

    The tick defaults to :class:`bob_sase.sase_api.SaseAdmission`; a test
    that forgot to pass a fake must fail closed instead of writing the
    host journal. ``SASE_HOME`` already points at a throwaway dir, so even
    an unpatched call could only reach a temp journal, but the bridge must
    still use its fake: legacy tests prove the gate path without SASE.
    Contract tests for the real adapter restore the real functions.
    """
    import functools

    import sase.bead.approved_launch as journal

    for name in (
        "grant",
        "revoke",
        "report_source",
        "status",
        "reservation",
        "retire_grant",
        "pause",
        "resume",
    ):
        real = getattr(journal, name, None)
        if real is None:
            continue

        @functools.wraps(real)  # keeps the real signature for contract tests
        def refuse(*args: Any, __name: str = name, **kwargs: Any) -> Any:
            raise AssertionError(
                f"tests never call real journal {__name}; pass a FakeAdmission"
            )

        monkeypatch.setattr(journal, name, refuse)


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
