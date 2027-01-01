"""Capability probes and pending-notification-ID resolution."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bob_sase.gateway import (
    GatewaySupport,
    bob_supports_coderless_resume,
    bob_supports_for_bead,
    bob_supports_gate_id,
    bob_supports_resume,
    detect_for_bead_support,
    detect_gateway_support,
    opaque_notification_id,
    resolve_pending_gate_id,
    sase_supports_pending_gate,
)
from bob_sase.sase_api import HostCompletionRecord


def test_opaque_notification_id_accepts_strict_ids() -> None:
    assert opaque_notification_id("n-bob-launch-sase-1") == "n-bob-launch-sase-1"
    assert opaque_notification_id("A.b_c:9-z") == "A.b_c:9-z"
    assert opaque_notification_id("a" * 128) == "a" * 128


def test_opaque_notification_id_fails_closed() -> None:
    assert opaque_notification_id(None) == ""
    assert opaque_notification_id("") == ""
    assert opaque_notification_id("n bob") == ""
    assert opaque_notification_id("https://gateway/n") == ""
    assert opaque_notification_id("a" * 129) == ""


def test_resolve_pending_gate_id_clears_non_needs_you() -> None:
    completion = HostCompletionRecord(
        verdict="running", pending_notification_id="n-keep"
    )
    assert (
        resolve_pending_gate_id(
            state="running",
            completion=completion,
            launch_notification_id="n-launch",
        )
        == ""
    )
    assert resolve_pending_gate_id(state="review") == ""
    assert resolve_pending_gate_id(state="failed") == ""


def test_resolve_pending_gate_id_prefers_completion_then_launch() -> None:
    completion = HostCompletionRecord(
        verdict="needs_you", pending_notification_id="n-direct"
    )
    assert (
        resolve_pending_gate_id(
            state="needs_you",
            completion=completion,
            launch_notification_id="n-launch",
        )
        == "n-direct"
    )
    invalid = HostCompletionRecord(
        verdict="needs_you", pending_notification_id="https://gateway/n"
    )
    assert (
        resolve_pending_gate_id(
            state="needs_you",
            completion=invalid,
            launch_notification_id="n-launch",
        )
        == "n-launch"
    )
    assert (
        resolve_pending_gate_id(state="needs_you", launch_notification_id="n-launch")
        == "n-launch"
    )


def test_resolve_pending_gate_id_unique_ids_fail_closed() -> None:
    completion = HostCompletionRecord(
        verdict="needs_you", pending_notification_id="n-ignored"
    )
    assert (
        resolve_pending_gate_id(
            state="needs_you",
            completion=completion,
            unique_ids=("n-phase-1",),
        )
        == "n-phase-1"
    )
    assert (
        resolve_pending_gate_id(
            state="needs_you",
            unique_ids=("n-shared", "n-shared"),
        )
        == "n-shared"
    )
    assert (
        resolve_pending_gate_id(
            state="needs_you",
            completion=completion,
            unique_ids=("n-a", "n-b"),
        )
        == ""
    )
    assert resolve_pending_gate_id(state="needs_you", unique_ids=()) == ""
    assert resolve_pending_gate_id(state="needs_you", unique_ids=("",)) == ""


def test_bob_supports_gate_id_fails_closed() -> None:
    assert bob_supports_gate_id(None) is False
    assert bob_supports_gate_id(object()) is False
    assert (
        bob_supports_gate_id(SimpleNamespace(agents_update_help=lambda: None)) is False
    )
    assert (
        bob_supports_gate_id(
            SimpleNamespace(agents_update_help=lambda: "Usage: update")
        )
        is False
    )
    assert (
        bob_supports_gate_id(
            SimpleNamespace(agents_update_help=lambda: "  --gate-id <GATE_ID>\n")
        )
        is True
    )

    def boom() -> str:
        raise RuntimeError("help failed")

    assert bob_supports_gate_id(SimpleNamespace(agents_update_help=boom)) is False


@pytest.mark.parametrize(
    ("text", "known"),
    [
        ("  -U, --resume <AGENT>\n", True),
        ("  -L, --log-settled\n", False),
        ("  --resume-later\n", False),
        (None, False),
    ],
)
def test_bob_supports_resume_reads_the_update_help(
    text: str | None, known: bool
) -> None:
    bob = SimpleNamespace(agents_update_help=lambda: text)
    assert bob_supports_resume(bob) is known
    assert bob_supports_resume(None) is False


@pytest.mark.parametrize(
    ("text", "known"),
    [
        (
            "--resume <AGENT>\n  A failed run, or one declined without an outcome",
            True,
        ),
        (
            "--resume <AGENT>\n  or one declined\n          without an\n  outcome, to",
            True,
        ),
        ("--resume <AGENT>\n  Resume a failed run\n--outcome done, or declined", False),
        ("--reason <WHY>\n  declined without an outcome", False),
        (None, False),
    ],
)
def test_bob_supports_coderless_resume_needs_the_whole_phrase(
    text: str | None, known: bool
) -> None:
    bob = SimpleNamespace(agents_update_help=lambda: text)
    assert bob_supports_coderless_resume(bob) is known
    assert bob_supports_coderless_resume(None) is False


def test_for_bead_probe_reads_flags_and_state_choices_together() -> None:
    flags = "--for-bead <ID>\n--for-bead-state <STATE>\n"
    help_text = Mock(return_value=flags + "[closed, closed_elsewhere, open, working]")
    bob = SimpleNamespace(agents_update_help=help_text)
    support = detect_for_bead_support(bob)
    help_text.assert_called_once_with()
    assert support.flags and support.closed_elsewhere

    help_text.return_value = flags + "[closed, open, working]"
    assert bob_supports_for_bead(bob)
    assert not detect_for_bead_support(bob).closed_elsewhere


def test_sase_supports_pending_gate_without_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "sase.agent.host_completion", None)
    assert sase_supports_pending_gate() is False


def test_sase_supports_pending_gate_reads_dataclass_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass
    class HostCompletion:
        pending_notification_id: str | None = None

    module = types.ModuleType("sase.agent.host_completion")
    module.HostCompletion = HostCompletion  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sase.agent.host_completion", module)
    assert sase_supports_pending_gate() is True

    class Missing:
        pass

    missing = types.ModuleType("sase.agent.host_completion")
    missing.HostCompletion = Missing  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sase.agent.host_completion", missing)
    assert sase_supports_pending_gate() is False


def test_detect_gateway_support_uses_injectable_probes() -> None:
    missing_bob = detect_gateway_support(
        has_bob_gate_id=lambda: False, has_pending_gate=lambda: True
    )
    missing_pending = detect_gateway_support(
        has_bob_gate_id=lambda: True, has_pending_gate=lambda: False
    )
    ready = detect_gateway_support(
        has_bob_gate_id=lambda: True, has_pending_gate=lambda: True
    )
    assert missing_bob == GatewaySupport(bob_gate_id=False, pending_gate=True)
    assert missing_pending == GatewaySupport(bob_gate_id=True, pending_gate=False)
    assert ready.ready
    assert detect_gateway_support(None).bob_gate_id is False
    again = detect_gateway_support(
        has_bob_gate_id=lambda: False, has_pending_gate=lambda: False
    )
    assert again == GatewaySupport(bob_gate_id=False, pending_gate=False)
