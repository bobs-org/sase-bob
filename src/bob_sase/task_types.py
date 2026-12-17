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
#: The bead size every dispatch drafts. sase never applies a spec's
#: ``default_size``, so the bridge passes this itself.
BOB_DEFAULT_SIZE: Final = "medium"
#: Dispatch modes a ``bob`` bead can carry (``#agent`` is ``direct``).
BOB_MODES: Final = ("direct",)
#: ``request_digest`` is ``digest12``: 12 hex of SHA-256 over the request ID.
REQUEST_DIGEST_PATTERN: Final = "^[0-9a-f]{12}$"


def _field(name: str, **spec: Any) -> dict[str, Any]:
    return {"name": name, "required": True, "role": ["data"], **spec}


def task_type_spec(*, enforcement: bool | None = None) -> dict[str, Any]:
    """A fresh copy of the ``bob`` task-type spec (``TaskTypeSpecWire``).

    With ``enforcement`` off (the default, and epic 2), the spec has no
    ``close`` key. With it on, ``close.require_evidence`` is true so a new
    ``bob`` bead is stamped ``close_requires_return``.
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
                help="How the request dispatches: direct for #agent",
            ),
            _field(
                "generation",
                type="integer",
                label="Generation",
                help="Which request generation of the anchored task this is",
            ),
        ],
    }
    if enforcement is None:
        from bob_sase.config import load_config

        enforcement = load_config().enforcement.enabled
    if enforcement:
        spec["close"] = {"require_evidence": True}
    return spec


def bob_task_fields(*, request_digest: str, generation: int) -> dict[str, str]:
    """The ``task_type_fields`` the bridge stores on a drafted ``bob`` bead."""
    return {
        "request_digest": request_digest,
        "mode": BOB_MODES[0],
        "generation": str(generation),
    }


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
    "BOB_TASK_TYPE",
    "BOB_TASK_TYPES",
    "REQUEST_DIGEST_PATTERN",
    "BobTaskTypes",
    "bob_task_fields",
    "hookimpl",
    "task_type_spec",
]
