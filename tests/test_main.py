# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import signal
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from prometheus_client import CollectorRegistry

from github_runners_exporter.__main__ import build, main, run
from github_runners_exporter.config import load
from tools.fake_github import API


@pytest.fixture(autouse=True)
def restore_signals():
    saved = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


def free_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return str(sock.getsockname()[1])


def test_bad_config(capsys):
    assert main({}) == 2
    assert "set GITHUB_APP_ID" in capsys.readouterr().err


def test_unreadable_key(tmp_path, capsys):
    env = {"GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY_FILE": str(tmp_path / "none.pem")}
    assert main(env) == 2
    assert "cannot read the private key" in capsys.readouterr().err


def test_serves_until_stopped():
    stop = threading.Event()
    stop.set()
    env = {"GITHUB_TOKEN": "t", "GITHUB_ORGS": "acme", "LISTEN_PORT": free_port()}
    assert main(env, stop) == 0
    signal.raise_signal(signal.SIGTERM)  # the handler only asks to stop
    assert stop.is_set()


@pytest.mark.parametrize("app", [True, False])
def test_build(app, world, rsa_key, tmp_path):
    env = {"GITHUB_API_URL": API, "GITHUB_TOKEN": "t", "GITHUB_ORGS": "acme"}
    if app:
        key = tmp_path / "key.pem"
        key.write_text(rsa_key[0])
        env = {"GITHUB_API_URL": API, "GITHUB_APP_ID": "42", "GITHUB_APP_PRIVATE_KEY_FILE": str(key)}
    registry = CollectorRegistry()
    with ThreadPoolExecutor(2) as executor:
        collector = build(load(env), registry, executor, world.fake, world.clock)
        collector.poll()
    assert registry.get_sample_value("github_exporter_up", {"owner": "acme"}) == 1


def test_run_survives_a_failing_poll(caplog):
    stop = threading.Event()
    polls = []

    class Flaky:
        def poll(self):
            polls.append(1)
            if len(polls) == 1:
                raise RuntimeError("boom")
            stop.set()

    run(Flaky(), 0, stop)
    assert len(polls) == 2
    assert "poll failed" in caplog.text
