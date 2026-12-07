#!/usr/bin/env python3
"""Claim pUSD from resolved positions held in the deposit wallet.

  redeem list             Resolved positions and their expected payout (read-only)
  redeem <position_id>    Redeem one position (id prefix is enough)
  redeem all              Redeem every resolved position with a payout

Redeeming goes through the SDK (gasless, both YES and NO in one go). A
position is marked redeemed only when it had something to pay out; positions
that resolved against you are marked "lost". Polymarket also auto-redeems
resolved positions in deposit wallets: those are recorded with their payout
and need no transaction. Positions opened by polyclaw
<= 0.1.0 live on the signing wallet: use `polyclaw recover` for those.
"""

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

from lib.redact import install as redact_output  # noqa: E402

redact_output()  # keep the RPC URL's access key out of printed errors

from web3 import Web3  # noqa: E402

from lib.contracts import CONTRACTS, CTF_ABI, POSITION_MANAGER_ABI  # noqa: E402
from lib.payout import SIDE_INDEX, payout_rates  # noqa: E402
from lib.pnl import recorded_holdings, shared_holdings  # noqa: E402
from lib.position_storage import PositionStorage  # noqa: E402
from lib.trading import ConfigError, create_client  # noqa: E402
from lib.wallet_manager import WalletManager  # noqa: E402

# redeem_tx recorded when Polymarket's auto-redeem paid the position out.
AUTO_REDEEM = "auto-redeem"


@dataclass
class Claim:
    position: dict
    resolved: bool
    payout: float  # expected pUSD
    note: Optional[str] = None
    # Polymarket's auto-redeem already paid it into the deposit wallet.
    auto: bool = False


def expected_payout(
    wanted: float, unwanted: float, side: str, numerators: list[int], denominator: int
) -> float:
    """pUSD paid for the held YES/NO balances (shares) under the resolution."""
    if not denominator:
        return 0.0
    i = SIDE_INDEX[side]
    return (wanted * numerators[i] + unwanted * numerators[1 - i]) / denominator


def _settle(position: dict, fills: dict[str, float]) -> tuple[dict, list[float], list[str]]:
    """The position with its delayed sales replaced by their order fills
    (`fills` = {order id: shares sold}), plus what's still unknown: shares per
    side (your side, other side) that may have been sold or merged, and
    why."""
    position = {**position, "exits": [dict(e) for e in position.get("exits") or []]}
    uncertain, why = [0.0, 0.0], []
    order = position.get("clob_order_id")
    if position.get("pending") == "sale":
        if order in fills:
            position["sold_shares"], position["pending"] = fills[order], None
        else:
            uncertain[1] = float("inf")  # the whole other side
            why.append(f"the buy's delayed sale (order {order or '?'})")
    for e in position["exits"]:
        if e.get("pending"):
            if e.get("order_id") in fills:
                e["sold_shares"], e["pending"] = fills[e["order_id"]], False
            else:
                uncertain[0] += float(e.get("requested_shares") or float("inf"))
                why.append(f"a delayed sell (order {e.get('order_id') or '?'})")
        merging = float(e.get("merge_pending_shares") or 0)
        if merging > 0:
            uncertain[0] += merging
            uncertain[1] += merging
            why.append(f"an unconfirmed merge (relayer {e.get('merge_relayer_id') or '?'})")
    return position, uncertain, why


def assess(
    position: dict,
    w3: Web3,
    deposit: str,
    fills: Optional[dict[str, float]] = None,
    positions: Optional[list[dict]] = None,
) -> Claim:
    """Resolution state and payout for one deposit-wallet position.

    Tokens still in the wallet are ours to redeem. Recorded shares that are
    no longer there were paid out by Polymarket's auto-redeem (it takes the
    winning side and can leave the worthless one behind). The payout counts
    both; a transaction is needed only for what's still held.

    `fills` = {order id: shares sold} for its delayed sales (see
    `sale_fills`). Gone tokens that a delayed sale or an unconfirmed merge
    may have taken aren't counted as paid: the payout is then unknown, a
    lower bound with a note, and isn't recorded.

    `positions` = the open positions sharing the wallet: its balance is
    split between them first (lib.pnl.shared_holdings), so tokens another
    position holds don't count as this one's.
    """
    rates = payout_rates(w3, position)
    if rates is None:
        return Claim(position, resolved=False, payout=0.0)
    ledger = "POSITION_MANAGER" if position.get("protocol") == "v2" else "CTF"
    contract = w3.eth.contract(
        address=Web3.to_checksum_address(CONTRACTS[ledger]),
        abi=POSITION_MANAGER_ABI if ledger == "POSITION_MANAGER" else CTF_ABI,
    )
    owner = Web3.to_checksum_address(deposit)
    # One block for both reads: an auto-redeem landing in between would mix
    # two chain states.
    block = w3.eth.block_number

    def bal(token_id: Optional[str]) -> float:
        if not token_id:
            return 0.0
        call = contract.functions.balanceOf(owner, int(token_id)).call
        return call(block_identifier=block) / 1e6

    fills = fills or {}
    settled, uncertain, why = _settle(position, fills)
    peers = [_settle(p, fills)[0] for p in positions or []]
    held = shared_holdings(settled, [settled, *peers], bal)
    recorded = recorded_holdings(settled)
    # Still in the wallet: ours to redeem. Recorded but gone (per side):
    # auto-redeem paid it, e.g. the winning side, leaving the worthless one.
    # Capped at the recorded shares: other positions may share the balance.
    # Gone shares a delayed sale or unconfirmed merge may have taken can't be
    # told apart from auto-redeemed ones: only the rest counts as paid.
    due = paid = 0.0
    unknown = False
    for r, h, rate, u in zip(recorded, held, rates, uncertain):
        due += min(h, r) * rate
        gone = max(r - h, 0.0)
        certain = max(r - u, 0.0)
        paid += max(certain - h, 0.0) * rate
        unknown |= gone > 1e-6 and u > 0 and rate > 0
    payout = due + paid
    note = f"payout unknown: {', '.join(why)} couldn't be settled" if unknown else None
    return Claim(
        position, resolved=True, payout=payout, note=note, auto=due < 1e-6 and paid > 0
    )


def _delayed_orders(position: dict) -> list[str]:
    """Order ids of the position's delayed sales: the buy's and any exit's."""
    ids = [e.get("order_id") for e in position.get("exits") or [] if e.get("pending")]
    if position.get("pending") == "sale":
        ids.append(position.get("clob_order_id"))
    return [i for i in ids if i]


def sale_fills(client, positions: list[dict]) -> dict[str, float]:
    """{order id: shares sold} for the positions' delayed sales, read from
    the orders. Orders that can't be read or haven't settled are left out."""
    out = {}
    for order_id in (i for p in positions for i in _delayed_orders(p)):
        try:
            order = client.get_order(order_id=order_id)
        except Exception:
            continue
        if str(order.status).lower() in ("delayed", "live"):
            continue
        out[order_id] = float(order.size_matched)
    return out


def _open_deposit_positions(storage: PositionStorage) -> tuple[list[dict], int]:
    rows = [
        p
        for p in storage.load_all()
        if p.get("status") == "open" and not p.get("redeem_tx") and p.get("condition_id")
    ]
    legacy = sum(1 for p in rows if p.get("holder", "eoa") != "deposit")
    return [p for p in rows if p.get("holder") == "deposit"], legacy


def _claims(
    positions: list[dict],
    manager: WalletManager,
    fills: Optional[dict[str, float]] = None,
    everyone: Optional[list[dict]] = None,
) -> list[Claim]:
    """`everyone` = all open deposit-wallet positions (they share its balance)."""
    w3 = manager.web3()
    out = []
    for p in positions:
        try:
            out.append(assess(p, w3, manager.deposit_wallet, fills, everyone or positions))
        except Exception as e:
            print(f"[{p['position_id'][:8]}] read failed: {e}", file=sys.stderr)
    return out


def _redeem(
    client, claim: Claim, storage: PositionStorage, done: Optional[dict[str, str]] = None
) -> bool:
    """Record one claim; `done` = {condition id: tx hash} redeemed this run.

    One redeem transaction pays out the wallet's whole balance of a market,
    so a second position on it is recorded without another transaction.
    """
    pid = claim.position["position_id"]
    if claim.note:
        print(f"[{pid[:8]}] not recorded, {claim.note}; run redeem again later")
        return False
    done = done if done is not None else {}
    cid = claim.position["condition_id"]
    if claim.payout > 0 and cid in done:
        tx_hash = AUTO_REDEEM if claim.auto else done[cid]
        storage.mark_redeemed(pid, tx_hash, payout=round(claim.payout, 6))
        print(f"[{pid[:8]}] paid ~{claim.payout:.2f} pUSD by this run's redeem of the market")
        return True
    if claim.auto:
        storage.mark_redeemed(pid, AUTO_REDEEM, payout=round(claim.payout, 6))
        print(f"[{pid[:8]}] Polymarket already paid ~{claim.payout:.2f} pUSD (auto-redeem)")
        return True
    if claim.payout <= 0:
        storage.update_status(pid, "lost")
        print(f"[{pid[:8]}] resolved with no payout - marked lost")
        return False
    tx = client.redeem_positions(condition_id=cid).wait()
    done[cid] = tx.transaction_hash
    storage.mark_redeemed(pid, tx.transaction_hash, payout=round(claim.payout, 6))
    print(f"[{pid[:8]}] redeemed ~{claim.payout:.2f} pUSD: {tx.transaction_hash}")
    return True


async def cmd(args) -> int:
    manager = WalletManager()
    storage = PositionStorage()
    if not manager.is_configured or not manager.deposit_wallet:
        print("No deposit wallet. Run `polyclaw wallet setup` first.", file=sys.stderr)
        return 1

    positions, legacy = _open_deposit_positions(storage)
    everyone = positions
    if args.command == "claim":
        positions = [p for p in positions if p["position_id"].startswith(args.position_id)]
        if len(positions) != 1:
            print(
                f"Expected one open deposit-wallet position matching "
                f"{args.position_id!r}, found {len(positions)}",
                file=sys.stderr,
            )
            return 1

    client = None
    fills: dict[str, float] = {}
    if any(_delayed_orders(p) for p in everyone):
        try:
            client = create_client()
            fills = sale_fills(client, everyone)
        except Exception:
            pass  # payouts that depend on the sale show as unknown
    try:
        claims = [c for c in _claims(positions, manager, fills, everyone) if c.resolved]
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if args.command == "list":
        rows = [
            {
                "position_id": c.position["position_id"],
                "market": c.position["question"][:60],
                "side": c.position["position"],
                "expected_payout": round(c.payout, 4),
                "auto_redeemed": c.auto,
                "note": c.note,
            }
            for c in claims
        ]
        if args.json:
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("No resolved deposit-wallet positions.")
        else:
            for r in rows:
                done = "  (already paid by auto-redeem)" if r["auto_redeemed"] else ""
                if r["note"]:
                    done = f"  ({r['note']})"
                print(
                    f"{r['position_id'][:8]}  {r['side']:<3}  ~{r['expected_payout']:.2f} pUSD  "
                    f"{r['market']}{done}"
                )
        if legacy and not args.json:
            print(f"\n{legacy} older position(s) live on the signing wallet: run `polyclaw recover scan`.")
        return 0

    if not claims:
        print("Nothing resolved to redeem.")
        return 0
    try:
        client = client or create_client()
    except ConfigError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 1

    failed = 0
    done: dict[str, str] = {}
    for c in claims:
        try:
            _redeem(client, c, storage, done)
        except Exception as e:
            failed += 1
            print(f"[{c.position['position_id'][:8]}] redeem failed: {e}", file=sys.stderr)
    return 1 if failed else 0


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] not in ("list", "all", "claim", "-h", "--help"):
        argv = ["claim", *argv]
    parser = argparse.ArgumentParser(description="Redeem resolved positions")
    sub = parser.add_subparsers(dest="command")
    lst = sub.add_parser("list", help="Resolved positions and expected payout")
    lst.add_argument("--json", action="store_true")
    sub.add_parser("all", help="Redeem every resolved position")
    claim = sub.add_parser("claim", help="Redeem one position")
    claim.add_argument("position_id")
    args = parser.parse_args(argv)
    if args.command in ("list", "all", "claim"):
        return asyncio.run(cmd(args))
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
