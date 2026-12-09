#!/usr/bin/env python3
"""Sell (exit) a position held in the deposit wallet.

  sell <position_id>                              Preview a full exit (id prefix is enough)
  sell <position_id> --yes --min-price <floor>    Execute it at the previewed floor
  sell <position_id> --shares 10                  Sell only part of it

A full exit first merges any YES + NO pairs the position still holds (each
pair is worth exactly 1 pUSD, no slippage), then sells the rest of your side
on the order book with a FAK order and a price floor. Without ``--yes`` it
only prints a preview and the exact command to confirm it. Holdings are the
position's share of the wallet balance (lib.pnl.shared_holdings). Selling is
allowed in close-only regions.

Exit codes: 0 = done (or preview), 1 = refused / failed before anything
changed, 3 = partly done (partial fill, or merge done but the sell failed),
4 = outcome unknown (merge not confirmed, the sale was delayed and its fill
isn't known yet, or positions.json couldn't be updated): don't retry; check
`positions` later, or restore the printed unrecorded exit.
"""

import argparse
import asyncio
import json
import math
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Union

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

from lib.redact import install as redact_output  # noqa: E402

redact_output()  # keep the RPC URL's access key out of printed errors

from polymarket.errors import TransactionFailedError  # noqa: E402

from lib.gamma_client import SUPPORTED_VERSIONS, GammaClient, Market  # noqa: E402
from lib.pnl import settled_peers, shared_holdings, uncertain_claim  # noqa: E402
from lib.position_storage import PositionStorage  # noqa: E402
from lib.trading import (  # noqa: E402
    DEFAULT_MIN_ORDER_SHARES,
    DUST_SHARES,
    ConfigError,
    InsufficientLiquidity,
    PriceEstimator,
    builder_code,
    builder_taker_rate,
    cli_number,
    compute_sell_floor,
    create_client,
    format_price,
    net_sale_proceeds,
    order_fill,
    sdk_estimator,
    taker_fee,
)
from lib.wallet_manager import WalletManager  # noqa: E402

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_PARTIAL = 3
EXIT_UNCONFIRMED = 4

DEFAULT_SLIPPAGE_PCT = 5.0


@dataclass
class SellPlan:
    position_id: str
    market_id: str
    question: str
    condition_id: str
    protocol: str
    side: str
    token_id: str
    held_shares: float  # your side, in the deposit wallet
    held_other: float  # the other side, left over if its sell failed at buy time
    merge_shares: float  # YES + NO pairs merged back to pUSD first (1 pUSD each)
    sell_shares: float
    est_price: float  # worst book level needed to fill sell_shares now
    sell_floor: float  # lowest price the order accepts
    # worst case, after fees: merge_shares + sell_shares * sell_floor - fees
    est_proceeds: float
    full_exit: bool
    fee_schedule: Optional[dict] = None  # Gamma feeSchedule; None = no taker fee
    builder_fee_rate: float = 0.0  # POLY_BUILDER_CODE's taker fee, fraction of notional


@dataclass
class SellResult:
    plan: SellPlan
    merge_tx: Optional[str] = None
    sell_order_id: Optional[str] = None
    sold_shares: float = 0.0
    proceeds: float = 0.0  # pUSD received from the sell
    # proceeds = sold shares x the floor (a lower bound): a delayed order
    # reported its matched size but not its fill prices
    proceeds_estimated: bool = False
    # The exchange delayed the order and its fill wasn't known in time
    sale_pending: bool = False
    # Relayer id of a merge that was accepted but not confirmed
    merge_relayer_id: Optional[str] = None
    error: Optional[str] = None
    # positions.json couldn't be updated; holds the unrecorded exit
    record_error: Optional[str] = None


def _floor_shares(value: float) -> float:
    """Round shares down to 2 decimals so we never try to sell more than held."""
    # round() first so float noise (5.1 * 100 = 509.99999999999994) doesn't drop a cent;
    # 1 base unit is 1e-6 shares (1e-4 cents), so truly short balances still floor down.
    return math.floor(round(value * 100, 6)) / 100


def plan_sell(
    position: dict,
    market: Market,
    held_shares: float,
    held_other: float,
    estimate: PriceEstimator,
    *,
    shares: Optional[float] = None,
    slippage_pct: float = DEFAULT_SLIPPAGE_PCT,
    min_price: Optional[float] = None,
    builder_rate: Union[float, Callable[[], float]] = 0.0,
) -> SellPlan:
    """Validate a sell and work out what it will do. Raises ValueError if refused.

    `held_shares` / `held_other` = the position's share of the wallet balance.
    `min_price` = the floor the user confirmed: refuse if the book has moved
    so far that the new floor would sit below it. `builder_rate` may be a
    function: it's called only when the plan sells (a merge pays no fee).
    """
    pid = position["position_id"]
    if position.get("status") != "open":
        raise ValueError(f"Position {pid[:8]} is {position.get('status')}, not open")
    if position.get("holder", "eoa") != "deposit":
        raise ValueError(
            "This position was opened by polyclaw <= 0.1.0 and its tokens sit on the "
            "signing wallet. Use `polyclaw recover scan` for it."
        )
    if market.version not in SUPPORTED_VERSIONS:
        raise ValueError(f"Market {market.id} is on unknown protocol {market.version!r}")
    if market.resolved or market.closed:
        raise ValueError(
            f"Market {market.id} is closed, so there's no order book. "
            "If it resolved in your favor, use `polyclaw redeem list`."
        )
    if not market.active or not market.accepting_orders:
        raise ValueError(f"Market {market.id} is not accepting orders right now")
    if held_shares < DUST_SHARES:
        raise ValueError(
            f"The deposit wallet holds no {position['position']} shares for this "
            "position (already sold or redeemed?)"
        )

    min_shares = market.order_min_size or DEFAULT_MIN_ORDER_SHARES
    full_exit = shares is None
    if full_exit:
        merge_shares = _floor_shares(min(held_shares, held_other))
        if merge_shares < DUST_SHARES:
            merge_shares = 0.0
        sell_shares = _floor_shares(held_shares - merge_shares)
        if sell_shares < min_shares:
            if merge_shares == 0:
                raise ValueError(
                    f"{held_shares:g} shares is below this market's {min_shares:g}-share "
                    "minimum order, so it can't be sold. Hold it and redeem after resolution."
                )
            sell_shares = 0.0  # merge only; the remainder is below the order minimum
    else:
        if shares <= 0:
            raise ValueError("--shares must be greater than 0")
        if shares > held_shares + 1e-9:
            raise ValueError(f"--shares {shares:g} is more than the {held_shares:g} held")
        merge_shares = 0.0
        sell_shares = _floor_shares(shares)
        if sell_shares < min_shares:
            raise ValueError(
                f"--shares {shares:g} is below this market's {min_shares:g}-share minimum"
            )

    est_price = sell_floor = 0.0
    if callable(builder_rate):
        builder_rate = builder_rate() if sell_shares > 0 else 0.0
    if sell_shares > 0:
        try:
            est_price = estimate(position["token_id"], sell_shares)
        except InsufficientLiquidity as e:
            raise ValueError(
                f"The order book can't absorb {sell_shares:g} shares right now ({e}). "
                "Try a smaller --shares."
            ) from e
        sell_floor = compute_sell_floor(est_price, slippage_pct)
        if min_price is not None:
            if sell_floor < min_price - 1e-9:
                raise ValueError(
                    f"The price moved: the floor would now be {format_price(sell_floor)}, "
                    f"below the {format_price(min_price)} you confirmed (--min-price). "
                    "Nothing was sold; preview again."
                )
            sell_floor = max(sell_floor, min_price)

    gross = sell_shares * sell_floor
    fees = taker_fee(sell_shares, sell_floor, market.fee_schedule) + gross * builder_rate
    return SellPlan(
        position_id=pid,
        market_id=market.id,
        question=market.question,
        condition_id=market.condition_id,
        protocol=market.version,
        side=position["position"],
        token_id=position["token_id"],
        held_shares=held_shares,
        held_other=held_other,
        merge_shares=merge_shares,
        sell_shares=sell_shares,
        est_price=est_price,
        sell_floor=sell_floor,
        est_proceeds=round(merge_shares + gross - fees, 4),
        full_exit=full_exit,
        fee_schedule=market.fee_schedule,
        builder_fee_rate=builder_rate,
    )


def _record(
    storage: PositionStorage, plan: SellPlan, result: SellResult, record: dict, close: bool
) -> None:
    """Append the exit to positions.json; on failure keep it on the result."""
    record = {"time": datetime.now(timezone.utc).isoformat(), **record}
    try:
        if not storage.record_exit(plan.position_id, record, close=close):
            raise LookupError(f"Position {plan.position_id} is no longer in positions.json")
    except Exception as e:
        result.record_error = f"{e}\nUnrecorded exit: {json.dumps(record)}"


def _refuse_unsettled_sale(position: dict, positions: list[dict], plan: SellPlan) -> None:
    """Refuse a sale while this position's own unconfirmed split, sale or
    merge may still spend its shares, if other positions hold the same token:
    landing after the plan, it would leave the sale only their shares."""
    if plan.sell_shares <= 0 or uncertain_claim(position, plan.token_id) <= 0:
        return
    peers = settled_peers(position, positions, plan.token_id)
    if peers:
        others = ", ".join(p.get("position_id", "?")[:8] for p in peers)
        raise ValueError(
            "This position has an unconfirmed split, sale or merge that may still "
            f"spend the shares this sale would sell, and {others} holds the same "
            "token: if it lands first, the sale takes their shares. Run `polyclaw "
            f"positions` and try again once it lands. If it failed, sell {others} first."
        )


def execute_sell(client, plan: SellPlan, storage: PositionStorage) -> SellResult:
    """Merge pairs (if any), sell on the book, record what happened."""
    result = SellResult(plan=plan)

    if plan.merge_shares > 0:
        handle = client.merge_positions(
            condition_id=plan.condition_id,
            amount=int(round(plan.merge_shares * 1e6)),  # base units
        )
        try:
            result.merge_tx = handle.wait().transaction_hash
        except TransactionFailedError:
            raise  # the relayer reports it failed: nothing changed
        except Exception as e:
            # Accepted but not confirmed (e.g. the SDK's poll timed out): it
            # may still land. Don't sell until the wallet's balance is known.
            result.merge_relayer_id = getattr(handle, "transaction_id", None) or "?"
            result.error = f"Merge not confirmed: {e}"
            # Recorded apart from merged_shares, which counts confirmed merges only
            _record(storage, plan, result, {
                "merged_shares": 0.0,
                "merge_tx": None,
                "merge_pending_shares": plan.merge_shares,
                "merge_relayer_id": result.merge_relayer_id,
                "sold_shares": 0.0,
                "proceeds": 0.0,
                "order_id": None,
            }, close=False)
            return result

    if plan.sell_shares > 0:
        try:
            resp = client.place_market_order(
                asset_id=plan.token_id,
                side="SELL",
                shares=plan.sell_shares,
                min_price=plan.sell_floor,
                order_type="FAK",
                builder_code=builder_code(),
            )
            if getattr(resp, "ok", False):
                result.sell_order_id = resp.order_id
                fill = order_fill(client, resp)
                result.sold_shares = fill.shares
                result.sale_pending = fill.pending
                result.proceeds_estimated = fill.estimated
                result.proceeds = net_sale_proceeds(
                    fill.shares,
                    fill.gross,
                    plan.fee_schedule,
                    plan.builder_fee_rate,
                    fills=fill.fills,
                )
                if fill.pending:
                    result.error = (
                        "The exchange delayed the order and its fill wasn't known in time"
                    )
                elif result.sold_shares < plan.sell_shares - DUST_SHARES:
                    result.error = (
                        f"Partial fill: sold {result.sold_shares:g} of {plan.sell_shares:g}"
                    )
            else:
                result.error = getattr(resp, "message", None) or "Order rejected"
        except Exception as e:
            if result.merge_tx is None:
                raise  # nothing changed yet
            result.error = str(e)  # merge already happened; report, don't raise

    if result.merge_tx is None and result.sold_shares == 0 and not result.sale_pending:
        return result  # nothing happened (e.g. order rejected); nothing to record
    remaining = plan.held_shares - plan.merge_shares - result.sold_shares
    # Keep the position open while either side still has shares, so `redeem`
    # still sees what's left. A --shares sell that empties it closes it too.
    other_left = plan.held_other - plan.merge_shares
    record = {
        "merged_shares": plan.merge_shares,
        "merge_tx": result.merge_tx,
        "sold_shares": result.sold_shares,
        "proceeds": result.proceeds,
        "order_id": result.sell_order_id,
    }
    if result.sale_pending:
        record["pending"] = True  # fill unknown: sold_shares/proceeds are 0, not final
        record["requested_shares"] = plan.sell_shares
    _record(
        storage,
        plan,
        result,
        record,
        close=(
            not result.sale_pending
            and remaining < DUST_SHARES
            and other_left < DUST_SHARES
        ),
    )
    return result


def _find_position(storage: PositionStorage, prefix: str) -> dict:
    matches = [p for p in storage.load_all() if p["position_id"].startswith(prefix)]
    if len(matches) != 1:
        raise ValueError(f"Expected one position matching {prefix!r}, found {len(matches)}")
    return matches[0]


def confirm_command(plan: SellPlan, args) -> str:
    """The exact command that executes this preview at its floor."""
    cmd = f"uv run python scripts/polyclaw.py sell {plan.position_id} --yes"
    if args.shares is not None:
        cmd += f" --shares {cli_number(args.shares)}"
    if args.slippage != DEFAULT_SLIPPAGE_PCT:
        cmd += f" --slippage {cli_number(args.slippage)}"
    if plan.sell_shares:
        cmd += f" --min-price {cli_number(plan.sell_floor)}"
    return cmd


def _print_plan(plan: SellPlan) -> None:
    other = "NO" if plan.side == "YES" else "YES"
    print(f"Market:   {plan.question}")
    extra = f" + {plan.held_other:g} {other}" if plan.held_other else ""
    print(f"Holding:  {plan.held_shares:g} {plan.side}{extra}")
    step = 1
    if plan.merge_shares:
        n = f"{plan.merge_shares:g}"
        print(f"Step {step}:   merge {n} {plan.side} + {n} {other} -> {n} pUSD")
        step += 1
    if plan.sell_shares:
        print(
            f"Step {step}:   sell {plan.sell_shares:g} {plan.side} at >= "
            f"{format_price(plan.sell_floor)} (book now fills at ~{plan.est_price:.3f})"
        )
    fees = " after fees" if plan.sell_shares and (plan.fee_schedule or plan.builder_fee_rate) else ""
    print(f"Estimate: >= ${plan.est_proceeds:.2f} pUSD back{fees}")
    left = plan.held_shares - plan.merge_shares - plan.sell_shares
    if left >= DUST_SHARES:
        print(f"Keeps:    {left:g} {plan.side}")
    other_left = plan.held_other - plan.merge_shares
    if other_left >= DUST_SHARES:
        print(f"Keeps:    {other_left:g} {other} (redeem it if {other} wins)")


def _refuse_unconfirmed_floor(plan, args, noun: str) -> int:
    """--yes on a plan that places a sell order needs the floor the user confirmed."""
    confirm = confirm_command(plan, args)
    msg = (
        f"--yes {noun} places a sell order: pass --min-price with the floor you confirmed "
        "(run without --yes to see it)."
    )
    if args.json:
        print(json.dumps(
            {"executed": False, "error": msg, "plan": asdict(plan), "confirm_command": confirm},
            indent=2,
        ))
    else:
        print(f"Refused: {msg}", file=sys.stderr)
        print(f"Current floor: run  {confirm}", file=sys.stderr)
    return EXIT_REFUSED


def cmd_sell(args) -> int:
    storage = PositionStorage()
    manager = WalletManager()
    try:
        position = _find_position(storage, args.position_id)
        if not manager.deposit_wallet:
            raise ValueError("No deposit wallet. Run `polyclaw wallet setup` first.")
        market = asyncio.run(GammaClient().get_market(position["market_id"]))
        protocol = position.get("protocol", "v1")
        # Both sides at one block: a pending merge landing between two reads
        # would mix two states (e.g. this position's YES but not its NO).
        block = manager.web3().eth.block_number
        # Other open positions on the same tokens share the wallet balance:
        # sell and merge only this position's part of it. Refused when
        # unconfirmed outcomes leave it unclear whose shares are left.
        held, held_other = shared_holdings(
            position,
            storage.get_open(),
            lambda token: manager.token_balance(
                manager.deposit_wallet, token, protocol, block=block
            ),
            refuse_contested=True,
        )
        plan = plan_sell(
            position,
            market,
            held,
            held_other,
            sdk_estimator(),
            shares=args.shares,
            slippage_pct=args.slippage,
            min_price=args.min_price,
            builder_rate=builder_taker_rate,
        )
        _refuse_unsettled_sale(position, storage.get_open(), plan)
    except (ValueError, ConfigError) as e:
        print(f"Refused: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as e:
        print(f"Error: could not prepare the sell: {e}", file=sys.stderr)
        return EXIT_REFUSED

    if not args.yes:
        confirm = confirm_command(plan, args)
        if args.json:
            print(
                json.dumps(
                    {"executed": False, "plan": asdict(plan), "confirm_command": confirm},
                    indent=2,
                )
            )
        else:
            _print_plan(plan)
            print("\nPREVIEW ONLY - nothing was sold. To execute at this floor, run:")
            print(f"  {confirm}")
        return EXIT_OK

    if plan.sell_shares and args.min_price is None:
        # The preview's promise: never sell below the floor the user saw.
        # Without --min-price the floor would come from the book right now.
        return _refuse_unconfirmed_floor(plan, args, "on a sell")

    try:
        client = create_client()
        result = execute_sell(client, plan, storage)
    except ConfigError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Run the preview again to see what the deposit wallet holds now.", file=sys.stderr)
        return EXIT_REFUSED

    unconfirmed = (
        result.sale_pending
        or result.merge_relayer_id is not None
        or result.record_error is not None
    )
    if result.error and result.merge_tx is None and result.sold_shares == 0 and not unconfirmed:
        print(f"Refused by the exchange, nothing was sold: {result.error}", file=sys.stderr)
        return EXIT_REFUSED

    if args.json:
        print(json.dumps(asdict(result), indent=2))
    else:
        _print_plan(plan)
        if result.merge_tx:
            print(f"\nMerge tx:   {result.merge_tx}")
        if plan.sell_shares:
            print(
                f"Sell order: {result.sell_order_id or '-'} sold {result.sold_shares:g} "
                f"for ${result.proceeds:.2f}"
            )
        if result.merge_relayer_id:
            print(f"\nWARNING: {result.error} (relayer transaction {result.merge_relayer_id}).")
            print("It may still land. Nothing was sold. Don't retry now: preview the sell")
            print("again in a minute; it reads what the wallet holds.")
        elif result.sale_pending:
            print(f"\nWARNING: {result.error} (order {result.sell_order_id}).")
            print("It may have filled. Don't retry: run `polyclaw positions` in a minute.")
        elif result.error:
            print(f"\nWARNING: {result.error}")
            print("Unsold shares stay in the deposit wallet; run `polyclaw sell` to retry.")
        if result.proceeds_estimated:
            print("Proceeds are a lower bound (sold shares x the floor).")
    if result.record_error:
        print(f"\nERROR: the exit wasn't recorded: {result.record_error}", file=sys.stderr)
    if unconfirmed:
        return EXIT_UNCONFIRMED
    return EXIT_PARTIAL if result.error else EXIT_OK


def main() -> int:
    parser = argparse.ArgumentParser(description="Sell (exit) a position")
    parser.add_argument("position_id", help="Position ID (prefix is enough)")
    parser.add_argument(
        "--shares", type=float, help="Sell only this many shares (default: full exit)"
    )
    parser.add_argument(
        "--slippage",
        type=float,
        default=DEFAULT_SLIPPAGE_PCT,
        help="Max %% below the current book price (1-50, default 5)",
    )
    parser.add_argument(
        "--min-price",
        type=float,
        help="Floor you confirmed from the preview: refuse if the new floor is lower",
    )
    parser.add_argument("--yes", action="store_true", help="Execute (default: preview only)")
    parser.add_argument("--json", action="store_true", help="JSON output")
    return cmd_sell(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
