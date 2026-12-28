"""`pmbot approve` through the real SDK, down to the HTTP requests. Only the network is
fake: a stand-in for the client answered where the SDK itself refuses (it wants a
relayer key), and hid that no change could be made."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from eth_abi.abi import decode
from eth_utils.crypto import keccak
from polymarket._internal.actions.relayer import gasless
from polymarket.environments import PRODUCTION as ENVIRONMENT

from pmbot.cli.parse_args import parse_args
from pmbot.commands.approve import handle_approve
from pmbot.db import create_db
from pmbot.polymarket import access
from pmbot.polymarket import trading as pm

CONFIG = ENVIRONMENT._config
OWNER = "0x" + "22" * 20


def selector(signature: str) -> str:
    return "0x" + keccak(text=signature)[:4].hex()


APPROVE = selector("approve(address,uint256)")
APPROVE_ALL = selector("setApprovalForAll(address,bool)")


class Net:
    """The relayer, the chain and the exchange, as one HTTP server."""

    def __init__(self) -> None:
        self.granted: dict[tuple[str, str], int] = {}
        self.submitted: list[httpx.Request] = []
        self.deployed = True
        self.refuses = False

    def answer(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path
        body = json.loads(r.content) if r.content else None
        out: Any
        if path == "/auth/api-keys":
            out = {"apiKeys": ["clob-key"]}
        elif path == "/deployed":
            out = {"deployed": self.deployed}
        elif path == "/v1/account/transactions/params":
            out = {"address": OWNER, "nonce": "0"}
        elif path == "/submit":
            self.submitted.append(r)
            if self.refuses:
                return httpx.Response(401, json={"error": "invalid key"})
            self.apply(body)
            out = {"state": "STATE_NEW", "transactionID": "t1", "transactionHash": ""}
        elif path == "/v1/account/transactions/t1":
            out = {
                "state": "STATE_CONFIRMED",
                "transaction_id": "t1",
                "transaction_hash": "0x" + "ab" * 32,
            }
        elif path == "/balance-allowance":
            out = {"balance": "180000000", "allowances": {}}
        elif isinstance(body, list) and body[0]["method"] == "eth_call":
            out = [
                {"jsonrpc": "2.0", "id": x["id"], "result": self.read(x["params"][0])}
                for x in body
            ]
        else:
            raise AssertionError(f"unexpected request: {r.method} {r.url}")
        return httpx.Response(200, json=out)

    def apply(self, body: Any) -> None:
        for call in body["depositWalletParams"]["calls"]:
            data = call["data"]
            kind = {APPROVE: "uint256", APPROVE_ALL: "bool"}[data[:10]]
            who, value = decode(["address", kind], bytes.fromhex(data[10:]))
            self.granted[(call["target"].lower(), who.lower())] = int(value)

    def read(self, call: Any) -> str:
        _, who = decode(["address", "address"], bytes.fromhex(call["data"][10:]))
        return f"0x{self.granted.get((call['to'].lower(), who.lower()), 0):064x}"


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Net:
    net = Net()
    real = httpx.Client

    def client(**kw: Any) -> httpx.Client:
        return real(**{**kw, "transport": httpx.MockTransport(net.answer)})

    monkeypatch.setattr(httpx, "Client", client)
    for name, value in {
        "POLYMARKET_PRIVATE_KEY": "0x" + "11" * 32,
        "POLYMARKET_API_KEY": "clob-key",
        "POLYMARKET_API_SECRET": "c2VjcmV0",
        "POLYMARKET_API_PASSPHRASE": "p",
        "POLYMARKET_RELAYER_API_KEY": "relayer-secret",
        "POLYMARKET_RELAYER_API_KEY_ADDRESS": OWNER,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("POLYMARKET_WALLET", raising=False)
    monkeypatch.setattr(pm, "_secure", None)
    monkeypatch.setattr(access, "trading_problem", lambda *_: None)
    return net


def approve(*flags: str, typed: str) -> Any:
    args = parse_args(["approve", *flags])
    return handle_approve(
        args, create_db(":memory:"), interactive=True, ask=lambda _: typed
    )


def test_a_grant_and_a_revocation_go_through_the_relayer(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared: list[Any] = []
    real = gasless.prepare_gasless_transaction_sync
    import polymarket.clients.secure as secure

    def spy(ctx: Any, **kw: Any) -> Any:
        prepared.append(kw)
        return real(ctx, **kw)

    monkeypatch.setattr(secure, "prepare_gasless_transaction_sync", spy)
    res = approve("--amount", "5", typed="5")
    assert res.exit_code == 0, res.human
    assert res.data["wallet_type"] == "DEPOSIT_WALLET"
    assert [(r["pusd"], r["tokens"]) for r in res.data["contracts"]] == [(5, True)] * 3
    assert len(prepared) == len(net.submitted) == 6
    assert {r.headers["RELAYER_API_KEY"] for r in net.submitted} == {"relayer-secret"}

    res = approve("--revoke", typed="revoke")
    assert res.exit_code == 0, res.human
    assert not any(net.granted.values())


def test_a_refused_key_failed_and_is_not_printed(net: Net) -> None:
    net.refuses = True
    res = approve("--amount", "5", typed="5")
    assert res.exit_code == 1 and "failed" in res.human
    assert "not known" not in res.human and "relayer-secret" not in res.human


def test_no_wallet_is_deployed(net: Net) -> None:
    net.deployed = False
    with pytest.raises(pm.NoWalletError):
        approve("--amount", "5", typed="5")
    assert not net.submitted


def test_other_commands_cannot_deploy_one_either(net: Net) -> None:
    """The relayer key is set, and still no client but the one of `approve` has it."""
    net.deployed = False
    with pytest.raises(Exception, match="API Key"):
        pm.secure_client()
    assert not net.submitted
