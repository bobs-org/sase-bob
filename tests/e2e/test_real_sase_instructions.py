"""Real-binary proof that inherited instructions reach every surface."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_instructions import (
    AREA,
    AREA_ITEM,
    HOSTILE_ITEM,
    PROJECT,
    PROJECT_ONLY,
    SECTION,
    UNREADABLE_WHY,
)
from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_instructions_reach_the_bead_and_every_prompt_unexpanded(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    proc = run_real_sase_case(
        (tmp_path / "world").resolve(),
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="instructions",
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])

    # Before a bead exists.
    assert report["mirror"] == {"text": SECTION, "warnings": []}
    assert report["mirror_text_shows_section"] is True
    assert report["preview_from"] == [AREA, PROJECT]
    assert report["preview_schema"] == 1
    assert report["preview_text_shows_notes"] is True
    assert report["preview_quotes_nothing"] is True

    # On the bead, exactly as the mirror showed it, and as a worker reads it.
    assert report["bead_field"] == SECTION
    assert report["bead_description_quotes_nothing"] is True
    for line in (f"From {AREA}:", AREA_ITEM, f"From {PROJECT}:", HOSTILE_ITEM):
        assert line in report["bead_read"]

    # In the swarm's brief and the claiming agent's prompt.
    assert report["swarm_members"] >= 3
    assert report["swarm_briefed"] >= 1
    assert report["swarm_literal"] is True
    assert report["claim_status"] == "attached"
    assert (
        f"Follow the Instructions section of {report['claim_bead']} too"
        in report["claim_text"]
    )
    assert report["claim_quotes_nothing"] is True
    assert report["prompt_follows"] is True
    assert report["prompt_literal"] is True

    # Once the area's value can no longer be read.
    assert report["broken_mirror"] == {
        "text": PROJECT_ONLY,
        "warnings": [f"agent_instructions on {AREA} cannot be read: {UNREADABLE_WHY}"],
    }
    assert report["broken_prompt_says_so"] is True
    assert report["bead_keeps_its_copy"] is True
