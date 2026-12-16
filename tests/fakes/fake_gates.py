"""In-memory :class:`~bob_sase.sase_api.Gates` and ``Launcher`` for gate tests.

:class:`FakeGates` keeps every launch-gate spec by request ID and models the
lifecycle the bridge reads: ``create`` is idempotent by request ID (like
sase's ``create_gate``), :meth:`FakeGates.answer` marks a gate answered (as a
reviewer's tap does, before its command runs), and ``cancel`` closes a
pending gate. ``command_script`` returns the body untouched, so a test can
read which gate and option a command names.

:class:`FakeLauncher` records each submitted launch and acknowledges it with
a synthetic proc ID, unless ``fail_next`` makes the next submit raise.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from bob_sase.sase_api import GateRef, GateState, LaunchAck, SaseApiError


@dataclass
class FakeGates:
    specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    states: dict[str, GateState] = field(default_factory=dict)
    creates: list[str] = field(default_factory=list)
    #: Every create payload, including idempotent retries, before dedupe.
    payloads: list[dict[str, Any]] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)
    fail_create: bool = False

    def create(self, spec: Mapping[str, Any]) -> GateRef:
        request_id = str(spec["request_id"])
        self.payloads.append(dict(spec))
        self.creates.append(request_id)
        if self.fail_create:
            raise SaseApiError("gate_create", RuntimeError("injected"))
        if request_id not in self.specs:
            self.specs[request_id] = dict(spec)
            self.states[request_id] = "pending"
        return GateRef(request_id=request_id, notification_id=f"n-{request_id}")

    def state(self, request_id: str) -> GateState:
        return self.states.get(request_id, "missing")

    def cancel(self, request_id: str, *, reason: str) -> bool:
        self.cancels.append(request_id)
        if self.states.get(request_id) != "pending":
            return False
        self.states[request_id] = "cancelled"
        return True

    def command_script(self, body: str) -> str:
        return body

    def presentation(self, request_id: str) -> tuple[str, ...]:
        spec = self.specs.get(request_id)
        if spec is None:
            return ()
        pres = spec.get("presentation") or {}
        title = pres.get("title") or ""
        notes = list(pres.get("notes") or [])
        parts = [str(title)] if title else []
        parts.extend(str(note) for note in notes)
        return tuple(parts)

    # Test helpers ------------------------------------------------------

    def answer(self, request_id: str) -> None:
        assert self.states[request_id] == "pending", self.states[request_id]
        self.states[request_id] = "answered"

    def pending(self) -> list[str]:
        return [rid for rid, state in self.states.items() if state == "pending"]

    def title(self, request_id: str) -> str:
        return str(self.specs[request_id]["presentation"]["title"])

    def notes(self, request_id: str) -> list[str]:
        return list(self.specs[request_id]["presentation"]["notes"])


@dataclass
class FakeLauncher:
    submits: list[tuple[str, str]] = field(default_factory=list)
    fail_next: bool = False

    def submit(self, project: str, bead_id: str) -> LaunchAck:
        self.submits.append((project, bead_id))
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("the launch crashed after it was handed off")
        return LaunchAck(proc_id=f"proc-{len(self.submits)}", status="running")

    def beads(self) -> list[str]:
        return [bead for _, bead in self.submits]
