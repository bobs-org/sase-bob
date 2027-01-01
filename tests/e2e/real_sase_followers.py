"""Edit a Bob task while all the first step's agents are inside the provider."""

from __future__ import annotations

import json
import sys
from typing import Any

from e2e.real_sase_blocks import _tick
from e2e.real_sase_live import _bead, _enable_live_updates, _facts
from e2e.real_sase_research import _publish_and_register_report, _sync_sase_beads
from e2e.real_sase_swarms import FORK, Swarm, run, signal, wait_for

RESEARCH = "#research_swarm(grok=true, gemini=true, linker=true)"
FORK_FOUR = "%{%m:opus | %m:sonnet | %m:haiku | %m:codex/gpt-6} Fix the cache."
FINDING = "The stale entry lives in the secondary cache."


def _configure(s: Swarm, *, enabled: bool) -> None:
    from sase.bead.changes.enforcement import get_bead_change_enforcement
    from sase.config.core import clear_config_cache

    _enable_live_updates(s.w)
    path = s.w.home / ".config" / "sase" / "sase.yml"
    config = json.loads(path.read_text())
    config.setdefault("bead", {})["changes"] = {"enforcement": "enforce"}
    path.write_text(json.dumps(config))
    clear_config_cache()
    assert get_bead_change_enforcement() == "enforce"
    s.env["SASE_FEATURE_FLAGS"] = json.dumps({"bead_contributions": enabled})


def _published(s: Swarm, *members: str) -> None:
    """Detached writers can finish in any order, even after their runner exits."""

    def present() -> bool:
        saved = {
            event["payload"]["contribution"]["agent"].rsplit(".", 1)[-1]
            for event in s.events("contribution_recorded")
        }
        return saved.issuperset(members)

    s.until(present, f"contributions from {', '.join(members)} reach Git")


def _publish(s: Swarm, member: str) -> dict[str, Any]:
    suffix = "" if member == "linker" else f"__{member}"
    return _publish_and_register_report(
        s.w,
        publisher_name=f"{s.bead}.{member}",
        publisher_artifacts_dir=s.last(member)["path"],
        ym="202612",
        topic="cache",
        filename=f"cache{suffix}.md",
        body=f"# Cache study\n\nFindings from {member}.\n",
        expect_canonical=member == "linker",
    )


def _linker(s: Swarm) -> None:
    # The canonical report's ID is assigned while the linker is running.
    code = """\
import json, pathlib, subprocess, sys
evidence = json.loads(pathlib.Path(sys.argv[1]).read_text())
subprocess.run(["sase", "bead", "return", sys.argv[2], "-o", "done",
                "-s", "Studied the cache", "-v", "Read the report",
                "-e", evidence["artifact_id"], "-e", evidence["label"]], check=True)
"""
    s.turn(
        "linker",
        run("sase", "bead", "read", s.bead, "-r", "Read task before publishing"),
        signal("publishing"),
        wait_for("published"),
        run(sys.executable, "-c", code, str(s.turns / "report.json"), s.bead),
        s.returns()[1],
        signal("closed"),
        wait_for("finish"),
    )


def _show(s: Swarm, *args: str) -> str:
    done = s.sase("bead", "show", s.bead, *args)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _result(s: Swarm) -> dict[str, Any]:
    """The parts of a closed bead a late contribution must leave alone."""
    from sase.bead.store_locator import open_bead_project_for_beads_dir

    _sync_sase_beads(s.w, "pull")
    assert s.w.sase_beads_dir
    with open_bead_project_for_beads_dir(s.w.sase_beads_dir) as project:
        issue = project.show(s.bead)
        assert issue.return_record is not None
        return {
            "status": str(issue.status),
            "resolution": str(issue.resolution),
            "updated_at": str(issue.updated_at),
            "return": str(issue.return_record),
            "close": issue.close_event_id,
        }


def _script_readers(s: Swarm, members: tuple[str, ...]) -> None:
    """One agent writes a note, another checks its result, one never reads."""
    bead = s.bead
    first, peer, _, ignores = members
    probe = run("sase", "bead", "list", "-h")
    read = run("sase", "bead", "read", bead, "-r", "Check the current task")
    for name in members:
        steps = [signal(f"{name}-up"), wait_for("write")]
        if name == first:
            steps += [
                run("sase", "bead", "note", bead, "Checking the index."),
                signal("noted"),
            ]
        steps += [
            wait_for("noted"),
            probe,
            signal(f"{name}-quiet"),
            wait_for("edited"),
            probe,
            probe,
        ]
        if name != ignores:
            steps += [read, probe]
        if name == first:
            steps += [run("sase", "bead", "contribute", bead, "-s", FINDING)]
        if name == peer:
            steps += [wait_for("inspect"), probe, read, run(*read["run"], "-f", "json")]
        s.turn(name, *steps)


def _edit(s: Swarm, *, research: bool) -> dict[str, Any]:
    _configure(s, enabled=True)
    bead = s.dispatch(RESEARCH if research else FORK_FOUR)
    members = (
        ("cdx", "cld", "grk", "gem")
        if research
        else ("opus", "sonnet", "haiku", "gpt_6")
    )
    owner = "final" if research else "land"
    first = members[0]
    _script_readers(s, members)
    probe = run("sase", "bead", "list", "-h")
    read = run("sase", "bead", "read", bead, "-r", "Check the current task")
    s.turn(
        owner,
        wait_for("check"),
        probe,
        read,
        probe,
        signal("owner-read"),
        wait_for("deliver"),
        *(() if research else s.returns()),
    )
    if research:
        _linker(s)
    s.work()
    s.until(
        lambda: all(s.sent(f"{name}-up")() for name in members), "four running agents"
    )
    s.send("write")
    s.until(
        lambda: all(s.sent(f"{name}-quiet")() for name in members), "the agent note"
    )
    s.tick()
    assert "Fix cache" in s.note.read_text()
    s.note.write_text(s.note.read_text().replace("Fix cache", "Fix cache invalidation"))
    # A live edit settles only across a whole vault sync.
    for _ in range(3):
        s.w.advance(50)
        s.w.sync()
        s.w.advance(10)
        _tick(s.w, "live edit")
    edit = _bead(s.w, bead)
    assert len(edit["updates"]) == 1, (edit, _facts(s.w, bead))
    if research:
        _publish(s, first)
    assert not (s.turns / f"{bead}.{owner}.1.prompt").exists()
    s.send("edited")
    s.until(s.ended(first), "first finding")
    _published(s, first)
    s.send("inspect")
    s.until(s.ended(*members), "four finished agents")
    _published(s, *members)
    s.tick()
    before = _facts(s.w, bead)
    s.send("check")
    s.until(s.sent("owner-read"), "the owner reads the edit")
    s.tick()
    after = _facts(s.w, bead)
    visible = _show(s)
    rows = json.loads(_show(s, "-f", "json"))["followers"]
    if research:
        _publish(s, owner)
    s.send("deliver")
    if research:
        s.until(s.sent("publishing"), "the linker starts")
        (s.turns / "report.json").write_text(json.dumps(_publish(s, "linker")))
        s.send("published")
        s.until(s.sent("closed"), "the linker returns and closes")
        assert not s.failures(), s.dump()
        s.until(lambda: s.bead_facts()["status"] == "closed", "the close reaches Git")
        closed = _result(s)
        s.send("finish")
        s.until(s.ended("linker"), "the linker finishes")
        _published(s, "linker")
    else:
        closed = None
        s.until(s.ended(owner), "the land agent returns and closes")
    s.tick(2)
    missed = s.w.sase_home / "logs" / "bead_changes.jsonl"
    return s.report(
        retried=(s.turns / f"{bead}.{members[-1]}.2.prompt").is_file(),
        readers={
            member: [
                out for argv, _, out in s.ran(member) if argv[2] in {"list", "read"}
            ]
            for member in (*members, owner)
        },
        before=before,
        after=after,
        visible=visible,
        rows=rows,
        closed=closed,
        finished=_result(s),
        saved=len(s.events("contribution_recorded")),
        page=s.w.bob().show_agent(bead).raw,
        missed=[json.loads(line) for line in missed.read_text().splitlines()],
    )


def _flag_off(s: Swarm) -> dict[str, Any]:
    _configure(s, enabled=False)
    bead = s.dispatch(FORK)
    s.turn("opus", run("sase", "bead", "contribute", bead, "-s", FINDING))
    s.turn("sonnet")
    s.turn("land", *s.returns())
    s.work()
    s.until(s.ended("land"), "the owner closes with contributions off")
    s.tick(2)
    return s.report(saved=len(s.events("contribution_recorded")), visible=_show(s))


FOLLOWER_SCENARIOS = {
    "followers_research": lambda s: _edit(s, research=True),
    "followers_fork": lambda s: _edit(s, research=False),
    "followers_off": _flag_off,
}
