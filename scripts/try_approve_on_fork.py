#!/usr/bin/env python3
"""Try `pmbot approve` on a copy of Polygon: the real contracts, and no real money.

    python scripts/try_approve_on_fork.py

It copies from public RPC servers. For your own, set POLYGON_RPC_URL: a key in it is
never printed, and unlike --fork-url it does not end up in the shell's history.

Needs `anvil` (Foundry) on the PATH. The wallet is a new random EOA that exists on the
copy only. Nothing is sent to Polymarket or to the real chain: the exchange's HTTP
answers are made here, and only blockchain reads leave the machine.

It shows what the contracts do. It does not show the relayer (every wallet but an EOA),
the order book, the fee of a match, or how the exchange counts resting orders.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import unquote, urlsplit

# Before pmbot is imported: no key, wallet or data folder of the caller gets in.
for _name in [n for n in os.environ if n.startswith(("POLYMARKET_", "PM_BOT_"))]:
    del os.environ[_name]

import httpx  # noqa: E402
from eth_abi.abi import decode, encode  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_utils.crypto import keccak  # noqa: E402
from polymarket.environments import PRODUCTION  # noqa: E402

CONFIG = PRODUCTION._config
DOLLAR = 1_000_000
PUBLIC = [
    "https://polygon.drpc.org",
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon-rpc.com",
]
RealClient = httpx.Client  # `route_the_sdk` replaces the name


class Hiding:
    """An output stream that never shows a key held in one of these URLs. Everything
    goes through it, because a server's error can repeat its URL anywhere."""

    def __init__(self, stream: TextIO, urls: list[str]) -> None:
        self.stream = stream
        found = set(urls)
        for url in urls:
            u = urlsplit(url)
            parts = [u.username or "", u.password or "", *u.path.split("/")]
            parts += [x.split("=", 1)[-1] for x in u.query.split("&")]
            # Short parts ("v2", "rpc") are no keys, and would garble the text.
            found |= {p for x in parts for p in (x, unquote(x)) if len(p) >= 6}
        self.hidden = sorted(found - {""}, key=len, reverse=True)

    def write(self, text: str) -> int:
        for secret in self.hidden:
            text = text.replace(secret, "<hidden>")
        return self.stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


class Chain:
    """JSON-RPC to the copy."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.http = RealClient(timeout=120, trust_env=False)

    def rpc(self, method: str, *params: Any) -> Any:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}
        answer = self.http.post(self.url, json=body).json()
        if "error" in answer:
            raise RuntimeError(f"{method}: {answer['error'].get('message')}")
        return answer["result"]

    def read(self, to: str, signature: str, args: list[Any], returns: str) -> Any:
        out = self.rpc("eth_call", {"to": to, "data": call(signature, args)}, "latest")
        return decode([returns], bytes.fromhex(out[2:]))[0]

    def send_as(self, sender: str, to: str, data: str) -> bool:
        """A transaction in the name of any address. True when it went through."""
        self.rpc("anvil_setBalance", sender, hex(10**20))
        self.rpc("anvil_impersonateAccount", sender)
        # With a gas limit there is no estimate, so a revert is mined and seen.
        tx = {"from": sender, "to": to, "data": data, "gas": hex(1_000_000)}
        try:
            sent = self.rpc("eth_sendTransaction", tx)
            for _ in range(60):  # the copy may still fetch state for it
                if receipt := self.rpc("eth_getTransactionReceipt", sent):
                    break
                time.sleep(1)
            else:
                raise RuntimeError("a transaction was not mined within 60 s")
        finally:
            self.rpc("anvil_stopImpersonatingAccount", sender)
        return int(receipt["status"], 16) == 1


def call(signature: str, args: list[Any]) -> str:
    types = signature[signature.index("(") + 1 : -1].split(",")
    return "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def __call__(self, ok: bool, what: str) -> None:
        self.failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {what}", flush=True)


def route_the_sdk(chain: Chain, owner: str) -> None:
    """The SDK's blockchain calls go to the copy; every other host is answered here."""

    def answer(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/auth/api-keys":
            return httpx.Response(200, json={"apiKeys": ["made-up"]})
        if r.url.path == "/balance-allowance":
            held = chain.read(
                CONFIG.collateral_token, "balanceOf(address)", [owner], "uint256"
            )
            return httpx.Response(200, json={"balance": str(held), "allowances": {}})
        raise AssertionError(f"unexpected request: {r.method} {r.url}")

    class Route(httpx.BaseTransport):
        def __init__(self) -> None:
            self.local = httpx.HTTPTransport()
            self.fake = httpx.MockTransport(answer)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            here = request.url.host == "127.0.0.1"
            return (self.local if here else self.fake).handle_request(request)

    def client(**kw: Any) -> httpx.Client:
        return RealClient(**{**kw, "transport": Route()})

    httpx.Client = client  # type: ignore[assignment, misc]
    object.__setattr__(PRODUCTION, "_config", replace(CONFIG, rpc_url=chain.url))


def try_it(chain: Chain, check: Checks) -> None:
    account = Account.create()
    owner = account.address
    os.environ.update(
        {
            "POLYMARKET_PRIVATE_KEY": "0x" + account.key.hex().removeprefix("0x"),
            "POLYMARKET_WALLET": owner,
            "POLYMARKET_API_KEY": "made-up",
            "POLYMARKET_API_SECRET": "bWFkZS11cA==",
            "POLYMARKET_API_PASSPHRASE": "made-up",
        }
    )
    route_the_sdk(chain, owner)

    from pmbot.cli.parse_args import parse_args
    from pmbot.commands.approve import handle_approve
    from pmbot.db import create_db
    from pmbot.polymarket import access
    from pmbot.polymarket.allowance import contracts

    # Whether this machine may trade is not the question here.
    access.trading_problem = lambda *_: None  # type: ignore[assignment]
    db = create_db(":memory:")
    pusd = CONFIG.collateral_token
    known = contracts(CONFIG)

    def approve(*flags: str, typed: str = "") -> Any:
        print(f"\n$ pmbot approve {' '.join(flags)}", flush=True)
        args = parse_args(["approve", *flags])
        res = handle_approve(args, db, interactive=True, ask=lambda _: typed)
        print(res.human, flush=True)
        return res

    def allowed(spender: str) -> int:
        signature = "allowance(address,address)"
        return int(chain.read(pusd, signature, [owner, spender], "uint256"))

    def may_sell(token: str, operator: str) -> bool:
        signature = "isApprovedForAll(address,address)"
        return bool(chain.read(token, signature, [owner, operator], "bool"))

    def take(spender: str, units: int) -> bool:
        signature = "transferFrom(address,address,uint256)"
        return chain.send_as(spender, pusd, call(signature, [owner, spender, units]))

    # Once with a long timeout: the copy fetches each contract when it is first used.
    for c in known:
        allowed(c.address), may_sell(c.token, c.address)

    res = approve()
    check(res.data["wallet_type"] == "EOA", "the wallet is an EOA")
    check(
        not any(r["pusd"] or r["tokens"] for r in res.data["contracts"]),
        "a new wallet allows nothing",
    )

    res = approve("--amount", "5", typed="5")
    check(res.exit_code == 1 and "needs POL" in res.human, "without POL it says so")
    check("not known" not in res.human, "and that the grant failed")
    check(not any(allowed(c.address) for c in known), "and nothing was granted")

    chain.rpc("anvil_setBalance", owner, hex(10**19))
    res = approve("--amount", "5", typed="5")
    check(res.exit_code == 0, "with POL, the grant succeeds")
    for c in known:
        check(allowed(c.address) == 5 * DOLLAR, f"{c.name}: the chain says $5")
        check(may_sell(c.token, c.address), f"{c.name}: may take tokens")

    chain.rpc("anvil_dealERC20", owner, pusd, hex(20 * DOLLAR))
    held = chain.read(pusd, "balanceOf(address)", [owner], "uint256")
    check(held == 20 * DOLLAR, "the wallet holds $20 of pUSD (on the copy only)")
    print("\n# The exchange takes pUSD, as it does for a buy")
    for c in known:
        check(take(c.address, 2 * DOLLAR), f"{c.name}: can take $2")
        left = allowed(c.address)
        check(left == 3 * DOLLAR, f"{c.name}: $3 are left of $5 (${left / DOLLAR:g})")
        check(not take(c.address, 4 * DOLLAR), f"{c.name}: cannot take $4 more")

    res = approve("--amount", "7.5", typed="7.5")
    check(
        [r["pusd"] for r in res.data["contracts"]] == [7.5] * 3,
        "a new amount replaces what was left",
    )

    res = approve("--revoke", typed="revoke")
    check(res.exit_code == 0, "the revocation succeeds")
    for c in known:
        check(not allowed(c.address), f"{c.name}: no pUSD allowed")
        check(not may_sell(c.token, c.address), f"{c.name}: no tokens allowed")
        check(not take(c.address, 1), f"{c.name}: cannot take anything")


def start(fork_url: str) -> tuple[subprocess.Popen[bytes], Chain]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # The URL can hold a key: it goes to anvil and is never printed.
    p = subprocess.Popen(
        ["anvil", "--fork-url", fork_url, "--port", str(port), "--silent"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    chain = Chain(f"http://127.0.0.1:{port}")
    try:
        for _ in range(60):
            if p.poll() is not None:
                raise RuntimeError("anvil stopped: the RPC server refused the copy")
            try:
                chain_id = int(chain.rpc("eth_chainId"), 16)
                break
            except httpx.TransportError:
                time.sleep(1)
        else:
            raise RuntimeError("anvil did not start within 60 s")
        if chain_id != CONFIG.chain_id:
            raise RuntimeError(f"chain {chain_id} is not Polygon")
        # Old state is refused by some free servers: find out now.
        if chain.rpc("eth_getCode", CONFIG.collateral_token, "latest") == "0x":
            raise RuntimeError("the pUSD contract is not on this chain")
    except BaseException:
        p.kill()
        raise
    return p, chain


def main(argv: list[str]) -> int:
    own = (os.environ.get("POLYGON_RPC_URL") or "").strip()
    given = [x.removeprefix("--fork-url=") for x in argv if "://" in x]
    urls = [u for u in (own, *given) if u]
    sys.stdout = Hiding(sys.stdout, urls)  # type: ignore[assignment]
    sys.stderr = Hiding(sys.stderr, urls)  # type: ignore[assignment]
    try:
        return run(argv, own)
    except Exception:  # noqa: BLE001 — in one piece, so that nothing is split
        print(traceback.format_exc(), file=sys.stderr)
        return 1


def run(argv: list[str], own: str) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--fork-url",
        action="append",
        help="a Polygon RPC server, tried in the order given (default: POLYGON_RPC_URL if set, then public ones)",
    )
    a = parser.parse_args(argv)
    if not shutil.which("anvil"):
        parser.error("anvil (Foundry) is not on the PATH")
    for n, url in enumerate(a.fork_url or [*filter(None, [own]), *PUBLIC], 1):
        try:
            p, chain = start(url)
        except (RuntimeError, httpx.HTTPError, json.JSONDecodeError) as e:
            print(f"server {n}: {type(e).__name__}: {e}")
            continue
        print(f"server {n}: block {int(chain.rpc('eth_blockNumber'), 16)}")
        check = Checks()
        try:
            with tempfile.TemporaryDirectory() as home:
                os.environ["PM_BOT_HOME"] = str(Path(home))
                try_it(chain, check)
        finally:
            p.kill()
        print(f"\n{check.failed} failed" if check.failed else "\nAll checks passed.")
        return 1 if check.failed else 0
    print("No server allowed a copy of Polygon.")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
