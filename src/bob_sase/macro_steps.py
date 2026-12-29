"""The ``#bob(<locator>)`` macro's host-side steps.

``bob_sase/macros/bob.yml`` calls these from ``python:`` workflow steps:

- :func:`bind_step` (pre-step) reads the task, attaches the launching agent
  through the guarded claim engine (``origin: dispatch``) on the writer host
  and degrades fail-open to ``bob agents bind`` (``origin: bind``) off-writer,
  then renders the prompt part;
- :func:`record_step` (post-step) reads the agent's ``bob-return`` block and
  records it with ``bob agents update`` (a no-op on ``origin: dispatch``);
- :func:`failure_step` (``finally`` post-step) marks the agent note ``failed``
  when the run ends without a return (a no-op on ``origin: dispatch``).

**Never block, never fail.** Each step prints exactly one JSON object (its
step output) and returns normally, whatever happens. If bob is missing, the
vault is absent, the locator is bad, or the task is closed, the agent still
runs, unbound, and the problem goes to the local journal
(:mod:`bob_sase.journal`), which ``sase bob status`` and ``sase bob doctor``
surface. The model is never rerun to deliver a result.

Only bob writes the vault: these steps call ``bob`` verbs through
:class:`~bob_sase.bob_client.BobClient` and nothing else.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TextIO

from bob_sase import fanout, journal
from bob_sase.bob_client import BobClient
from bob_sase.errors import (
    BobAgentsUnavailableError,
    BobCommandError,
    BobContractError,
    BobNotFoundError,
    BobSaseError,
)
from bob_sase.evidence_links import (
    is_evidence_invalid,
    mark_downgraded,
    prepare_evidence,
)
from bob_sase.launch import LaunchFacts, resolve_launch
from bob_sase.models import AgentRequest, BindResult, normalize_locator
from bob_sase.paths import vault_dir
from bob_sase.prompt import email_reading_instructions, render_prompt_part
from bob_sase.returns import read_return, settle
from bob_sase.run_end import FAILED_EVENT
from bob_sase.sase_client import SaseClient
from bob_sase.waits import early_start_note, stopping_line, unfinished

#: Each ``bob`` call a macro step makes gets this long before it gives up.
BOB_TIMEOUT_SECONDS: Final = 30.0
#: SASE's workflow state while a run waits on a staged review (not a failure).
SUSPENDED_STATUS: Final = "waiting_hitl"

#: Default hints for journal errors, by step.
_HINTS: Final = {
    "bind": "the agent ran unbound; bind it later with `sase bob bind`",
    "record": "the agent note was not updated; `sase bob refresh` reconciles it",
    "failure": "the agent note was not updated; `sase bob refresh` reconciles it",
}


_UNRECORDED: Final = {"recorded": False, "state": "", "reason": "sase-bob error"}


@dataclass(frozen=True)
class _Problem:
    code: str
    message: str
    hint: str | None = None


# --------------------------------------------------------------------------- #
# Pre-step: bind
# --------------------------------------------------------------------------- #


def bind_step(
    locator: str,
    *,
    mode: str = "auto",
    env: Mapping[str, str] | None = None,
    client: BobClient | None = None,
    out: TextIO | None = None,
    config: Any | None = None,
    directory: Any | None = None,
    beads: Any | None = None,
    agents: Any | None = None,
    bind_bead: Any | None = None,
    image_uploader: Any | None = None,
) -> dict[str, Any]:
    """Bind the launching agent to ``locator`` and build the prompt part.

    With ``bob_sase.enforcement.enabled``, the step routes through the guarded
    ``sase bob claim`` engine (``origin: dispatch``) and degrades fail-open to
    the Epic 1 ``bob agents bind`` note (``origin: bind``) off-writer. The
    extra keyword arguments inject claim-engine collaborators for tests; the
    macro only passes ``locator`` and ``mode``.
    """
    source = dict(os.environ if env is None else env)
    payload = _guarded(
        lambda: _bind(
            locator,
            mode,
            source,
            client,
            config=config,
            directory=directory,
            beads=beads,
            agents=agents,
            bind_bead=bind_bead,
            image_uploader=image_uploader,
        ),
        lambda exc: _bind_crash(locator, source, exc),
        minimal={
            "bound": False,
            "origin": "bind",
            "agent": "",
            "stem": "",
            "run": "",
            "locator": locator,
            "bead_id": "",
            "mode": mode,
            "reason": "sase-bob error",
            "prompt": "",
        },
    )
    _emit(payload, out)
    return payload


def _bind(
    raw_locator: str,
    mode: str,
    env: dict[str, str],
    client: BobClient | None,
    *,
    config: Any | None = None,
    directory: Any | None = None,
    beads: Any | None = None,
    agents: Any | None = None,
    bind_bead: Any | None = None,
    image_uploader: Any | None = None,
) -> dict[str, Any]:
    facts = resolve_launch(env)
    vault = vault_dir(env)
    locator = normalize_locator(raw_locator)
    if not locator:
        problem = _Problem(
            "invalid_locator",
            "the #bob macro got no task locator",
            "write #bob(<note>:<block-id>) or #bob:`[[note#^block-id]]`",
        )
        _journal("bind", "error", problem, facts, raw_locator, env=env)
        return _bind_payload(facts, raw_locator, None, problem, vault)

    request: AgentRequest | None = None
    if not _enforcement_enabled(config):
        client = client or _client(env)
        probe = _read_request(client, locator)
        if isinstance(probe, _Problem):
            _journal("bind", "error", probe, facts, locator, env=env)
            return _bind_payload(facts, locator, None, probe, vault, unread=probe)

        request = probe

    if request is None or _needs_claim(request):
        return _bind_via_claim(
            locator,
            mode,
            facts,
            vault,
            env,
            client,
            config=config,
            directory=directory,
            beads=beads,
            agents=agents,
            bind_bead=bind_bead,
            image_uploader=image_uploader,
        )

    assert client is not None
    if facts.agent is None:
        nameless = _Problem(
            "no_agent_name",
            "no agent name: $SASE_AGENT_NAME is unset and agent_meta.json has none",
            "launch through SASE so the agent is named",
        )
        _journal("bind", "error", nameless, facts, request.locator, env=env)
        return _bind_payload(facts, request.locator, request, nameless, vault)

    decision = _fanout_decision(facts, agents)
    if not decision.binds:
        skipped = _Problem("fanout_member", decision.reason)
        _journal("bind", "info", skipped, facts, request.locator, env=env)
        return _bind_payload(facts, request.locator, request, skipped, vault)

    result = _bind_with_retry(client, request, facts, locator)
    if isinstance(result, _Problem):
        _journal("bind", "error", result, facts, request.locator, env=env)
        return _bind_payload(facts, request.locator, request, result, vault)

    note = result.agent
    detail = f"lane {result.lane_before} -> {result.lane}" if result.lane else ""
    message = "bound" if result.changed else "already bound (replay)"
    if result.replaced:
        message += f", replacing {result.replaced}"
    waits = len(unfinished(request.waits_for)) if result.changed else 0
    early = f" · {early_start_note(waits)}" if waits else ""
    _journal(
        "bind",
        "ok",
        _Problem(
            "bound",
            f"{message} as {note.stem}{' · ' + detail if detail else ''}{early}",
        ),
        facts,
        result.task,
        env=env,
    )
    return {
        "bound": True,
        "origin": "bind",
        "agent": facts.agent,
        "stem": note.stem,
        "run": note.run or facts.run or facts.agent,
        "locator": result.task,
        "bead_id": "",
        "mode": mode,
        "reason": f"{message}{early}",
        "prompt": render_prompt_part(
            locator=result.task,
            request=request,
            vault=vault,
            bound_as=note.agent or facts.agent,
            ask_return=True,
        ),
    }


def _fanout_decision(facts: LaunchFacts, agents: Any | None) -> fanout.FanoutDecision:
    """Whether this launch binds for its swarm, by the claim engine's own rule.

    Unlike a claim, this bind never blocks: when the planner cannot be looked
    up, the lead binds as it did before planners owned beads.
    """
    assert facts.agent is not None
    planner = False
    if fanout.is_fanout(facts.clan, facts.clan_tribe, facts.clan_members):
        from bob_sase.sase_api import SaseAgents
        from bob_sase.swarm_owner import swarm_has_planner

        planner = swarm_has_planner(facts, agents or SaseAgents()) is True
    return fanout.decide(
        facts.agent,
        facts.clan,
        facts.clan_tribe,
        facts.clan_members,
        planner=planner,
    )


def _needs_claim(request: AgentRequest) -> bool:
    """A plain bind cannot attach a run to a named bead, even off the writer."""
    from bob_sase.for_bead import read_for
    from bob_sase.sase_api import SaseApiError, SaseBlockAnalyzerImpl

    text = request.sase_block.text or ""
    if "#for" not in text:
        return False
    try:
        facts = SaseBlockAnalyzerImpl().analyze(
            text, include_macros=False, project_targets=[]
        )
        return read_for(facts, text) is not None
    except SaseApiError:
        return True


def _enforcement_enabled(config: Any | None = None) -> bool:
    """Whether the writer-host claim engine owns ``#bob`` binds."""
    if config is not None:
        return bool(config.enforcement.enabled)
    from bob_sase.config import load_config

    try:
        return bool(load_config().enforcement.enabled)
    except Exception:
        return False


def _bind_via_claim(
    locator: str,
    mode: str,
    facts: LaunchFacts,
    vault: Path,
    env: dict[str, str],
    client: BobClient | None,
    *,
    config: Any | None = None,
    directory: Any | None = None,
    beads: Any | None = None,
    agents: Any | None = None,
    bind_bead: Any | None = None,
    image_uploader: Any | None = None,
) -> dict[str, Any]:
    """Route a ``#bob`` bind through ``claim_for_running_agent``.

    The first swarm segment claims idempotently for the bead owner so the
    Obsidian chip flips to running while researchers run. ``not_writer`` and
    ``wrong_machine`` degrade fail-open to the Epic 1 bind; every other
    refusal or conflict logs to the journal and falls back to an unbound
    quoted-task prompt without blocking the launch or overwriting foreign
    links.
    """
    from bob_sase.claim import ClaimResult, claim_for_running_agent

    if facts.agent is None:
        nameless = _Problem(
            "no_agent_name",
            "no agent name: $SASE_AGENT_NAME is unset and agent_meta.json has none",
            "launch through SASE so the agent is named",
        )
        _journal("bind", "error", nameless, facts, locator, env=env)
        return _bind_payload(facts, locator, None, nameless, vault)

    try:
        result = claim_for_running_agent(
            locator,
            source="macro",
            mode=mode,
            env=env,
            config=config,
            bob=client,
            directory=directory,
            beads=beads,
            agents=agents,
            bind_bead=bind_bead,
            image_uploader=image_uploader,
        )
    except Exception as exc:
        crashed = _Problem("internal_error", f"sase-bob error: {exc}")
        _journal("bind", "error", crashed, facts, locator, env=env)
        return _bind_payload(facts, locator, None, crashed, vault, unread=crashed)
    if not isinstance(result, ClaimResult):
        unexpected = _Problem("internal_error", "claim engine returned no result")
        _journal("bind", "error", unexpected, facts, locator, env=env)
        return _bind_payload(facts, locator, None, unexpected, vault)

    if result.status in ("attached", "already_attached"):
        return _dispatch_payload(result, facts, vault, env, client)
    if result.status == "skipped" and result.reason in {
        "not_writer",
        "wrong_machine",
    }:
        copy = (
            "this host is not the Bob agents writer; bound Epic 1 style instead"
            if result.reason == "not_writer"
            else "this host does not own the task; bound Epic 1 style instead"
        )
        degraded = _Problem(result.reason, copy)
        _journal("bind", "warn", degraded, facts, locator, env=env)
        return _bind_epic1(locator, facts, vault, env, client, mode=mode, agents=agents)
    refused = _Problem(
        result.reason or result.status,
        result.message or f"the claim engine {result.status} this task",
    )
    _journal(
        "bind",
        "info" if result.status == "skipped" else "error",
        refused,
        facts,
        locator,
        env=env,
    )
    return _dispatch_unbound_payload(result, locator, facts, vault, env, client)


def _dispatch_payload(
    result: Any,
    facts: LaunchFacts,
    vault: Path,
    env: dict[str, str],
    client: BobClient | None,
) -> dict[str, Any]:
    """Prompt part for a successful writer-host claim (``origin: dispatch``)."""
    bead_id = result.bead_id or ""
    reader = client or _client(env)
    request = _read_request(reader, result.locator or "")
    snapshot = request if not isinstance(request, _Problem) else None
    if isinstance(request, _Problem):
        _journal("bind", "error", request, facts, result.locator or "", env=env)
    instructions = result.delivery_instructions
    if instructions is None and bead_id and snapshot and snapshot.flags.gmail:
        # A swarm member that does not own the bead still has to read the email.
        instructions = "\n".join(email_reading_instructions(bead_id))
    verb = "attached" if result.status == "attached" else "already attached (replay)"
    early = f" · {early_start_note(result.waits)}" if result.waits else ""
    _journal(
        "bind",
        "ok",
        _Problem("attached", f"{verb} to {bead_id}{early}"),
        facts,
        result.locator or "",
        env=env,
    )
    return {
        "bound": True,
        "origin": "dispatch",
        "agent": facts.agent or "",
        "stem": result.note_stem or bead_id,
        "run": facts.run or "",
        "locator": result.locator or "",
        "bead_id": bead_id,
        "mode": result.mode or "auto",
        "reason": f"{verb}{early}",
        "prompt": render_prompt_part(
            locator=result.locator or "",
            request=snapshot,
            vault=vault,
            bound_as=None,
            ask_return=False,
            unread_reason=request.message if isinstance(request, _Problem) else None,
            delivery_instructions=instructions,
        ),
    }


def _dispatch_unbound_payload(
    result: Any,
    locator: str,
    facts: LaunchFacts,
    vault: Path,
    env: dict[str, str],
    client: BobClient | None,
) -> dict[str, Any]:
    """Quoted-task prompt when the claim engine refuses without Epic 1 bind."""
    reader = client or _client(env)
    request = _read_request(reader, result.locator or locator)
    snapshot = request if not isinstance(request, _Problem) else None
    shown = result.locator or (snapshot.locator if snapshot is not None else locator)
    return _bind_payload(
        facts,
        shown,
        snapshot,
        _Problem(result.reason or "refused", result.message or "claim refused"),
        vault,
        unread=request if isinstance(request, _Problem) else None,
    )


def _bind_epic1(
    locator: str,
    facts: LaunchFacts,
    vault: Path,
    env: dict[str, str],
    client: BobClient | None,
    *,
    mode: str = "auto",
    agents: Any | None = None,
) -> dict[str, Any]:
    """Epic 1 ``bob agents bind`` flow, used off-writer and unenforced."""
    reader = client or _client(env)
    request = _read_request(reader, locator)
    if isinstance(request, _Problem):
        _journal("bind", "error", request, facts, locator, env=env)
        return _bind_payload(facts, locator, None, request, vault, unread=request)

    assert facts.agent is not None
    decision = _fanout_decision(facts, agents)
    if not decision.binds:
        skipped = _Problem("fanout_member", decision.reason)
        _journal("bind", "info", skipped, facts, request.locator, env=env)
        return _bind_payload(facts, request.locator, request, skipped, vault)

    result = _bind_with_retry(reader, request, facts, locator)
    if isinstance(result, _Problem):
        _journal("bind", "error", result, facts, request.locator, env=env)
        return _bind_payload(facts, request.locator, request, result, vault)

    note = result.agent
    detail = f"lane {result.lane_before} -> {result.lane}" if result.lane else ""
    message = "bound" if result.changed else "already bound (replay)"
    if result.replaced:
        message += f", replacing {result.replaced}"
    waits = len(unfinished(request.waits_for)) if result.changed else 0
    early = f" · {early_start_note(waits)}" if waits else ""
    _journal(
        "bind",
        "ok",
        _Problem(
            "bound",
            f"{message} as {note.stem}{' · ' + detail if detail else ''}{early}",
        ),
        facts,
        result.task,
        env=env,
    )
    return {
        "bound": True,
        "origin": "bind",
        "agent": facts.agent,
        "stem": note.stem,
        "run": note.run or facts.run or facts.agent,
        "locator": result.task,
        "bead_id": "",
        "mode": mode,
        "reason": f"{message}{early}",
        "prompt": render_prompt_part(
            locator=result.task,
            request=request,
            vault=vault,
            bound_as=note.agent or facts.agent,
            ask_return=True,
        ),
    }


def _read_request(client: BobClient, locator: str) -> AgentRequest | _Problem:
    try:
        return client.request_for_task(locator)
    except BobSaseError as exc:
        return _problem(exc)


def _bind_with_retry(
    client: BobClient, request: AgentRequest, facts: LaunchFacts, locator: str
) -> BindResult | _Problem:
    """Bind under ``--expect``; re-read and retry once if the block just moved."""
    current = request
    for attempt in range(2):
        if _needs_claim(current):
            return _Problem(
                "for_unbound", "claim this task on its writer before working on it"
            )
        if current.stopping_runs and facts.agent not in current.link_stems:
            return _Problem("run_stopping", stopping_line(current.stopping_runs))
        try:
            return client.bind(
                task=current.locator,
                agent=facts.agent or "",
                expect=current.digest,
                run=facts.run,
                model=facts.model,
                project=facts.project,
            )
        except BobCommandError as exc:
            if exc.error_code != "digest_mismatch" or attempt > 0:
                return _problem(exc)
        except BobSaseError as exc:
            return _problem(exc)
        fresh = _read_request(client, locator)
        if isinstance(fresh, _Problem):
            return fresh
        current = fresh
    return _Problem("digest_mismatch", "the task kept changing while binding")


def _bind_payload(
    facts: LaunchFacts,
    locator: str,
    request: AgentRequest | None,
    problem: _Problem,
    vault: Path,
    *,
    unread: _Problem | None = None,
) -> dict[str, Any]:
    named = request is not None and _needs_claim(request)
    return {
        "bound": False,
        "origin": "bind",
        "agent": facts.agent or "",
        "stem": "",
        "run": "",
        "locator": request.locator if request is not None else locator,
        "bead_id": "",
        "mode": "auto",
        "reason": problem.message,
        "prompt": (
            "The Bob task was not claimed. Do not start work on its bead."
            if named
            else render_prompt_part(
                locator=locator,
                request=request,
                vault=vault,
                bound_as=None,
                ask_return=False,
                unread_reason=unread.message if unread is not None else None,
            )
        ),
    }


def _bind_crash(
    locator: str, env: dict[str, str], exc: BaseException
) -> dict[str, Any]:
    facts = _safe_facts(env)
    problem = _Problem("internal_error", f"sase-bob error: {exc}")
    _journal("bind", "error", problem, facts, locator, env=env)
    return _bind_payload(facts, locator, None, problem, vault_dir(env), unread=problem)


# --------------------------------------------------------------------------- #
# Post-steps: record the return, or the failure
# --------------------------------------------------------------------------- #


def record_step(
    *,
    stem: str,
    run: str,
    locator: str = "",
    response: str = "",
    origin: str = "bind",
    env: Mapping[str, str] | None = None,
    client: BobClient | None = None,
    sase: SaseClient | None = None,
    out: TextIO | None = None,
) -> dict[str, Any]:
    """Record the agent's ``bob-return`` block on its agent note.

    A ``origin == "dispatch"`` note is owned by harvest, so this step is a
    defensive no-op there (``bob.yml`` already gates it off). ``sase`` is the
    host resolver for evidence links; without one the evidence stays today's
    plain strings (``bob.yml`` passes the real client).
    """
    source = dict(os.environ if env is None else env)
    if origin == "dispatch":
        payload = {
            "recorded": False,
            "state": "",
            "reason": "harvest owns origin: dispatch notes",
        }
        _emit(payload, out)
        return payload
    payload = _guarded(
        lambda: _record(stem, run, locator, response, source, client, sase),
        lambda exc: _update_crash("record", stem, run, locator, source, exc),
        minimal=_UNRECORDED,
    )
    _emit(payload, out)
    return payload


def _record(
    stem: str,
    run: str,
    locator: str,
    response: str,
    env: dict[str, str],
    client: BobClient | None,
    sase: SaseClient | None = None,
) -> dict[str, Any]:
    if not stem or not run:
        return {"recorded": False, "state": "", "reason": "the agent was not bound"}
    facts = resolve_launch(env)
    settlement = settle(read_return(response))
    block = settlement.block
    bob = client or _client(env)
    prepared = prepare_evidence(
        block.evidence_payload() if block else None,
        project_key=facts.project_key,
        resolver=sase,
        enabled=_evidence_enabled(),
    )
    try:
        bob.update(
            agent=stem,
            run=run,
            state=settlement.state,
            outcome=block.outcome if block else None,
            summary=block.summary if block else None,
            verify=block.verify if block else None,
            evidence=prepared.enriched,
            event=settlement.event,
        )
    except BobSaseError as exc:
        if prepared.was_enriched and is_evidence_invalid(exc):
            mark_downgraded()
            try:
                bob.update(
                    agent=stem,
                    run=run,
                    state=settlement.state,
                    outcome=block.outcome if block else None,
                    summary=block.summary if block else None,
                    verify=block.verify if block else None,
                    evidence=prepared.plain,
                    event=settlement.event,
                )
            except BobSaseError as retry_exc:
                problem = _problem(retry_exc)
                _journal(
                    "record",
                    "error",
                    problem,
                    facts,
                    locator,
                    env=env,
                    stem=stem,
                    run=run,
                )
                return {
                    "recorded": False,
                    "state": settlement.state,
                    "reason": problem.message,
                }
            _journal(
                "record",
                "ok",
                _Problem("recorded", f"recorded {settlement.state} (plain evidence)"),
                facts,
                locator,
                env=env,
                stem=stem,
                run=run,
            )
            return {
                "recorded": True,
                "state": settlement.state,
                "reason": settlement.event or "",
            }
        problem = _problem(exc)
        _journal(
            "record", "error", problem, facts, locator, env=env, stem=stem, run=run
        )
        return {"recorded": False, "state": settlement.state, "reason": problem.message}
    note = f" ({settlement.event})" if settlement.event else ""
    _journal(
        "record",
        "ok",
        _Problem("recorded", f"recorded {settlement.state}{note}"),
        facts,
        locator,
        env=env,
        stem=stem,
        run=run,
    )
    return {
        "recorded": True,
        "state": settlement.state,
        "reason": settlement.event or "",
    }


def failure_step(
    *,
    stem: str,
    run: str,
    locator: str = "",
    returned: bool = False,
    origin: str = "bind",
    env: Mapping[str, str] | None = None,
    client: BobClient | None = None,
    out: TextIO | None = None,
) -> dict[str, Any]:
    """Mark the agent note ``failed`` when the run ended without a return.

    This is the workflow's ``finally`` step, so it also runs after a normal
    return (``returned``), where it does nothing: :func:`record_step` already
    recorded the return. A run suspended for a staged review has not failed
    either, so it is left alone. A ``origin == "dispatch"`` note is owned by
    harvest, so this step is a defensive no-op there.

    The event is always :data:`FAILED_EVENT`: SASE gives a ``finally`` step no
    error summary (see docs/macro.md).
    """
    source = dict(os.environ if env is None else env)
    if origin == "dispatch":
        payload = {
            "recorded": False,
            "state": "",
            "reason": "harvest owns origin: dispatch notes",
        }
        _emit(payload, out)
        return payload
    payload = _guarded(
        lambda: _fail(stem, run, locator, returned, source, client),
        lambda exc: _update_crash("failure", stem, run, locator, source, exc),
        minimal=_UNRECORDED,
    )
    _emit(payload, out)
    return payload


def _fail(
    stem: str,
    run: str,
    locator: str,
    returned: bool,
    env: dict[str, str],
    client: BobClient | None,
) -> dict[str, Any]:
    if not stem or not run:
        return {"recorded": False, "state": "", "reason": "the agent was not bound"}
    if returned:
        return {"recorded": False, "state": "", "reason": "the agent returned"}
    facts = resolve_launch(env)
    if _suspended(facts.artifacts_dir):
        skipped = _Problem("suspended", "the run is waiting on a review; not failed")
        _journal(
            "failure", "info", skipped, facts, locator, env=env, stem=stem, run=run
        )
        return {"recorded": False, "state": "", "reason": skipped.message}
    try:
        (client or _client(env)).update(
            agent=stem, run=run, state="failed", event=FAILED_EVENT
        )
    except BobSaseError as exc:
        problem = _problem(exc)
        _journal(
            "failure", "error", problem, facts, locator, env=env, stem=stem, run=run
        )
        return {"recorded": False, "state": "failed", "reason": problem.message}
    _journal(
        "failure",
        "info",
        _Problem("failed", f"agent run failed; recorded failed on {stem}"),
        facts,
        locator,
        env=env,
        stem=stem,
        run=run,
    )
    return {"recorded": True, "state": "failed", "reason": FAILED_EVENT}


def _update_crash(
    step: str,
    stem: str,
    run: str,
    locator: str,
    env: dict[str, str],
    exc: BaseException,
) -> dict[str, Any]:
    problem = _Problem("internal_error", f"sase-bob error: {exc}")
    facts = _safe_facts(env)
    _journal(step, "error", problem, facts, locator, env=env, stem=stem, run=run)
    return {"recorded": False, "state": "", "reason": problem.message}


def _suspended(artifacts_dir: Path | None) -> bool:
    if artifacts_dir is None:
        return False
    try:
        state = json.loads((artifacts_dir / "workflow_state.json").read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(state, Mapping) and state.get("status") == SUSPENDED_STATUS


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #


def _client(env: Mapping[str, str]) -> BobClient:
    from bob_sase.config import load_config

    return BobClient(load_config().bob_bin, env=env, timeout=BOB_TIMEOUT_SECONDS)


def _evidence_enabled() -> bool:
    """The ``evidence_links`` kill switch, failing open when config is unreadable."""
    try:
        from bob_sase.config import load_config

        return load_config().evidence_links.enabled
    except Exception:  # pragma: no cover - load_config fails open itself
        return True


def _problem(exc: BobSaseError) -> _Problem:
    if isinstance(exc, BobNotFoundError):
        return _Problem("bob_missing", exc.message, exc.hint)
    if isinstance(exc, BobAgentsUnavailableError):
        return _Problem("bob_too_old", exc.message, exc.hint)
    if isinstance(exc, BobCommandError):
        return _Problem(exc.error_code or "bob_failed", exc.message, exc.hint)
    if isinstance(exc, BobContractError):
        return _Problem("contract", exc.message, exc.hint)
    return _Problem("bob_sase_error", exc.message, exc.hint)


def _journal(
    step: str,
    level: journal.Level,
    problem: _Problem,
    facts: LaunchFacts,
    locator: str,
    *,
    env: Mapping[str, str],
    stem: str | None = None,
    run: str | None = None,
) -> None:
    journal.append(
        journal.JournalEntry(
            step=step,
            level=level,
            message=problem.message,
            agent=stem or facts.agent,
            run=run or facts.run,
            locator=locator or None,
            code=problem.code,
            hint=problem.hint or (_HINTS.get(step) if level == "error" else None),
        ),
        env=env,
    )


def _safe_facts(env: Mapping[str, str]) -> LaunchFacts:
    try:
        return resolve_launch(env)
    except Exception:  # pragma: no cover - resolve_launch only reads files
        return LaunchFacts(None, None, None, None, None, None)


def _guarded(
    work: Callable[[], dict[str, Any]],
    fallback: Callable[[BaseException], dict[str, Any]],
    *,
    minimal: Mapping[str, Any],
) -> dict[str, Any]:
    """Run ``work`` so that it cannot raise or print anything but the result.

    stdout is held back, so the step prints only its JSON. A crash in
    ``work`` falls back to ``fallback(exc)``, and a crash there to ``minimal``.
    """
    held = io.StringIO()
    try:
        with contextlib.redirect_stdout(held):
            return work()
    except Exception as exc:
        try:
            with contextlib.redirect_stdout(held):
                return fallback(exc)
        except Exception:
            return dict(minimal)


def _emit(payload: Mapping[str, Any], out: TextIO | None) -> None:
    stream = sys.stdout if out is None else out
    stream.write(json.dumps(payload) + "\n")
    stream.flush()


__all__ = [
    "BOB_TIMEOUT_SECONDS",
    "FAILED_EVENT",
    "bind_step",
    "failure_step",
    "normalize_locator",
    "record_step",
]
