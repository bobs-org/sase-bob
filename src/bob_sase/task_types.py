"""The ``bob`` task type: the bead the dispatch bridge drafts per ``#agent`` request.

sase discovers it through the ``sase_task_types`` entry point
(``bob = "bob_sase.task_types:BOB_TASK_TYPES"``). Only the bridge creates
``bob`` beads, so the type is not agent-creatable, and its fields hold only
values the bridge sets itself.

Five fields carry sanitized prose, and only when the installed sase can show
section fields (:func:`~bob_sase.sase_api.task_type_sections_available`):
``bob_task`` is the complete task mirror, ``requested_changes`` is a redo's
feedback, ``agent_instructions`` is what the notes above the task tell every
agent, ``linked_tasks`` names the tasks it links to, and ``previous_run`` is how
the last run on the task ended. All are sections marked ``quoted_data``, so people
see plain text and agents see a data fence, except the instructions, which agents
must follow. ``sase_block`` keeps the exact launch recipe. No other vault text
enters a field. On an older sase the prose fields do not exist, and the description
quotes them instead.

This module is loaded only by sase's task-type discovery, never by
``sase bob``, so importing ``pluggy`` here is fine.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import pluggy

from bob_sase.models import sase_block_digest as _sase_block_digest

#: The hook project sase's task-type discovery registers plugins under
#: (``sase.task_types.hookimpl`` is this same marker).
hookimpl = pluggy.HookimplMarker("sase_task_type")

TASK_TYPE_SPEC_SCHEMA_VERSION: Final = 1
BOB_TASK_TYPE: Final = "bob"
#: The bead size direct and research dispatches draft. sase never applies a
#: spec's ``default_size``, so the bridge passes this itself.
BOB_DEFAULT_SIZE: Final = "medium"
#: The bead size plan dispatches draft (``#plan`` recipe).
BOB_PLAN_SIZE: Final = "large"
#: Internal dispatch modes a ``bob`` bead can carry. New Bob requests use
#: ``#agent``; recipe content carries plan and research intent.
BOB_MODES: Final = ("direct", "plan", "research")
#: Allowed values for the optional ``research_linker`` bead data field.
RESEARCH_LINKER_VALUES: Final = ("false", "true")
#: The data field that marks a bead whose task is a question.
QUESTION_FIELD: Final = "question"
#: Its allowed values. The bridge leaves the field out rather than write ``false``.
QUESTION_VALUES: Final = ("false", "true")
#: ``request_digest`` is ``digest12``: 12 hex of SHA-256 over the request ID.
REQUEST_DIGEST_PATTERN: Final = "^[0-9a-f]{12}$"
#: ``sase_block_digest`` is ``sha256:`` plus 64 hex over the exact block text.
SASE_BLOCK_DIGEST_PATTERN: Final = "^sha256:[0-9a-f]{64}$"
#: The data field that ties a bead to the agents its block starts.
SWARM_FINGERPRINT_FIELD: Final = "swarm_fingerprint"
#: ``swarm_fingerprint`` is 64 hex, exactly as sase computes it.
SWARM_FINGERPRINT_PATTERN: Final = "^[0-9a-f]{64}$"
#: The section field holding the complete sanitized task mirror.
BOB_TASK_FIELD: Final = "bob_task"
#: The section field holding a redo generation's feedback.
REQUESTED_CHANGES_FIELD: Final = "requested_changes"
#: The section field holding the instructions inherited from parent notes.
AGENT_INSTRUCTIONS_FIELD: Final = "agent_instructions"
#: The section field naming the tasks this one links to.
LINKED_TASKS_FIELD: Final = "linked_tasks"
#: The section field quoting what the last run on the task returned.
PREVIOUS_RUN_FIELD: Final = "previous_run"
#: The fields that carry sanitized prose rather than bridge facts.
PROSE_FIELDS: Final = (
    BOB_TASK_FIELD,
    REQUESTED_CHANGES_FIELD,
    AGENT_INSTRUCTIONS_FIELD,
    LINKED_TASKS_FIELD,
    PREVIOUS_RUN_FIELD,
)

_DISPATCH_TO_TAG_MODE: Final[Mapping[str, str]] = {
    "direct": "agent",
    "plan": "agent",
    "research": "agent",
}


def mode_size(mode: str) -> str:
    """The bead size for dispatch ``mode`` (``large`` for ``plan``, else ``medium``)."""
    return BOB_PLAN_SIZE if mode == "plan" else BOB_DEFAULT_SIZE


def request_tag_mode(mode: str) -> str:
    """The active Bob tag for a dispatch mode (recipes carry plan/research)."""
    return _DISPATCH_TO_TAG_MODE.get(mode, "agent")


def _field(name: str, *, required: bool = True, **spec: Any) -> dict[str, Any]:
    return {"name": name, "required": required, "role": ["data"], **spec}


def _section_field(
    name: str,
    *,
    label: str,
    help: str,
    quoted: bool = True,
    mutable: bool = False,
    headed: bool = False,
) -> dict[str, Any]:
    """An optional prose field every bead surface shows as its own section.

    ``quoted`` text is data to agents; anything else is theirs to follow. The bridge
    may replace a ``mutable`` field after the draft. An older sase ignores that mark
    and refuses every edit. A ``headed`` text has headings of its own, which sase then
    shows as such and splits into ``parts``. An older sase ignores that mark too, and
    shows the text as it is.
    """
    field = {
        **_field(name, required=False, type="string", label=label, help=help),
        "role": ["data", "section"],
    }
    if quoted:
        field["quoted_data"] = True
    if mutable:
        field["mutable"] = True
    if headed:
        field["headed"] = True
    return field


def task_type_spec(
    *,
    enforcement: bool | None = None,
    delegated_parent_close: bool | None = None,
    sections: bool | None = None,
) -> dict[str, Any]:
    """A fresh copy of the ``bob`` task-type spec (``TaskTypeSpecWire``).

    With ``enforcement`` off (the default, and epic 2), the spec has no
    ``close`` key. With it on, ``close.require_evidence`` is true so a new
    ``bob`` bead is stamped ``close_requires_return``; when ``modes.plan``
    (or explicit ``delegated_parent_close=True``) is also enabled,
    ``close.delegated_parent_close`` is included so new ``bob`` beads opt into
    delegated task-parent rollup.

    ``sections`` declares the :data:`PROSE_FIELDS`. It defaults to the
    installed sase's own answer, the one the draft uses too; without section
    support the spec is unchanged.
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
            _field(
                "sase_block",
                required=False,
                type="string",
                label="SASE block",
                help="Task-owned SASE launch recipe stored as exact UTF-8",
            ),
            _field(
                "sase_block_digest",
                required=False,
                type="string",
                pattern=SASE_BLOCK_DIGEST_PATTERN,
                label="SASE block digest",
                help="SHA-256 digest of the exact sase_block payload (sha256:<64-hex>)",
            ),
            _field(
                SWARM_FINGERPRINT_FIELD,
                required=False,
                type="string",
                pattern=SWARM_FINGERPRINT_PATTERN,
                label="Swarm fingerprint",
                help="Hash of the agents sase_block starts; sase refuses any others",
            ),
            _field(
                QUESTION_FIELD,
                required=False,
                type="enum",
                values=list(QUESTION_VALUES),
                label="Question",
                help="Whether the task is a question, which `sase bob answer` answers",
            ),
        ],
    }
    if sections is None:
        from bob_sase.sase_api import task_type_sections_available

        sections = task_type_sections_available()
    if sections:
        spec["fields"] += [
            _section_field(
                BOB_TASK_FIELD,
                label="Bob Task",
                help="The Obsidian task as sanitized text: the complete mirror",
                mutable=True,
                headed=True,
            ),
            _section_field(
                REQUESTED_CHANGES_FIELD,
                label="Feedback",
                help="The changes Bryan asked for when this request is a redo",
            ),
            _section_field(
                AGENT_INSTRUCTIONS_FIELD,
                label="Instructions",
                help="What the area and project notes above the task tell every agent",
                quoted=False,
            ),
            _section_field(
                LINKED_TASKS_FIELD,
                label="Linked Tasks",
                help="The tasks this one links to, for context and never as scope",
            ),
            _section_field(
                PREVIOUS_RUN_FIELD,
                label="Previous Run",
                help="How the last run on the same task ended, and what it returned",
            ),
        ]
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
    sase_block: str | None = None,
    sase_block_digest: str | None = None,
    bob_task: str | None = None,
    requested_changes: str | None = None,
    agent_instructions: str | None = None,
    linked_tasks: str | None = None,
    previous_run: str | None = None,
    question: bool = False,
    swarm_fingerprint: str | None = None,
) -> dict[str, str]:
    """The ``task_type_fields`` the bridge stores on a drafted ``bob`` bead.

    ``sase_block`` and ``sase_block_digest`` travel together: the digest must
    be the exact :func:`~bob_sase.models.sase_block_digest` of the block, so a
    bead can never carry a block its digest does not vouch for.

    The :data:`PROSE_FIELDS` are stored exactly as given, with no length cap;
    pass them only when the spec declares them. A blank value is refused. Errors
    never quote the block or any prose.

    ``swarm_fingerprint`` goes with a block that starts several agents. sase compares it
    again at the launch, and starts nothing when it differs.

    ``question`` marks a question task's bead. An ordinary bead's fields are the
    same as before the marker existed.
    """
    if mode not in BOB_MODES:
        raise ValueError(f"unknown bob dispatch mode {mode!r}")
    if (sase_block is None) != (sase_block_digest is None):
        raise ValueError("sase_block and sase_block_digest must be given together")
    if sase_block is not None and sase_block_digest is not None:
        if not sase_block:
            raise ValueError("sase_block must not be empty")
        if _sase_block_digest(sase_block) != sase_block_digest:
            raise ValueError("sase_block_digest does not match sase_block")
    if swarm_fingerprint is not None and sase_block is None:
        raise ValueError("swarm_fingerprint needs its sase_block")
    prose = {
        BOB_TASK_FIELD: bob_task,
        REQUESTED_CHANGES_FIELD: requested_changes,
        AGENT_INSTRUCTIONS_FIELD: agent_instructions,
        LINKED_TASKS_FIELD: linked_tasks,
        PREVIOUS_RUN_FIELD: previous_run,
    }
    for name, value in prose.items():
        if value is not None and not value.strip():
            raise ValueError(f"{name} must not be blank")
    fields = {
        "request_digest": request_digest,
        "mode": mode,
        "generation": str(generation),
    }
    if mode == "research" and research_linker:
        fields["research_linker"] = "true"
    if sase_block is not None and sase_block_digest is not None:
        fields["sase_block"] = sase_block
        fields["sase_block_digest"] = sase_block_digest
    if swarm_fingerprint is not None:
        fields[SWARM_FINGERPRINT_FIELD] = swarm_fingerprint
    if question:
        fields[QUESTION_FIELD] = "true"
    fields.update({name: value for name, value in prose.items() if value is not None})
    return fields


def is_question_bead(fields: Mapping[str, str]) -> bool:
    """Whether a ``bob`` bead was drafted from a question task."""
    return fields.get(QUESTION_FIELD) == "true"


class BobTaskTypes:
    """Pluggy plugin exposing the ``bob`` task-type spec."""

    @hookimpl
    def task_type_specs(self) -> tuple[Mapping[str, Any], ...]:
        return (task_type_spec(),)


#: The ``sase_task_types`` entry point object.
BOB_TASK_TYPES: Final = BobTaskTypes()

__all__ = [
    "AGENT_INSTRUCTIONS_FIELD",
    "BOB_DEFAULT_SIZE",
    "BOB_MODES",
    "BOB_PLAN_SIZE",
    "BOB_TASK_FIELD",
    "BOB_TASK_TYPE",
    "BOB_TASK_TYPES",
    "LINKED_TASKS_FIELD",
    "PREVIOUS_RUN_FIELD",
    "PROSE_FIELDS",
    "QUESTION_FIELD",
    "QUESTION_VALUES",
    "REQUESTED_CHANGES_FIELD",
    "REQUEST_DIGEST_PATTERN",
    "RESEARCH_LINKER_VALUES",
    "SASE_BLOCK_DIGEST_PATTERN",
    "SWARM_FINGERPRINT_FIELD",
    "SWARM_FINGERPRINT_PATTERN",
    "BobTaskTypes",
    "bob_task_fields",
    "hookimpl",
    "is_question_bead",
    "mode_size",
    "request_tag_mode",
    "task_type_spec",
]
