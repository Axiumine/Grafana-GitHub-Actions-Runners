# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Run the exporter: ``python3 -m axirunners_exporter``."""

import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from prometheus_client import CollectorRegistry, start_http_server

from .accounts import AppAccounts, token_accounts
from .client import Transport, urllib_transport
from .collector import Collector
from .config import Config, ConfigError, load
from .metrics import History, SnapshotCollector

log = logging.getLogger("axirunners_exporter")


def build(
    config: Config,
    registry: CollectorRegistry,
    executor: ThreadPoolExecutor,
    transport: Transport = urllib_transport,
    clock=time.time,
) -> Collector:
    if config.app_id:
        key = Path(config.app_key_file).read_text(encoding="utf-8")
        accounts = AppAccounts(
            config.app_id, key, config.api_url, transport, clock, config.slow_interval, config.max_requests_per_hour
        )
    else:
        accounts = token_accounts(
            config.orgs, config.token, config.api_url, transport, clock, config.max_requests_per_hour
        )
    collector = Collector(
        accounts,
        History(registry, clock),
        clock,
        executor,
        config.slow_interval,
        config.sweep_interval,
        config.reserve_percent / 100,
    )
    registry.register(SnapshotCollector(collector.snapshot))
    return collector


def run(collector: Collector, interval: float, stop: threading.Event) -> None:
    while not stop.is_set():
        started = time.monotonic()
        try:
            collector.poll()
        except Exception:
            log.exception("poll failed")
        stop.wait(max(0.0, interval - (time.monotonic() - started)))


def main(env: Mapping[str, str] = os.environ, stop: threading.Event | None = None) -> int:
    try:
        config = load(env)
    except ConfigError as error:
        print(f"axirunners-exporter: {error}", file=sys.stderr)
        return 2
    logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(message)s")
    stop = stop or threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())
    registry = CollectorRegistry()
    with ThreadPoolExecutor(config.workers) as executor:
        try:
            collector = build(config, registry, executor)
        except OSError as error:
            print(f"axirunners-exporter: cannot read the private key: {error}", file=sys.stderr)
            return 2
        server, thread = start_http_server(config.listen_port, addr=config.listen_address, registry=registry)
        log.info("listening on %s:%d", config.listen_address, config.listen_port)
        try:
            run(collector, config.poll_interval, stop)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
