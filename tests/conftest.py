# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import pytest
from prometheus_client import CollectorRegistry

from github_runners_exporter.accounts import AppAccounts, token_accounts
from github_runners_exporter.collector import Collector
from github_runners_exporter.metrics import History, SnapshotCollector
from tools.demo import Clock, Inline
from tools.fake_github import API, FakeGitHub

START = 1_800_000_000.0
LINUX = ["self-hosted", "linux"]


class World:
    """A fake GitHub with one org, and a collector watching it on a clock the test moves."""

    def __init__(self):
        self.clock = Clock(START)
        self.fake = FakeGitHub(self.clock)
        self.org = self.fake.add_org("acme")
        self.registry = CollectorRegistry()
        self._collector = None
        self.accounts = token_accounts(("acme",), "secret", API, self.fake, self.clock)

    def repo(self, name="app", **values):
        values.setdefault("pushed_at", self.clock())
        return self.fake.add_repo("acme", name, **values)

    @property
    def collector(self):
        if self._collector is None:
            self._collector = Collector(self.accounts, History(self.registry, self.clock), self.clock, Inline())
            self.registry.register(SnapshotCollector(self._collector.snapshot))
        return self._collector

    def poll(self, after=30):
        self.collector  # noqa: B018 -- created before the clock moves: history starts here
        self.clock.now += after
        self.collector.poll()
        return self.collector.snapshot()

    def value(self, name, **labels):
        return self.registry.get_sample_value(name, labels)

    def paths(self):
        return [path for _, path in self.fake.calls]


@pytest.fixture
def world():
    return World()


@pytest.fixture(scope="session")
def rsa_key():
    """(private PEM, public key) for App logins."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return private.decode(), key.public_key()


def app_accounts(fake, clock, rsa_key, interval=600):
    return AppAccounts("42", rsa_key[0], API, fake, clock, interval)
