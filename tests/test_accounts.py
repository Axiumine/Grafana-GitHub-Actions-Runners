# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import jwt
from conftest import app_accounts

from axirunners_exporter.accounts import AppAccounts, token_accounts
from tools.fake_github import API


def test_token_accounts(world):
    accounts = token_accounts(("a", "b"), "t", API, world.fake, world.clock)()
    assert [(a.owner, a.is_org, a.installation) for a in accounts] == [("a", True, False), ("b", True, False)]


def test_the_own_limit_reaches_every_client(world, rsa_key):
    assert token_accounts(("a",), "t", API, world.fake, world.clock, max_per_hour=7)()[0].client.max_per_hour == 7
    world.fake.add_org("someone", is_org=False)
    provider = AppAccounts("42", rsa_key[0], API, world.fake, world.clock, 600, max_per_hour=9)
    assert {account.client.max_per_hour for account in provider()} == {9}


def test_app_lists_installations(world, rsa_key):
    world.fake.add_org("someone", is_org=False)
    world.fake.add_org("gone")
    world.fake.installations[-1]["suspended_at"] = "2026-01-01T00:00:00Z"
    provider = app_accounts(world.fake, world.clock, rsa_key)
    accounts = provider()
    assert [(a.owner, a.is_org, a.installation) for a in accounts] == [("acme", True, True), ("someone", False, True)]
    # Within the interval the list is not asked for again.
    calls = len(world.fake.calls)
    assert provider() == accounts
    assert len(world.fake.calls) == calls
    # Later it is, and the clients (with their caches) are kept.
    world.clock.now += 600
    assert provider()[0].client is accounts[0].client


def test_app_signs_and_renews_tokens(world, rsa_key):
    seen = []

    def transport(method, url, headers):
        seen.append(headers["Authorization"].removeprefix("Bearer "))
        return world.fake(method, url, headers)

    account = app_accounts(transport, world.clock, rsa_key)()[0]
    claims = jwt.decode(seen[0], rsa_key[1], algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iss": "42", "iat": int(world.clock()) - 60, "exp": int(world.clock()) + 540}

    def tokens_made():
        return sum(method == "POST" for method, _ in world.fake.calls)

    path = "/installation/repositories"
    account.client.get(path, dict)
    account.client.get(path, dict)
    assert tokens_made() == 1
    assert seen[-1].startswith("token-")
    world.clock.now += 3400  # under five minutes left
    account.client.get(path, dict)
    assert tokens_made() == 2
