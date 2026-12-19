"""Live gateway, source SASE, dispatch, debug Bob and built plugin proofs."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e
Scenario = Callable[[str], dict[str, Any]]


@pytest.fixture
def gateway_case(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    sase_gateway_bin: Path,
    bob_plugins_source: Path,
) -> Scenario:
    def run(scenario: str) -> dict[str, Any]:
        # The pairing store verifies every ancestor. The host's TMPDIR
        # can be group-writable, so start under the system sticky directory.
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            proc = run_real_sase_case(
                Path(root).resolve() / "world",
                bob_bin=bob_e2e_bin,
                runtime={
                    **source_sase_runtime,
                    "gateway": sase_gateway_bin,
                    "plugins": bob_plugins_source,
                },
                mode="gateway",
                extra_env={"E2E_GATEWAY_SCENARIO": scenario},
            )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    return run


def test_gateway_round_trip_plan_custom_and_question(gateway_case: Scenario) -> None:
    assert gateway_case("custom")["cleared"] == "dropped"
    result = gateway_case("turns")
    assert result["cleared"] == ["plan_approval", "user_question"]
    assert [note["state"] for note in result["queued_after_answer"]] == [
        "queued",
        "queued",
    ]
    assert result["notification_ids"][0] != result["notification_ids"][1]
    assert result["doctor"] == "ok"


def test_gateway_five_safety_cases_live(gateway_case: Scenario) -> None:
    result = gateway_case("safety")
    assert result["stale"] == 410
    assert result["already_answered"] == 409
    assert result["disconnected"] == "disconnected"
    assert result["unauthorized"] == [401, 401, 401]
    assert result["double_tap"] == {"sequential": 1, "concurrent": 1, "card": 1}


def test_gateway_zero_credentials_sentinel_sweep(gateway_case: Scenario) -> None:
    result = gateway_case("credentials")
    assert result["files_scanned"] > 0
    assert result["bridge_calls"] == 1


def test_gateway_mobile_fallback_on_real_bob_note(gateway_case: Scenario) -> None:
    result = gateway_case("mobile")
    assert result["headline"].startswith("Needs you")
    assert result["direction"] == "Answer in Telegram or SASE on desktop"


def test_status_bar_and_filtered_dash_on_real_bob_notes(gateway_case: Scenario) -> None:
    result = gateway_case("dash")
    assert result["counts"] == {"🤖": 1, "?": 1, "✕": 1, "✓": 2}
    assert result["collapsed"]


def test_gateway_and_status_bar_inert_by_default(gateway_case: Scenario) -> None:
    result = gateway_case("inert")
    assert result["requestCount"] == result["statusMounts"] == 0
    assert not result["gatewaySectionPresent"]
    assert not result["statusBarVisible"]
