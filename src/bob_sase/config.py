"""The ``bob_sase:`` config block.

Defaults ship in ``default_config.yml`` (the ``sase_config`` entry point), and
sase merges them under the user's own ``sase.yml``. This module reads the
merged block and validates it. It never raises on bad config: every problem
becomes an ``issues`` line that ``sase bob doctor`` reports, and the offending
key falls back to its default.

``sase`` is imported lazily, inside :func:`load_config`, so importing this
module (and the ``sase bob`` command module) stays cheap.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from importlib import resources
from types import MappingProxyType
from typing import Any

import yaml

CONFIG_KEY = "bob_sase"
DEFAULT_BOB_BIN = "bob"
#: Top-level ``bob_sase:`` keys, in ``default_config.yml`` order.
KNOWN_KEYS = (
    "bob_bin",
    "allow_public",
    "routes",
    "private_sources",
    "dispatch",
    "enforcement",
    "modes",
    "research",
    "gateway",
    "evidence_links",
    "linked_tasks",
    "live_updates",
    "standing_tasks",
    "swarms",
)
#: Retired enrollment lists: accepted for back-compat, ignored, one issue each.
RETIRED_KEYS: tuple[str, ...] = (
    "dispatch_ok",
    "public_ok",
)
#: Keys of the ``bob_sase.dispatch:`` block, in ``default_config.yml`` order.
DISPATCH_KEYS = (
    "enabled",
    "tick_launch_cap",
    "batch_gate_over",
    "settle_seconds",
    "heartbeat_seconds",
    "rest_seconds",
    "held_revoke_hours",
    "max_failed_launches",
    "default_model",
)
#: The longest that ``dispatch.rest_seconds`` may be.
MAX_REST_SECONDS = 300
#: Retired intake limits: accepted for back-compat, ignored, one issue each.
RETIRED_DISPATCH_KEYS: tuple[str, ...] = (
    "daily_cap",
    "unreviewed_hold",
)
#: Keys of the ``bob_sase.enforcement:`` block, in ``default_config.yml`` order.
ENFORCEMENT_KEYS = ("enabled",)
#: Keys of the ``bob_sase.modes:`` block, in ``default_config.yml`` order.
MODES_KEYS = ("plan", "research")
#: Keys of the ``bob_sase.research:`` block, in ``default_config.yml`` order.
RESEARCH_KEYS = ("linker",)
#: Keys of the ``bob_sase.gateway:`` block, in ``default_config.yml`` order.
GATEWAY_KEYS = ("gate_id",)
#: Keys of the ``bob_sase.evidence_links:`` block, in ``default_config.yml`` order.
EVIDENCE_LINKS_KEYS = ("enabled", "budget_seconds")
#: Keys of the ``bob_sase.linked_tasks:`` block, in ``default_config.yml`` order.
LINKED_TASKS_KEYS = ("enabled",)
#: Keys of the ``bob_sase.live_updates:`` block, in ``default_config.yml`` order.
LIVE_UPDATES_KEYS = ("enabled",)
#: Keys of the ``bob_sase.standing_tasks:`` block, in ``default_config.yml`` order.
STANDING_TASKS_KEYS = ("agent",)
#: Keys of the ``bob_sase.swarms:`` block, in ``default_config.yml`` order.
SWARMS_KEYS = ("enabled", "ask_over")


def _empty_routes() -> Mapping[str, str]:
    return MappingProxyType({})


@dataclass(frozen=True)
class DispatchConfig:
    """The ``bob_sase.dispatch:`` block: the ``#agent`` dispatch loop's knobs.

    Every default is inert: intake is off until ``enabled`` is set. Any routed
    project dispatches once exposure checks pass.
    """

    #: The intake kill switch. Harvest ignores it.
    enabled: bool = False
    #: Launches executed per tick (the burst breaker).
    tick_launch_cap: int = 5
    #: More new claims than this in one tick get one batch gate.
    batch_gate_over: int = 5
    #: A tag settles after two sightings at least this far apart.
    settle_seconds: int = 10
    #: A sighting of an agent that is otherwise unchanged is written to its note this
    #: long after the last one. 0 writes every tick.
    heartbeat_seconds: int = 600
    #: How long a machine with nothing to do goes without a full tick, as long as a
    #: cheap look each minute finds nothing new. 0 runs every tick in full.
    rest_seconds: int = MAX_REST_SECONDS
    #: A request held this long is handed to ordinary triage.
    held_revoke_hours: int = 24
    #: Failed launches before a request is handed to ordinary triage.
    max_failed_launches: int = 2
    #: Model of a task worker whose ``sase`` block sets none. Empty leaves the
    #: choice to the bead size.
    default_model: str = ""

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EnforcementConfig:
    """The ``bob_sase.enforcement:`` block: the return contract's kill switch.

    Default off: the ``bob`` spec, worker instructions, and harvest mapping
    stay byte-identical to epic 2 until rollout-3 flips this.
    """

    enabled: bool = False

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ModesConfig:
    """The ``bob_sase.modes:`` block: default-off switches for plan/research."""

    plan: bool = False
    research: bool = False

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ResearchConfig:
    """The ``bob_sase.research:`` block: ``#research_swarm`` recipe options."""

    linker: bool = False

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GatewayConfig:
    """The ``bob_sase.gateway:`` block: Agent Note ``gate_id`` publication.

    Default off: harvest never passes ``--gate-id``, matching epic 4.
    """

    gate_id: bool = False

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EvidenceLinksConfig:
    """The ``bob_sase.evidence_links:`` block: host-resolved evidence links.

    Default on: evidence writes ask ``sase artifact resolve`` for pinned
    links and send ``{text, link}`` objects to bob, failing open to plain
    strings on any resolver or bob refusal.
    """

    #: Master kill switch: ``False`` keeps every evidence write plain strings.
    enabled: bool = True
    #: Total resolver seconds per harvest pass; notes past it stay plain.
    budget_seconds: int = 30

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LinkedTasksConfig:
    """The ``bob_sase.linked_tasks:`` block: a Bob task's links on its bead."""

    #: ``False`` reads no linked task, writes no bead link or section for one, copies
    #: none, checks for no later links, and leaves links in the task's text as Bob
    #: displays them.
    enabled: bool = True

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LiveUpdatesConfig:
    """The ``bob_sase.live_updates:`` block: later edits to a task reach its bead."""

    #: ``False`` keeps the text a bead was drafted with, and a task edited before its
    #: launch is held as ``task changed``.
    enabled: bool = False

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StandingTasksConfig:
    """The ``bob_sase.standing_tasks:`` block: tasks for runs that Bryan reviews."""

    #: ``False`` makes the task without ``#agent``, so nothing starts until it is
    #: tagged.
    agent: bool = True

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SwarmsConfig:
    """The ``bob_sase.swarms:`` block: ``sase`` blocks that start several agents.

    Neither key affects a declared swarm such as ``#research_swarm``.
    """

    #: ``False`` refuses such a block. ``True`` also needs ``enforcement.enabled``.
    enabled: bool = False
    #: A swarm with more agents than this gets a Launch/Drop gate of its own.
    ask_over: int = 8

    def summary(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BobSaseConfig:
    """Effective ``bob_sase:`` settings plus any problems found reading them."""

    bob_bin: str = DEFAULT_BOB_BIN
    allow_public: bool = False
    routes: Mapping[str, str] = field(default_factory=_empty_routes)
    private_sources: tuple[str, ...] = ()
    dispatch: DispatchConfig = field(default_factory=DispatchConfig)
    enforcement: EnforcementConfig = field(default_factory=EnforcementConfig)
    modes: ModesConfig = field(default_factory=ModesConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    evidence_links: EvidenceLinksConfig = field(default_factory=EvidenceLinksConfig)
    linked_tasks: LinkedTasksConfig = field(default_factory=LinkedTasksConfig)
    live_updates: LiveUpdatesConfig = field(default_factory=LiveUpdatesConfig)
    standing_tasks: StandingTasksConfig = field(default_factory=StandingTasksConfig)
    swarms: SwarmsConfig = field(default_factory=SwarmsConfig)
    source: str = "defaults"
    issues: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        """A JSON-safe summary for ``status`` and ``doctor``."""
        return {
            "source": self.source,
            "bob_bin": self.bob_bin,
            "allow_public": self.allow_public,
            "routes": dict(self.routes),
            "private_sources": list(self.private_sources),
            "dispatch": self.dispatch.summary(),
            "enforcement": self.enforcement.summary(),
            "modes": self.modes.summary(),
            "research": self.research.summary(),
            "gateway": self.gateway.summary(),
            "evidence_links": self.evidence_links.summary(),
            "linked_tasks": self.linked_tasks.summary(),
            "live_updates": self.live_updates.summary(),
            "standing_tasks": self.standing_tasks.summary(),
            "swarms": self.swarms.summary(),
            "issues": list(self.issues),
        }


def parse_config(block: object, *, source: str) -> BobSaseConfig:
    """Validate one raw ``bob_sase:`` block into a :class:`BobSaseConfig`."""
    issues: list[str] = []
    if block is None:
        block = {}
    if not isinstance(block, Mapping):
        return BobSaseConfig(
            source=source,
            issues=(f"{CONFIG_KEY}: expected a mapping, got {_type_name(block)}",),
        )

    for key in block:
        if key in RETIRED_KEYS:
            issues.append(_retired_key_issue(str(key), block.get(key)))
            continue
        if key not in KNOWN_KEYS:
            issues.append(_unknown_key_issue(str(key), KNOWN_KEYS, CONFIG_KEY))

    bob_bin = _read(block, "bob_bin", DEFAULT_BOB_BIN, _as_bob_bin, issues)
    allow_public = _read(block, "allow_public", False, _as_bool, issues)
    # A partial update may still carry the retired public_ok list alongside
    # the new switch. Keep the policy off until the retired key is removed.
    if "public_ok" in block and block.get("public_ok") is not None and allow_public:
        allow_public = False
    routes = _read(block, "routes", _empty_routes(), _as_routes, issues)
    no_names: tuple[str, ...] = ()
    private_sources = _read(block, "private_sources", no_names, _as_stem_list, issues)
    dispatch = _read_dispatch(block.get("dispatch"), issues)
    enforcement = _read_enforcement(block.get("enforcement"), issues)
    modes = _read_modes(block.get("modes"), issues)
    research = _read_research(block.get("research"), issues)
    gateway = _read_gateway(block.get("gateway"), issues)
    evidence_links = _read_evidence_links(block.get("evidence_links"), issues)
    linked_tasks = _read_linked_tasks(block.get("linked_tasks"), issues)
    live_updates = _read_live_updates(block.get("live_updates"), issues)
    standing_tasks = _read_standing_tasks(block.get("standing_tasks"), issues)
    swarms = _read_swarms(block.get("swarms"), issues)
    return BobSaseConfig(
        bob_bin=bob_bin,
        allow_public=allow_public,
        routes=routes,
        private_sources=private_sources,
        dispatch=dispatch,
        enforcement=enforcement,
        modes=modes,
        research=research,
        gateway=gateway,
        evidence_links=evidence_links,
        linked_tasks=linked_tasks,
        live_updates=live_updates,
        standing_tasks=standing_tasks,
        swarms=swarms,
        source=source,
        issues=tuple(issues),
    )


def _read_dispatch(block: object, issues: list[str]) -> DispatchConfig:
    """Validate ``bob_sase.dispatch:`` key by key; a bad key keeps its default."""
    defaults = DispatchConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.dispatch"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key in RETIRED_DISPATCH_KEYS:
            issues.append(_retired_dispatch_key_issue(str(key)))
            continue
        if key not in DISPATCH_KEYS:
            issues.append(_unknown_key_issue(str(key), DISPATCH_KEYS, where))
    values: dict[str, Any] = {}
    for key in DISPATCH_KEYS:
        values[key] = _read(
            block,
            key,
            getattr(defaults, key),
            _DISPATCH_COERCERS[key],
            issues,
            where=where,
        )
    return replace(defaults, **values)


def _read_enforcement(block: object, issues: list[str]) -> EnforcementConfig:
    """Validate ``bob_sase.enforcement:``; a bad key keeps its default."""
    defaults = EnforcementConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.enforcement"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in ENFORCEMENT_KEYS:
            issues.append(_unknown_key_issue(str(key), ENFORCEMENT_KEYS, where))
    enabled = _read(block, "enabled", defaults.enabled, _as_bool, issues, where=where)
    return replace(defaults, enabled=enabled)


def _read_modes(block: object, issues: list[str]) -> ModesConfig:
    """Validate ``bob_sase.modes:``; bad values fall back to ``False``."""
    defaults = ModesConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.modes"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in MODES_KEYS:
            issues.append(_unknown_key_issue(str(key), MODES_KEYS, where))
    plan = _read(block, "plan", defaults.plan, _as_bool, issues, where=where)
    research = _read(
        block, "research", defaults.research, _as_bool, issues, where=where
    )
    return replace(defaults, plan=plan, research=research)


def _read_research(block: object, issues: list[str]) -> ResearchConfig:
    """Validate ``bob_sase.research:``; bad values fall back to ``False``."""
    defaults = ResearchConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.research"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in RESEARCH_KEYS:
            issues.append(_unknown_key_issue(str(key), RESEARCH_KEYS, where))
    linker = _read(block, "linker", defaults.linker, _as_bool, issues, where=where)
    return replace(defaults, linker=linker)


def _read_gateway(block: object, issues: list[str]) -> GatewayConfig:
    """Validate ``bob_sase.gateway:``; a bad key keeps its default."""
    defaults = GatewayConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.gateway"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in GATEWAY_KEYS:
            issues.append(_unknown_key_issue(str(key), GATEWAY_KEYS, where))
    gate_id = _read(block, "gate_id", defaults.gate_id, _as_bool, issues, where=where)
    return replace(defaults, gate_id=gate_id)


def _read_linked_tasks(block: object, issues: list[str]) -> LinkedTasksConfig:
    """Validate ``bob_sase.linked_tasks:``; a bad key keeps its default."""
    defaults = LinkedTasksConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.linked_tasks"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in LINKED_TASKS_KEYS:
            issues.append(_unknown_key_issue(str(key), LINKED_TASKS_KEYS, where))
    enabled = _read(block, "enabled", defaults.enabled, _as_bool, issues, where=where)
    return replace(defaults, enabled=enabled)


def _read_live_updates(block: object, issues: list[str]) -> LiveUpdatesConfig:
    """Validate ``bob_sase.live_updates:``; a bad key keeps its default."""
    defaults = LiveUpdatesConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.live_updates"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in LIVE_UPDATES_KEYS:
            issues.append(_unknown_key_issue(str(key), LIVE_UPDATES_KEYS, where))
    enabled = _read(block, "enabled", defaults.enabled, _as_bool, issues, where=where)
    return replace(defaults, enabled=enabled)


def _read_standing_tasks(block: object, issues: list[str]) -> StandingTasksConfig:
    """Validate ``bob_sase.standing_tasks:``; a bad key keeps its default."""
    defaults = StandingTasksConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.standing_tasks"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in STANDING_TASKS_KEYS:
            issues.append(_unknown_key_issue(str(key), STANDING_TASKS_KEYS, where))
    agent = _read(block, "agent", defaults.agent, _as_bool, issues, where=where)
    return replace(defaults, agent=agent)


def _read_swarms(block: object, issues: list[str]) -> SwarmsConfig:
    """Validate ``bob_sase.swarms:``; a bad key keeps its default."""
    defaults = SwarmsConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.swarms"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in SWARMS_KEYS:
            issues.append(_unknown_key_issue(str(key), SWARMS_KEYS, where))
    enabled = _read(block, "enabled", defaults.enabled, _as_bool, issues, where=where)
    ask_over = _read(
        block, "ask_over", defaults.ask_over, _as_count(0), issues, where=where
    )
    return replace(defaults, enabled=enabled, ask_over=ask_over)


def _read_evidence_links(block: object, issues: list[str]) -> EvidenceLinksConfig:
    """Validate ``bob_sase.evidence_links:``; a bad key keeps its default."""
    defaults = EvidenceLinksConfig()
    if block is None:
        return defaults
    where = f"{CONFIG_KEY}.evidence_links"
    if not isinstance(block, Mapping):
        issues.append(
            f"{where}: expected a mapping, got {_type_name(block)}; using the defaults"
        )
        return defaults
    for key in block:
        if key not in EVIDENCE_LINKS_KEYS:
            issues.append(_unknown_key_issue(str(key), EVIDENCE_LINKS_KEYS, where))
    enabled = _read(block, "enabled", defaults.enabled, _as_bool, issues, where=where)
    budget_seconds = _read(
        block,
        "budget_seconds",
        defaults.budget_seconds,
        _as_count(0),
        issues,
        where=where,
    )
    return replace(defaults, enabled=enabled, budget_seconds=budget_seconds)


def load_config(root: Mapping[str, Any] | None = None) -> BobSaseConfig:
    """Return the effective config.

    With ``root`` (a whole merged sase config), read its ``bob_sase:`` block.
    Without it, ask the installed sase for its merged config, falling back to
    this package's own defaults when sase cannot load one.
    """
    if root is not None:
        return parse_config(root.get(CONFIG_KEY), source="sase config")
    try:
        from sase.config import load_merged_config

        merged = load_merged_config()
    except Exception as exc:  # sase missing or its config unreadable
        defaults = load_packaged_defaults()
        return replace(
            defaults,
            source="packaged defaults",
            issues=(
                *defaults.issues,
                f"could not load the merged sase config ({exc}); "
                "using sase-bob's packaged defaults",
            ),
        )
    if not isinstance(merged, Mapping):
        return parse_config(None, source="sase config")
    return parse_config(merged.get(CONFIG_KEY), source="sase config")


def load_packaged_defaults() -> BobSaseConfig:
    """Parse this package's ``default_config.yml``."""
    text = resources.files("bob_sase").joinpath("default_config.yml").read_text()
    raw = yaml.safe_load(text) or {}
    block = raw.get(CONFIG_KEY) if isinstance(raw, Mapping) else None
    return parse_config(block, source="packaged defaults")


# --------------------------------------------------------------------------- #
# Coercers: each returns the typed value or raises ValueError with a reason.
# --------------------------------------------------------------------------- #


def _read[T](
    block: Mapping[Any, Any],
    key: str,
    default: T,
    coerce: Callable[[object], T],
    issues: list[str],
    *,
    where: str = CONFIG_KEY,
) -> T:
    if key not in block or block[key] is None:
        return default
    try:
        return coerce(block[key])
    except ValueError as exc:
        issues.append(f"{where}.{key}: {exc}; using the default")
        return default


def _as_bob_bin(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty string (an executable name or path)")
    return value.strip()


def _as_stem_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError("expected a list of Bob note stems")
    return tuple(dict.fromkeys(item.strip() for item in value))


def _as_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value


def _as_count(minimum: int, maximum: int | None = None) -> Callable[[object], int]:
    """A coercer for whole numbers from ``minimum``, up to ``maximum`` if given."""
    wanted = f"of at least {minimum}"
    if maximum is not None:
        wanted = f"from {minimum} to {maximum}"

    def coerce(value: object) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < minimum
            or (maximum is not None and value > maximum)
        ):
            raise ValueError(f"expected a whole number {wanted}")
        return value

    return coerce


def _as_model(value: object) -> str:
    """One ``@alias`` or ``[provider/]model`` token; empty means "not set".

    Only the shape is checked here. ``sase bob doctor`` asks sase whether the
    model exists.
    """
    if not isinstance(value, str):
        raise ValueError('expected a model such as "@xlarge", or "" for none')
    model = value.strip()
    if "|" in model or any(char.isspace() for char in model):
        raise ValueError(
            'expected one model such as "@xlarge", without spaces or a `|` selector'
        )
    return model


#: One coercer per ``DISPATCH_KEYS`` entry. A cap of 0 stops that stage; the
#: revoke clocks need at least 1.
_DISPATCH_COERCERS: Mapping[str, Callable[[object], Any]] = MappingProxyType(
    {
        "enabled": _as_bool,
        "tick_launch_cap": _as_count(0),
        "batch_gate_over": _as_count(0),
        "settle_seconds": _as_count(0),
        "heartbeat_seconds": _as_count(0),
        "rest_seconds": _as_count(0, MAX_REST_SECONDS),
        "held_revoke_hours": _as_count(1),
        "max_failed_launches": _as_count(1),
        "default_model": _as_model,
    }
)


def _as_routes(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in value.items()
    ):
        raise ValueError("expected a mapping of Bob note stem -> SASE project name")
    return MappingProxyType({k.strip(): v.strip() for k, v in value.items()})


def _unknown_key_issue(key: str, known: tuple[str, ...], where: str) -> str:
    close = difflib.get_close_matches(key, known, n=1)
    hint = f" (did you mean `{close[0]}`?)" if close else ""
    return f"{where}.{key}: unknown key{hint}; it is ignored"


def _retired_key_issue(key: str, value: object) -> str:
    base = f"{CONFIG_KEY}.{key} is retired and ignored; remove it to clear this warning"
    if key == "public_ok" and value is not None:
        return (
            f"{base}; public output stays off while this key is present "
            "even when bob_sase.allow_public is true"
        )
    if key == "dispatch_ok":
        return f"{base}; every routed project is now dispatchable"
    return base


def _retired_dispatch_key_issue(key: str) -> str:
    base = (
        f"{CONFIG_KEY}.dispatch.{key} is retired and ignored; "
        "remove it to clear this warning"
    )
    if key == "daily_cap":
        return f"{base}; requests are no longer capped per day"
    return f"{base}; returns awaiting review no longer hold requests"


def _type_name(value: object) -> str:
    return type(value).__name__


__all__ = [
    "CONFIG_KEY",
    "DEFAULT_BOB_BIN",
    "DISPATCH_KEYS",
    "ENFORCEMENT_KEYS",
    "GATEWAY_KEYS",
    "KNOWN_KEYS",
    "MODES_KEYS",
    "RESEARCH_KEYS",
    "RETIRED_DISPATCH_KEYS",
    "RETIRED_KEYS",
    "SWARMS_KEYS",
    "BobSaseConfig",
    "DispatchConfig",
    "EnforcementConfig",
    "GatewayConfig",
    "ModesConfig",
    "ResearchConfig",
    "SwarmsConfig",
    "load_config",
    "load_packaged_defaults",
    "parse_config",
]
