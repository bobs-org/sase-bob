"""``bob-sase-dispatch-tick``: the axe job that runs one dispatch tick.

axe runs it as ``bob-sase-dispatch-tick --context <context.json>`` from the
``bob_dispatch`` routine (``default_config.yml``), whose job ships
``enabled: false``. It prints one compact summary line of counts and writes
the structured job result; both carry counts only, never vault text.

It always exits 0 once it has a context: a tick that finds another holding
the ledger lock reports ``busy`` as a no-op, and a stage failure is a
``check_error`` result rather than a crash. A dry run (``dry_run`` in the
context) touches nothing: no ledger, no vault, no bob.

``sase`` is imported lazily so importing this module stays cheap.
"""

from __future__ import annotations

from collections.abc import Sequence

from bob_sase.tick import JOB_NAME, TickResult

DESCRIPTION = (
    "Run one #agent dispatch tick: intake (when on), then the stages that "
    "run every tick. Counts only."
)


def main(argv: Sequence[str] | None = None) -> int:
    from sase.jobs import JobResultBuilder, emit_summary, load_job_invocation

    from bob_sase.config import load_config
    from bob_sase.tick import run_tick

    invocation = load_job_invocation(argv, description=DESCRIPTION)
    context = invocation.context
    if context.dry_run:
        result = TickResult(outcome="no_op", reason="dry_run")
    else:
        result = run_tick(load_config())
    for error in result.errors:
        invocation.logger.info(f"{JOB_NAME}: stage problem {error}")
    line = emit_summary(
        JOB_NAME,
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


if __name__ == "__main__":  # pragma: no cover - axe runs the console script
    raise SystemExit(main())


__all__ = ["DESCRIPTION", "main"]
