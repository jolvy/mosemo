"""Batch job process: python -m mosemo.entrypoints.batch {serve | run JOB_NAME}."""

import argparse
import asyncio
import signal
import sys


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m mosemo.entrypoints.batch", description="Run batch jobs"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Run scheduled jobs until stopped")
    run_command = commands.add_parser("run", help="Run one job once and exit")
    run_command.add_argument("job_name")
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    from mosemo.platform.logging import configure_logging

    configure_logging()
    # Configuration and engine initialization must also stay inside main's
    # protected boundary: validation errors can contain credential input values.
    from mosemo.analytics.bootstrap import DAILY_STATS_JOB_NAME
    from mosemo.entrypoints.batch.config import (
        get_analytics_jobs_config,
        get_label_proposal_config,
    )
    from mosemo.entrypoints.batch.registry import JOB_NAMES, build_jobs
    from mosemo.labeling.bootstrap import LABEL_PROPOSAL_JOB_NAME
    from mosemo.platform.clock import utc_now
    from mosemo.platform.database.config import get_database_settings
    from mosemo.platform.database.engine import get_engine, get_session_factory
    from mosemo.platform.redis.client import create_redis_client
    from mosemo.platform.scheduling import run_job_once, serve

    get_database_settings()
    # `serve` registers every job; `run` reads only the settings of its job.
    job_names = JOB_NAMES if args.command == "serve" else (args.job_name,)
    label_proposal_config = (
        get_label_proposal_config() if LABEL_PROPOSAL_JOB_NAME in job_names else None
    )
    analytics_config = (
        get_analytics_jobs_config() if DAILY_STATS_JOB_NAME in job_names else None
    )
    engine = get_engine()
    session_factory = get_session_factory()
    # Only gemini calls are limited; jev runs without Redis.
    redis_client = (
        create_redis_client(label_proposal_config.redis_url.get_secret_value())
        if label_proposal_config is not None
        and label_proposal_config.label_provider == "gemini"
        and label_proposal_config.redis_url is not None
        else None
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        jobs = build_jobs(
            session_factory,
            label_proposal_config=label_proposal_config,
            analytics_config=analytics_config,
            redis_client=redis_client,
        )
        if args.command == "serve":
            await serve(jobs, stop, clock=utc_now)
            return 0
        job = next((job for job in jobs if job.name == args.job_name), None)
        if job is None:
            names = ", ".join(JOB_NAMES)
            print(f"Unknown batch job; available jobs: {names}", file=sys.stderr)
            return 2
        return 0 if await run_job_once(job, stop) else 1
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
        try:
            if redis_client is not None:
                await redis_client.aclose()
        finally:
            await engine.dispose()


def main() -> None:
    args = parse_args()
    loop = asyncio.new_event_loop()
    try:
        exit_code = loop.run_until_complete(run(args))
    except Exception, asyncio.CancelledError:  # safe process boundary
        # Do not print configuration input values, SQL parameters or secrets.
        raise SystemExit("Batch job process failed") from None
    finally:
        # Unlike asyncio.run, do not cancel and await leftover tasks: a job that
        # ignores cancellation must not keep the process past the shutdown deadline.
        # Such jobs were already logged; silence their pending-task reports, which
        # would otherwise fire while the interpreter tears down logging.
        loop.set_exception_handler(lambda loop, context: None)
        loop.close()
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
