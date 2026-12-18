"""The ``bob`` task type: the bead the dispatch bridge drafts per ``#agent`` request.

sase discovers it through the ``sase_task_types`` entry point
(``bob = "bob_sase.task_types:BOB_TASK_TYPES"``). Only the bridge creates
``bob`` beads, so the type is not agent-creatable, and its fields hold only
values the bridge sets itself. The note path, the block ID, and every other
piece of vault text stay out of the fields: a worker reads the task snapshot
from the bead's description instead.

This module is loaded only by sase's task-type discovery, never by
``sase bob``, so importing ``pluggy`` here is fine.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import pluggy

#: The hook project sase's task-type discovery registers plugins under
#: (``sase.task_types.hookimpl`` is this same marker).
hookimpl = pluggy.HookimplMarker("sase_task_type")

TASK_TYPE_SPEC_SCHEMA_VERSION: Final = 1
BOB_TASK_TYPE: Final = "bob"
#: The bead size direct and research dispatches draft. sase never applies a
#: spec's ``default_size``, so the bridge passes this itself.
BOB_DEFAULT_SIZE: Final = "medium"
#: The bead size plan dispatches draft (``#agent_plan``).
BOB_PLAN_SIZE: Final = "large"
#: Dispatch modes a ``bob`` bead can carry (``#agent``, ``#agent_plan``,
#: ``#agent_research``).
BOB_MODES: Final = ("direct", "plan", "research")
#: Allowed values for the optional ``research_linker`` bead data field.
RESEARCH_LINKER_VALUES: Final = ("false", "true")
#: ``request_digest`` is ``digest12``: 12 hex of SHA-256 over the request ID.
REQUEST_DIGEST_PATTERN: Final = "^[0-9a-f]{12}$"

_DISPATCH_TO_TAG_MODE: Final[Mapping[str, str]] = {
    "direct": "agent",
    "plan": "agent_plan",
    "research": "agent_research",
}


def mode_size(mode: str) -> str:
    """The bead size for dispatch ``mode`` (``large`` for ``plan``, else ``medium``)."""
    return BOB_PLAN_SIZE if mode == "plan" else BOB_DEFAULT_SIZE


def request_tag_mode(mode: str) -> str:
    """The Bob ``requests`` tag mode corresponding to dispatch ``mode``."""
    return _DISPATCH_TO_TAG_MODE.get(mode, "agent")


def _field(name: str, *, required: bool = True, **spec: Any) -> dict[str, Any]:
    return {"name": name, "required": required, "role": ["data"], **spec}


def task_type_spec(
    *,
    enforcement: bool | None = None,
    delegated_parent_close: bool | None = None,
) -> dict[str, Any]:
    """A fresh copy of the ``bob`` task-type spec (``TaskTypeSpecWire``).

    With ``enforcement`` off (the default, and epic 2), the spec has no
    ``close`` key. With it on, ``close.require_evidence`` is true so a new
    ``bob`` bead is stamped ``close_requires_return``; when ``modes.plan``
    (or explicit ``delegated_parent_close=True``) is also enabled,
    ``close.delegated_parent_close`` is included so new ``bob`` beads opt into
    delegated task-parent rollup.
    """
    spec: dict[str, Any] = {
        "schema_version": TASK_TYPE_SPEC_SCHEMA_VERSION,
        "task_type": BOB_TASK_TYPE,
        "label": "Bob",
        "summary": (
            "A Bob #agent request the sase-bob dispatch bridge drafted; agents "
            "never create this type."
        ),
        "when_to_use": (
            "Agents never create this type. The sase-bob dispatch bridge drafts "
            "one bead per #agent request on a Bob task, and the request's launch "
            "gate starts its worker. To ask for one, tag the Bob task with "
            "#agent; do not file one from `sase bead create` or `/sase_new_task`."
        ),
        "create_refusal": (
            "Only the sase-bob dispatch bridge creates `bob` beads. To ask for "
            "an agent on a Bob task, tag that task with #agent in Bob."
        ),
        "glyph": "◈",
        "accent_color": "#D7AFFF",
        "agent_creatable": False,
        "default_size": BOB_DEFAULT_SIZE,
        "triage": {"min_plus_ones": 0},
        "fields": [
            _field(
                "request_digest",
                type="string",
                pattern=REQUEST_DIGEST_PATTERN,
                label="Request digest",
                help="digest12 of the dispatch request ID (bob:req:<digest12>)",
            ),
            _field(
                "mode",
                type="enum",
                values=list(BOB_MODES),
                label="Mode",
                help="How the request dispatches: direct, plan, or research",
            ),
            _field(
                "generation",
                type="integer",
                label="Generation",
                help="Which request generation of the anchored task this is",
            ),
            _field(
                "research_linker",
                required=False,
                type="enum",
                values=list(RESEARCH_LINKER_VALUES),
                label="Research linker",
                help="Whether a research swarm runs a linker after the lead",
            ),
        ],
    }
    if enforcement is None:
        from bob_sase.config import load_config

        cfg = load_config()
        enforcement = cfg.enforcement.enabled
        if delegated_parent_close is None:
            delegated_parent_close = cfg.modes.plan
    elif enforcement and delegated_parent_close is None:
        from bob_sase.config import load_config

        delegated_parent_close = load_config().modes.plan
    if enforcement:
        close_spec: dict[str, Any] = {"require_evidence": True}
        if delegated_parent_close:
            close_spec["delegated_parent_close"] = True
        spec["close"] = close_spec
    return spec


def bob_task_fields(
    *,
    request_digest: str,
    generation: int,
    mode: str = BOB_MODES[0],
    research_linker: bool = False,
) -> dict[str, str]:
    """The ``task_type_fields`` the bridge stores on a drafted ``bob`` bead."""
    if mode not in BOB_MODES:
        raise ValueError(f"unknown bob dispatch mode {mode!r}")
    fields = {
        "request_digest": request_digest,
        "mode": mode,
        "generation": str(generation),
    }
    if mode == "research" and research_linker:
        fields["research_linker"] = "true"
    return fields


class BobTaskTypes:
    """Pluggy plugin exposing the ``bob`` task-type spec."""

    @hookimpl
    def task_type_specs(self) -> tuple[Mapping[str, Any], ...]:
        return (task_type_spec(),)


#: The ``sase_task_types`` entry point object.
BOB_TASK_TYPES: Final = BobTaskTypes()

__all__ = [
    "BOB_DEFAULT_SIZE",
    "BOB_MODES",
    "BOB_PLAN_SIZE",
    "BOB_TASK_TYPE",
    "BOB_TASK_TYPES",
    "REQUEST_DIGEST_PATTERN",
    "RESEARCH_LINKER_VALUES",
    "BobTaskTypes",
    "bob_task_fields",
    "hookimpl",
    "mode_size",
    "request_tag_mode",
    "task_type_spec",
]
