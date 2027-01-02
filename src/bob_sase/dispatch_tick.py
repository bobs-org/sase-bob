"""The axe jobs of the dispatch loop: the tick, and the short lane beside it.

axe runs ``bob-sase-dispatch-tick --context <context.json>`` from the ``bob_dispatch``
routine, and ``bob-sase-dispatch-lane`` from ``bob_dispatch_lane``
(``default_config.yml``). Both jobs ship ``enabled: false``. Each prints one compact
summary line of counts and writes the structured job result; both carry counts only,
never vault text. A tick that is about to be killed also prints where it is.

A job always exits 0 once it has a context: one that finds another of its kind at work,
or cannot get the ledger lock, reports ``busy`` as a no-op, and a stage failure is a
``check_error`` result rather than a crash. A dry run (``dry_run`` in the context)
touches nothing: no ledger, no vault, no bob.

``sase`` is imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

import faulthandler
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Final

from bob_sase.config import BobSaseConfig, load_config
from bob_sase.tick import JOB_NAME, TickResult

DESCRIPTION = (
    "Run one #agent dispatch tick: intake (when on), then the other stages. A machine "
    "with nothing to do only looks for changes. Counts only."
)
LANE_DESCRIPTION = (
    "Take new #agent tags and edits right after a vault sync, and follow them for up "
    "to 45 seconds. Counts only."
)
#: When a tick that is still at work says where. axe kills it at ``job_timeout``, and a
#: digest of that has only what the job printed.
STACK_SECONDS: Final = 165


def main(argv: Sequence[str] | None = None) -> int:
    from bob_sase.tick import run_tick

    return _run_job(argv, JOB_NAME, DESCRIPTION, run_tick)


def lane_main(argv: Sequence[str] | None = None) -> int:
    from bob_sase.lane import LANE_JOB_NAME, run_lane

    return _run_job(argv, LANE_JOB_NAME, LANE_DESCRIPTION, run_lane)


def _run_job(
    argv: Sequence[str] | None,
    name: str,
    description: str,
    run: Callable[[BobSaseConfig], TickResult],
) -> int:
    from sase.jobs import JobResultBuilder, emit_summary, load_job_invocation

    invocation = load_job_invocation(argv, description=description)
    context = invocation.context
    if context.dry_run:
        result = TickResult(outcome="no_op", reason="dry_run")
    else:
        with _stack_if_slow(name == JOB_NAME):
            result = run(load_config())
    for error in result.errors:
        invocation.logger.info(f"{name}: stage problem {error}")
    line = emit_summary(
        name,
        result.summary_fields(),
        reason=result.reason,
        logger=invocation.logger,
    )
    counters = {
        key: value
        for key, value in result.summary_fields().items()
        if isinstance(value, int)
    }
    JobResultBuilder(
        status=result.job_status,
        summary=line,
        reason=result.reason,
        counters=counters,
    ).write(context=context)
    return 0


@contextmanager
def _stack_if_slow(wanted: bool) -> Iterator[None]:
    """Print every thread's stack to stderr after :data:`STACK_SECONDS`.

    It names functions and lines, never a value, so no vault text. Without a usable
    stderr the job just runs.
    """
    armed = False
    if wanted and sys.__stderr__ is not None:
        try:
            faulthandler.dump_traceback_later(STACK_SECONDS, file=sys.__stderr__)
            armed = True
        except (AttributeError, OSError, RuntimeError, ValueError):
            pass
    try:
        yield
    finally:
        if armed:
            faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":  # pragma: no cover - axe runs the console script
    raise SystemExit(main())


__all__ = ["DESCRIPTION", "LANE_DESCRIPTION", "STACK_SECONDS", "lane_main", "main"]
