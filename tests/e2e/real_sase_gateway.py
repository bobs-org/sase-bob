"""Exercise the real loopback gateway from the built Obsidian plugin.

This module runs only in real_sase_driver's private environment. Credentials
stay in memory and in the driver's disposable device storage outside the vault.
Only non-sensitive checks and counts cross back to pytest.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier
from typing import Any
from uuid import uuid4

import sase_core_rs
import yaml
from sase.notification_gates.paths import bundle_paths

from bob_sase.ledger.rows import ledger_path
from e2e.privacy import dump_sqlite
from e2e.real_sase_harness import RealSaseWorld

Json = dict[str, Any]


def _read(path: Path) -> Json:
    return json.loads(path.read_bytes())


def _note(world: RealSaseWorld, stem: str) -> Json:
    return yaml.safe_load(world.agent_note_text(stem).split("---", 2)[1])


def _set_prefix(beads: Path) -> None:
    # Use a conventional short bead prefix, independent of the fixture's
    # gh_* directory key, so a leaked project key cannot hide in a stem.
    from sase.bead.config import load_config, save_config

    save_config(beads, dict(load_config(beads), issue_prefix="garden"))


def _enable(world: RealSaseWorld) -> None:
    from sase.config.core import clear_config_cache

    config = world.home / ".config/sase/sase.yml"
    data = _read(config)
    data["bob_sase"]["gateway"] = {"gate_id": True}
    config.write_text(json.dumps(data))
    clear_config_cache()
    assert world.config().gateway.gate_id
    with (world.root / "bob-config.yml").open("a") as out:
        out.write(
            "agent_card:\n  gateway_answers: true\n"
            "agents_dash:\n  enabled: true\n  status_bar: true\n"
        )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Gateway:
    def __init__(self, world: RealSaseWorld) -> None:
        self.world = world
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.state = world.sase_home / "mobile_gateway"
        self.storage = world.root / "device.json"
        self.audit = self.state / "audit.jsonl"
        self.counter = world.root / "bridge.jsonl"
        self.credential: Json = {}
        self.code = ""

    @contextmanager
    def running(self) -> Iterator[None]:
        wrapper = self.world.root / "count-bridge"
        # Keep the executable short even for a deep venv shebang. Run the
        # source CLI with only the final provider spawn boundary intercepted.
        wrapper.write_text(
            "#!/bin/sh\nexec "
            + shlex.join(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import sys; "
                    f"sys.path.insert(0, {str(Path(__file__).parents[1])!r}); "
                    "from e2e.real_sase_gateway import _bridge; _bridge()",
                    self.world.env["SASE_BIN"],
                ]
            )
            + ' "$@"\n'
        )
        wrapper.chmod(0o700)
        env = dict(
            os.environ,
            SASE_MOBILE_NOTIFICATION_BRIDGE_COMMAND=shlex.quote(str(wrapper)),
        )
        proc = subprocess.Popen(
            [
                os.environ["SASE_GATEWAY_BIN"],
                "--bind",
                f"127.0.0.1:{self.port}",
                "--sase-home",
                str(self.world.sase_home),
            ],
            cwd=self.world.root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError(f"gateway failed to start ({proc.poll()})")
                try:
                    status, health = self.http("health")
                except ConnectionRefusedError:
                    time.sleep(0.05)
                    continue
                assert status == 200 and health["status"] == "ok"
                assert health["pairing"]["issuance"] == "owner_local_v1"
                break
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            self.storage.unlink(missing_ok=True)

    def http(
        self, route: str, body: Json | None = None, *, token: str | None = None
    ) -> tuple[int, Json]:
        if token is None:
            token = self.credential.get("token")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(
                "GET" if body is None else "POST",
                "/api/v1/" + route,
                None if body is None else json.dumps(body),
                headers,
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def pair(self) -> None:
        # The binding appends mobile_gateway to the state root.
        challenge = sase_core_rs.mobile_pairing_issue(
            {"schema_version": 1, "state_root": str(self.world.sase_home)}
        )
        self.code = challenge["code"]
        result = self.plugin(
            "pair", url=self.url, pairingId=challenge["pairing_id"], code=self.code
        )
        assert result["ok"] and self.credential["token"] and self.code, result[
            "requests"
        ]
        assert result["credential"]["deviceId"] == self.credential["deviceId"]
        assert result["credential"]["url"] == self.url
        assert result["requestCount"] == 1

    def scan(self, data: bytes) -> None:
        for secret in (self.code, self.credential.get("token")):
            if secret and secret.encode() in data:
                raise AssertionError(
                    "gateway credential leaked into a captured surface"
                )

    def plugin(self, command: str, **options: Any) -> Json:
        driver = Path(os.environ["BOB_PLUGINS_SOURCE"]) / (
            "scripts/e2e-epic5-gateway-driver.cjs"
        )
        args = [os.environ["E2E_NODE_BIN"]]
        if options.get("mobile"):
            # Fail even if the plugin catches a forbidden subprocess exception.
            guard = self.world.root / "no-subprocess.cjs"
            guard.write_text(
                "const cp = require('node:child_process');\n"
                "for (const k of ['exec','execFile','spawn','fork',"
                "'execSync','execFileSync','spawnSync']) {\n"
                "  cp[k] = () => process.exit(91);\n}\n"
            )
            args.extend(["--require", str(guard)])
        proc = subprocess.run(
            [*args, str(driver), command],
            input=json.dumps(
                dict(
                    vaultDir=str(self.world.vault),
                    storagePath=str(self.storage),
                    waitMs=30000,
                    **options,
                )
            ).encode(),
            capture_output=True,
            cwd=self.world.root,
            timeout=45,
        )
        if command == "pair" and self.storage.exists():
            # One stored value: {version, gateways: [row, ...], defaultKey}.
            (stored,) = _read(self.storage).values()
            (self.credential,) = (
                row for row in stored["gateways"] if row["url"] == self.url
            )
        self.scan(proc.stdout)
        self.scan(proc.stderr)
        if proc.returncode:
            raise AssertionError(f"plugin {command} exited {proc.returncode}")
        result = json.loads(proc.stdout)
        spy = result["spy"]
        assert spy["saveDataCalls"] == spy["vaultWriteCalls"] == 0
        assert "gh_" not in result.get("domHtml", "")
        assert "gh_" not in result.get("domText", "")
        return result

    def calls(self) -> list[str]:
        if not self.counter.exists():
            return []
        return [
            json.loads(line)["operation"]
            for line in self.counter.read_text().splitlines()
        ]

    def detail(self, notification: str) -> Json:
        status, result = self.http(f"notifications/{notification}")
        assert status == 200
        return result["action"]

    def answer(
        self, stem: str, bundle: Path, kind: str, option: str, *, double: bool = False
    ) -> Json:
        note = _note(self.world, stem)
        assert note["state"] == "needs_you"
        notification = note["gate_id"]
        request = _read(bundle / "request.json")
        assert notification == request["notification_id"] != request["request_id"]
        action = self.detail(notification)
        assert action["kind"] == kind and action["state"] == "available", (
            action["kind"],
            action["state"],
        )
        assert action["gate_id"] == request["request_id"]
        assert action["gate_version"] == "v3:" + request["hashes"]["request"]
        if kind == "user_question":
            route = f"question/{notification}/answer"
            expected = ["Blue", "Green"]
            assert [o["label"] for o in action["questions"][0]["options"]] == expected
        else:
            route = f"gate/{notification}"
            expected = [
                "+".join(o["id"] for o in branch["options"])
                for branch in action["branches"]
                if all(
                    not o.get("inputs") and not o.get("requires_tty")
                    for o in branch["options"]
                )
            ]
        before = self.calls()
        result = self.plugin(
            "card-answer", stem=stem, optionId=option, doubleTap=double
        )
        assert result["ok"], (result["finalView"], result["requests"])
        view = result["initialView"]
        assert view["gateId"] == action["gate_id"]
        assert view["gateVersion"] == action["gate_version"]
        assert [o["id"] for o in result["renderedOptions"]] == expected
        # The card also downloads the plan it asks about. The driver hides the
        # token at the end of that URL.
        plan = f"{self.url}/api/v1/attachments/…"
        downloads = [("GET", plan, 200)] if kind == "plan_approval" else []
        assert [(r["method"], r["url"], r["status"]) for r in result["requests"]] == [
            ("GET", f"{self.url}/api/v1/notifications/{notification}", 200),
            *downloads,
            ("POST", f"{self.url}/api/v1/actions/{route}", 200),
        ]
        if double:
            assert result["doubleTapIgnored"]
        operation = "question-action" if kind == "user_question" else "gate-action"
        assert self.calls() == [*before, operation]
        call = json.loads(self.counter.read_text().splitlines()[-1])
        assert call["expected_gate_id"] == action["gate_id"]
        assert call["expected_version"] == action["gate_version"]
        assert call["idempotent"]
        response = _read(bundle / "response.json")
        assert response["selected_option_ids"] == (
            ["submit"] if kind == "user_question" else option.split("+")
        )
        return response


def _pending(world: RealSaseWorld) -> tuple[str, Path]:
    result = world.observe_and_settle()
    assert not result.errors, result.errors
    request = world.request()
    assert request.bead_id and request.gate_request_id
    assert world.gates.state(request.gate_request_id) == "pending"
    note = _note(world, request.bead_id)
    assert note["state"] == "needs_you"
    assert note["gate_id"] == request.gate_notification_id
    return request.bead_id, bundle_paths("custom", request.gate_request_id).root


def _credentials(gw: Gateway) -> Json:
    world = gw.world
    db = ledger_path(world.env)
    files = [p for p in world.vault.rglob("*") if p.is_file()]
    files.extend([gw.audit, gw.state / "action_idempotency.json", db, gw.counter])
    wal = db.with_name(db.name + "-wal")
    if wal.exists():
        files.append(wal)
    for path in files:
        gw.scan(path.read_bytes())
    rows = dump_sqlite(db)
    assert rows
    gw.scan(json.dumps(rows).encode())
    return {"files_scanned": len(files), "bridge_calls": len(gw.calls())}


def _mobile(gw: Gateway, stem: str) -> Json:
    before = gw.audit.read_bytes()
    report = gw.plugin("mobile-fallback", stem=stem, mobile=True)
    assert not report["errors"]
    assert report["state"] == "fallback"
    assert report["buttonCount"] == report["requestCount"] == 0
    prefix = _note(gw.world, stem)["gate_id"][:12]
    assert report["gatePrefix"] == prefix and prefix in report["domText"]
    assert report["direction"] in report["domText"]
    assert gw.audit.read_bytes() == before
    return {"headline": report["headline"], "direction": report["direction"]}


def run_gateway_scenario(world: RealSaseWorld, scenario: str) -> Json:
    if scenario in ("turns", "inert"):
        return _turns(world, inert=scenario == "inert")
    world.setup()
    _set_prefix(world.beads_dir)
    _enable(world)
    gw = Gateway(world)
    if scenario == "dash":
        return _dash(gw)
    stem, bundle = _pending(world)
    with gw.running():
        gw.pair()
        if scenario == "mobile":
            return _mobile(gw, stem)
        if scenario == "safety":
            return _safety(gw, stem, bundle)
        assert scenario in ("custom", "credentials")
        gw.answer(stem, bundle, "custom_gate", "drop")
        assert not world.tick().errors
        note = _note(world, stem)
        assert not note.get("gate_id")
        if scenario == "credentials":
            return _credentials(gw)
        return {"cleared": note["state"]}


def _dash(gw: Gateway) -> Json:
    from e2e.harness import PROJECT_NAME

    world = gw.world
    bob = world.bob()
    states = {
        "garden-a1": "running",
        "garden-b2": "needs_you",
        "garden-c3": "failed",
        "garden-d4": "review",
        "garden-e5": "review_thin",
        "garden-f6": "held",
        "garden-g7": "accepted",
        "garden-h8": "dropped",
    }
    world.write_tasks(*(f"- [ ] #task Check {s} #agent ^{s}" for s in states))
    requests = {}

    def claim(stem: str, task: str, previous: str | None = None) -> None:
        requests[stem] = str(uuid4())
        bob.claim(
            task=f"garden-lab:{task}",
            bead=stem,
            request=requests[stem],
            project=PROJECT_NAME,
            mode="direct",
            supersedes=previous,
        )

    def update(stem: str, state: str) -> None:
        bob.dispatch_update(agent=stem, request=requests[stem], state=state)

    def accept(stem: str) -> None:
        world._run(
            [str(world.bob_bin), "agents", "accept", "--agent", stem], cwd=world.root
        )

    for stem, state in states.items():
        if state == "running":
            claim("garden-old", stem)
            update("garden-old", "failed")
            claim(stem, stem, "garden-old")
            assert _note(world, "garden-old")["next"] == stem
        else:
            claim(stem, stem)
        update(stem, "review" if state == "accepted" else state)
        if state == "accepted":
            accept(stem)
        assert _note(world, stem)["state"] == state

    report = gw.plugin("status-bar-and-dash")
    assert report["requestCount"] == 0
    assert "gh_" not in json.dumps(report)
    assert {
        row["projectLabel"]
        for section in report["dashModel"]["sections"]
        for row in section["rows"]
    } == {PROJECT_NAME}
    bar = report["statusBar"]
    assert bar["visible"] and not bar["hiddenClass"] and bar["total"] == 5
    expected = {
        "running": ["garden-a1"],
        "needs_you": ["garden-b2"],
        "failed": ["garden-c3"],
        "review": ["garden-d4", "garden-e5"],
    }
    assert report["filteredQueues"].keys() == expected.keys()
    for section, stems in expected.items():
        queue = report["filteredQueues"][section]
        assert queue["activeFilter"] == section
        assert sorted(queue["rowStems"]) == stems
    assert [b["text"] for b in bar["buttonLabels"]] == [
        s["text"] for s in bar["segments"]
    ]
    for stem, state in states.items():
        if state in ("review", "review_thin"):
            accept(stem)
        elif state not in ("accepted", "dropped"):
            update(stem, "dropped")
    zero = gw.plugin("status-bar-and-dash")["statusBar"]
    assert not zero["visible"] and not zero["buttonLabels"]
    return {
        "counts": {s["glyph"]: s["count"] for s in bar["segments"]},
        "collapsed": zero["hiddenClass"] and zero["ariaHidden"] == "true",
    }


def _card_safety(gw: Gateway, stem: str, state: str, **options: Any) -> Json:
    card = gw.plugin("card-safety", stem=stem, **options)
    assert card["state"] == state, (card["state"], card["requests"])
    assert card["buttonCount"] == 0 and card["requestCount"] == 1
    return card


def _action(gw: Gateway, notification: str) -> tuple[str, Json]:
    detail = gw.detail(notification)
    assert detail["state"] == "available"
    return f"actions/gate/{notification}", {
        "schema_version": 6,
        "selected_option_ids": ["drop"],
        "expected_gate_id": detail["gate_id"],
        "expected_version": detail["gate_version"],
        "idempotency_key": str(uuid4()),
    }


def _fresh_gate(gw: Gateway, stem: str) -> tuple[Path, str]:
    """Independent, harmless command-backed gates for competing transports."""
    from sase.notification_gates.service import create_gate

    world = gw.world
    options = ["keep", "drop"]
    gate = create_gate(
        {
            "schema_version": 3,
            "kind": "custom",
            "request_id": f"choice-{uuid4().hex}",
            "presentation": {
                "title": "Keep this change?",
                "icon": "📌",
                "notes": ["Review the change."],
            },
            "query": "keep OR drop",
            "primary_branch": ["keep"],
            "options": [
                {
                    "id": name,
                    "label": name.title(),
                    "command": {"argv": [f"commands/{name}"]},
                }
                for name in options
            ],
            "resources": [
                {
                    "role": "command",
                    "path": f"commands/{name}",
                    "content": world.gates.command_script("print('{}')\n"),
                }
                for name in options
            ],
        }
    )
    assert gate.notification_id
    world.bob().dispatch_update(
        agent=stem,
        request=world.request().request_id,
        state="needs_you",
        gate_id=gate.notification_id,
    )
    return Path(gate.bundle_path), gate.notification_id


def _replays(gw: Gateway, stem: str) -> Json:
    bundle, notification = _fresh_gate(gw, stem)
    route, body = _action(gw, notification)
    before = len(gw.calls())
    first = gw.http(route, body)
    assert first[0] == 200, first
    snapshot = (bundle / "response.json").read_bytes()
    assert gw.http(route, body) == first
    assert gw.http(route, dict(body, selected_option_ids=["keep"]))[0] == 409
    assert (bundle / "response.json").read_bytes() == snapshot
    sequential = len(gw.calls()) - before
    assert sequential == 1

    bundle, notification = _fresh_gate(gw, stem)
    route, body = _action(gw, notification)
    before = len(gw.calls())
    barrier = Barrier(2, timeout=10)

    def submit() -> int:
        barrier.wait()
        return gw.http(route, body)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(submit) for _ in range(2)]
        statuses = sorted(f.result() for f in attempts)
    assert statuses in ([200, 409], [200, 200]), statuses
    assert _read(bundle / "response.json")["selected_option_ids"] == ["drop"]
    concurrent = len(gw.calls()) - before
    assert concurrent == 1

    bundle, _ = _fresh_gate(gw, stem)
    before = len(gw.calls())
    gw.answer(stem, bundle, "custom_gate", "drop", double=True)
    return {
        "sequential": sequential,
        "concurrent": concurrent,
        "card": len(gw.calls()) - before,
    }


def _stale(gw: Gateway, stem: str, bundle: Path) -> int:
    from sase.notification_gates.durability import atomic_write_json, request_sha256

    notification = _note(gw.world, stem)["gate_id"]
    route, body = _action(gw, notification)
    path = bundle / "request.json"
    request = _read(path)
    request["presentation"]["title"] = "Review the revised launch"
    request["hashes"]["request"] = request_sha256(request)
    atomic_write_json(path, request)
    assert gw.detail(notification)["gate_version"] != body["expected_version"]
    status, failure = gw.http(route, body)
    assert (status, failure["code"]) == (410, "gone_stale")
    assert gw.world.gates.state(request["request_id"]) == "pending"
    assert not (bundle / "response.json").exists()

    # A fresh GET would see the new version. Expire its pending action to
    # exercise the card's stale GET path against that same live bundle.
    store = gw.world.sase_home / "pending_actions/actions.json"
    pending = _read(store)
    entry = next(
        e for e in pending["actions"].values() if e["notification_id"] == notification
    )
    entry["stale_deadline_unix"] = time.time() - 1
    atomic_write_json(store, pending)
    assert gw.detail(notification)["state"] == "stale"
    card = _card_safety(gw, stem, "stale")
    assert "Refresh to check" in card["domText"]
    return status


def _already_answered(gw: Gateway, stem: str) -> int:
    from sase.notification_gates.executor import execute_gate_selection

    bundle, notification = _fresh_gate(gw, stem)
    route, body = _action(gw, notification)
    execute_gate_selection(bundle, ["keep"], {}, source="test_host")
    response = bundle / "response.json"
    original = response.read_bytes()
    assert gw.detail(notification)["state"] == "already_handled"
    _card_safety(gw, stem, "already_answered")
    status, failure = gw.http(route, body)
    assert (status, failure["code"]) == (409, "conflict_already_handled")
    assert response.read_bytes() == original
    return status


def _unauthorized(gw: Gateway, stem: str) -> list[int]:
    bundle, notification = _fresh_gate(gw, stem)
    route, body = _action(gw, notification)
    original = (bundle / "request.json").read_bytes()
    before = gw.calls()
    statuses = []
    for token in ("", "invalid-token", None):
        if token is None:
            devices = gw.state / "devices.json"
            records = _read(devices)
            (device,) = records["devices"]
            assert device["device_id"] == gw.credential["deviceId"]
            device["revoked_at"] = device["paired_at"]
            devices.write_text(json.dumps(records))
        status, error = gw.http(route, body, token=token)
        assert (status, error["code"]) == (401, "unauthorized")
        statuses.append(status)
    card = _card_safety(gw, stem, "unauthorized")
    assert card["requests"][0]["status"] == 401
    assert "Pair again" in card["domText"]
    assert gw.calls() == before
    assert (bundle / "request.json").read_bytes() == original
    assert not (bundle / "response.json").exists()
    return statuses


def _safety(gw: Gateway, stem: str, bundle: Path) -> Json:
    # A bound but non-listening port cannot be claimed during the test.
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}"
        offline = _card_safety(
            gw, stem, "disconnected", overrideCredential=dict(gw.credential, url=url)
        )
    return {
        "disconnected": offline["state"],
        "stale": _stale(gw, stem, bundle),
        "already_answered": _already_answered(gw, stem),
        "double_tap": _replays(gw, stem),
        "unauthorized": _unauthorized(gw, stem),
    }


def _bridge() -> None:
    """Count invocations at the real CLI boundary without logging any body."""
    import io
    import runpy
    from unittest.mock import patch

    import sase.agent.launcher as launcher
    from sase.gate_turn import followup

    from e2e.real_sase_research import _intercepted_spawn

    sys.argv.pop(0)
    assert sys.argv[1:3] == ["mobile", "notification-bridge"]
    data = sys.stdin.buffer.read()
    request = json.loads(data)
    call = {
        "operation": sys.argv[3],
        "expected_gate_id": request.get("expected_gate_id"),
        "expected_version": request.get("expected_version"),
        "idempotent": bool(request.get("idempotency_key")),
    }
    root = Path(os.environ["SASE_HOME"])
    with (root.parent / "bridge.jsonl").open("a") as log:
        print(json.dumps(call), file=log)
    sys.stdin = io.TextIOWrapper(io.BytesIO(data))
    with (
        _intercepted_spawn(projects_root_dir=root / "projects"),
        patch.object(
            followup, "spawn_agent_subprocess", launcher.spawn_agent_subprocess
        ),
    ):
        runpy.run_path(sys.argv[0], run_name="__main__")


def _turns(world: RealSaseWorld, *, inert: bool) -> Json:
    """Approve a plan and answer a question on its follow-up turn."""
    from unittest.mock import patch

    from sase.agent.host_completion import lookup
    from sase.question_gate_turn.create import create_question_gate_turn

    from e2e.real_sase_plans import (
        _create_real_plan_gate,
        _dispatch_plan_task,
        _in_cwd,
        _materialize_turn,
        _sase_project_file,
        _setup_plans_world,
        _tale_plan_markdown,
    )
    from e2e.real_sase_sandbox import SASE_KEY

    with patch("sase.bead.config.default_issue_prefix", return_value="garden"):
        context = _setup_plans_world(world.root, world.bob_bin)
    mixed = context["mixed"]
    clock = context["clock"]
    gw = Gateway(mixed)
    try:
        if not inert:
            _enable(mixed)
        launched = _dispatch_plan_task(mixed, title="Select a color", clock=clock)
        stem = launched["bead_id"]
        planner = launched["planner_turn"]
        plan = mixed.root / "color.md"
        plan.write_text(_tale_plan_markdown("Select a color"))
        with patch.dict(
            os.environ, SASE_AGENT_PROJECT_FILE=str(_sase_project_file(mixed))
        ):
            gate = _create_real_plan_gate(
                mixed, bead_id=stem, planner_turn=planner, plan_path=plan, clock=clock
            )

        if inert:
            assert not mixed.config().gateway.gate_id
            assert not mixed.tick().errors
            note = _note(mixed, stem)
            assert note["state"] == "needs_you" and "gate_id" not in note
            assert not any("--gate-id" in c["argv"] for c in mixed.bob_calls)
            report = gw.plugin("inert-default", stem=stem)
            assert not report["gatewayConfig"]["answers"]
            assert not report["statusBarEnabled"]
            return report

        cleared = []
        queued_after_answer = []
        notification_ids = []

        def exercise(
            kind: str, bundle: Path, option: str, parent: Json, member: Path
        ) -> Json:
            completion = lookup(stem)
            assert completion and completion.verdict == "needs_you"
            assert completion.pending_notification_id
            assert not mixed.tick().errors
            note = _note(mixed, stem)
            assert note["gate_id"] == completion.pending_notification_id
            assert note["state"] == "needs_you"
            notification_ids.append(completion.pending_notification_id)
            # The real settler checks its creator's terminal marker before
            # forking. Only the LLM process is replaced by fixture turns.
            (Path(parent["artifacts_dir"]) / "done.json").write_text(
                json.dumps({"outcome": "gated"})
            )
            response = gw.answer(stem, bundle, kind, option)
            if kind == "user_question":
                answer = response["option_results"][0]["result"]["answers"][0]
                assert answer["selected"] == [option]
            meta = _read(member / "agent_meta.json")
            assert meta["gate_state"] == "answered", meta.get("gate_state")
            name = meta.get("gate_followup_agent")
            assert name and name.startswith(stem + "--"), meta.get(
                "gate_followup_error"
            )
            # Poll immediately after answering, before making a successor
            # visible. A handoff stays queued until its worker is verified.
            assert not mixed.tick().errors
            queued = _note(mixed, stem)
            assert queued["state"] == "queued", queued
            assert not queued.get("reason") and not queued.get("gate_id")
            queued_after_answer.append(queued)
            # Place this turn between two real wall-clock gate publications.
            stamp = datetime.strptime(member.name, "%Y%m%d%H%M%S")
            successor = stamp + timedelta(seconds=1)
            turn = _materialize_turn(
                project_key=SASE_KEY,
                project_file=_sase_project_file(mixed),
                workspace_dir=mixed.sase_root,
                agent_name=name,
                agent_session=stem,
                workflow_name=stem,
                timestamp=successor.strftime("%Y%m%d%H%M%S"),
                state="running",
                turn_kind="code",
                role_suffix=name[len(stem) :],
                agent_session_role="code",
            )
            assert turn["verdict"] == "running"
            assert not mixed.tick().errors
            note = _note(mixed, stem)
            assert note["state"] == "running" and not note.get("gate_id")
            cleared.append(kind)
            return turn

        with gw.running():
            gw.pair()
            coder = exercise(
                "plan_approval",
                Path(gate["bundle_path"]),
                "approve+commit",
                planner,
                gate["member_dir"],
            )
            # The next real gate needs a distinct wall-clock second even on
            # hosts fast enough to settle the plan and harvest in under 2s.
            timestamp = datetime.strptime(coder["timestamp"], "%Y%m%d%H%M%S")
            delay = timestamp.replace(tzinfo=UTC).timestamp() + 1 - time.time()
            if delay > 0:
                time.sleep(delay)
            with (
                _in_cwd(mixed.sase_root),
                patch.dict(
                    os.environ,
                    SASE_AGENT_NAME=coder["agent_name"],
                    SASE_ARTIFACTS_DIR=str(coder["artifacts_dir"]),
                ),
            ):
                question = create_question_gate_turn(
                    [
                        {
                            "question": "Which color should we use?",
                            "options": [{"label": "Blue"}, {"label": "Green"}],
                        }
                    ],
                    session_id=f"question-{uuid4().hex}",
                    base_prompt="Select a color",
                    prior_rounds=[],
                    parent_artifacts_dir=None,
                    sdd_spec_path=None,
                )
            bundle = Path(question.gate.bundle_path)
            assert not (bundle / "question_request.json").exists()
            exercise(
                "user_question",
                bundle,
                "Green",
                coder,
                Path(question.record.artifacts_dir),
            )
            _credentials(gw)

        assert len(notification_ids) == 2
        assert notification_ids[0] != notification_ids[1]

        doctor = mixed.cli("bob", "doctor", "-f", "json")
        checks = json.loads(doctor.stdout)["checks"]
        check = next(c for c in checks if c["id"] == "gateway.gate_id")
        return {
            "cleared": cleared,
            "queued_after_answer": queued_after_answer,
            "notification_ids": notification_ids,
            "doctor": check["status"],
        }
    finally:
        mixed.close()
