"""Real-binary proofs for mirror tooling: digest, CLI, and policy edges."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from e2e.real_sase_mirror_proofs import SECRET_FALLBACK
from e2e.real_sase_support import run_real_sase_case

pytestmark = pytest.mark.e2e


def test_real_mirror_tooling_proofs_cover_flicker_claim_edges_and_digest(
    bob_e2e_bin: Path,
    source_sase_runtime: dict[str, Path],
    tmp_path: Path,
) -> None:
    world = (tmp_path / "world").resolve()
    override = json.dumps(
        {
            "gh_e2e-org__body-lab/primary": "public",
            "gh_e2e-org__body-lab/plans": "public",
            "gh_e2e-org__body-lab/agents": "public",
            "gh_e2e-org__body-lab/beads": "private",
            "gh_e2e-org__body-lab/research": "private",
            "gh_e2e-org__sase-lab/primary": "public",
            "gh_e2e-org__sase-lab/plans": "public",
            "gh_e2e-org__sase-lab/agents": "public",
            "gh_e2e-org__sase-lab/beads": "public",
            "gh_e2e-org__sase-lab/research": "public",
        }
    )
    proc = run_real_sase_case(
        world,
        bob_bin=bob_e2e_bin,
        runtime=source_sase_runtime,
        mode="mirror_proofs",
        extra_env={
            "E2E_SANDBOX_VISIBILITY_JSON": override,
            "E2E_MIRROR_SECRET": SECRET_FALLBACK,
        },
        timeout=420,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report: dict[str, Any] = json.loads(proc.stdout)
    assert report["driver_mode"] == "mirror_proofs"
    assert report["flicker_public_video"] is True
    assert report["flicker_bytes_identical"] is True
    assert report["flicker_no_placeholder"] is True
    assert report["digest_persisted"] is True
    assert report["cli_digest_matches_ledger"] is True
    assert report["claim_public_video"] is True
    assert report["claim_bytes_identical"] is True
    assert report["linked_task_copied"] is True
    assert report["secret_clip_refused_before_upload"] is True
    assert report["overcap_holds"] is True
    assert report["heic_svg_audio_pdf_labels"] is True
    assert report["labels_bytes_identical"] is True
    assert report["drawers_are_sections"] is True
    assert report["privacy_sweep"] is True
