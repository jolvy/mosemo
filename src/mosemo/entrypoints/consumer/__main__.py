"""Separate activity Consumer process: python -m mosemo.entrypoints.consumer.

`python -m mosemo.entrypoints.consumer replay-skipped` instead puts the skipped
batches back into the batch topic once and exits.
"""

import argparse
import asyncio
import signal


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m mosemo.entrypoints.consumer",
        description="Run the activity Consumer",
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "replay-skipped",
        help="Put the skipped batches back into the batch topic and exit",
    )
    return parser.parse_args(argv)


async def run(args: argparse.Namespace | None = None) -> int:
    from mosemo.platform.logging import configure_logging

    configure_logging()
    # Configuration and engine initialization must also stay inside main's
    # protected boundary: validation errors can contain credential input values.
    from mosemo.entrypoints.consumer.config import get_consumer_config

    if args is not None and args.command == "replay-skipped":
        from mosemo.entrypoints.consumer.replay import replay_skipped_batches

        # Replaying needs no database: it neither reads nor validates DB settings.
        return await replay_skipped_batches(get_consumer_config().batch_delivery)

    from mosemo.entrypoints.consumer.activity_batches import run_consumer
    from mosemo.platform.database.config import get_database_settings
    from mosemo.platform.database.engine import get_engine, get_session_factory

    get_database_settings()
    config = get_consumer_config()
    engine = get_engine()
    session_factory = get_session_factory()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        await run_consumer(config.batch_delivery, session_factory, stop=stop)
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
        await engine.dispose()
    return 0


def main() -> None:
    args = parse_args()
    try:
        exit_code = asyncio.run(run(args))
    except Exception, asyncio.CancelledError:  # safe process boundary
        # Do not print payloads, Pydantic input values, SQL parameters or secrets.
        raise SystemExit("Activity Consumer failed") from None
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
