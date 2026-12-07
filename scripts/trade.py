#!/usr/bin/env python3
"""Buy a position: split pUSD into YES + NO, then sell the side you don't want.

Runs on the deposit wallet through the official SDK (gasless). Without
``--yes`` it only prints a preview, spends nothing, and prints the exact
command that executes it at the previewed floor (``--min-price``).

Exit codes: 0 = done (or preview), 1 = refused / failed before spending,
3 = split done but the unwanted side was not (fully) sold,
4 = money moved but the outcome isn't confirmed or recorded (split not
confirmed by the relayer, sale delayed by the exchange, or positions.json
write failed): don't retry, report what was printed.
"""

import argparse
import asyncio
import json
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

from lib.redact import install as redact_output  # noqa: E402

redact_output()  # keep the RPC URL's access key out of printed errors

from polymarket.errors import TransactionFailedError  # noqa: E402

from lib.gamma_client import SUPPORTED_VERSIONS, GammaClient, Market  # noqa: E402
from lib.position_storage import PositionEntry, PositionStorage  # noqa: E402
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
    max_trade_usd,
    net_sale_proceeds,
    order_fill,
    sdk_estimator,
    taker_fee,
)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_PARTIAL = 3
EXIT_UNCONFIRMED = 4
DEFAULT_SLIPPAGE_PCT = 10.0


@dataclass
class BuyPlan:
    market_id: str
    question: str
    condition_id: str
    protocol: str  # "v1" (CTF) or "v2" (Protocol V2); the SDK routes both
    side: str
    amount: float  # pUSD to split = shares of each side minted
    wanted_token_id: str
    unwanted_token_id: str
    wanted_price: float
    unwanted_price: float
    sell_unwanted: bool
    sell_floor: float  # worst price accepted for the unwanted side
    est_recovered: float  # pUSD back if the unwanted side sells at the floor, after fees
    est_cost: float  # amount - est_recovered
    est_entry_price: float  # est_cost per wanted share
    fee_schedule: Optional[dict] = None  # Gamma feeSchedule; None = no taker fee
    builder_fee_rate: float = 0.0  # POLY_BUILDER_CODE's taker fee, fraction of notional
    # Gamma's names for the two sides, e.g. "Over" (YES) / "Under" (NO)
    wanted_outcome: str = ""
    unwanted_outcome: str = ""


@dataclass
class BuyResult:
    executed: bool
    plan: BuyPlan
    split_tx: Optional[str] = None
    sell_order_id: Optional[str] = None
    sold_shares: float = 0.0
    sell_proceeds: float = 0.0  # pUSD the unwanted side sold for
    sell_error: Optional[str] = None
    position_id: Optional[str] = None
    # Relayer id of the split; when split_tx is None the relayer accepted the
    # split but didn't confirm it in time (it may still land)
    split_relayer_id: Optional[str] = None
    split_error: Optional[str] = None
    # The exchange delayed the sale and its fill wasn't known in time
    sale_pending: bool = False
    # sell_proceeds = sold shares x the floor (a lower bound)
    proceeds_estimated: bool = False
    # positions.json couldn't be written; the position is printed instead
    record_error: Optional[str] = None


def plan_buy(
    market: Market,
    side: str,
    amount: float,
    *,
    max_usd: float,
    skip_sell: bool = False,
    slippage_pct: float = DEFAULT_SLIPPAGE_PCT,
    estimate: Optional[PriceEstimator] = None,
    min_price: Optional[float] = None,
    builder_rate: float = 0.0,
) -> BuyPlan:
    """Validate a buy and work out what it will do. Raises ValueError if refused.

    The unwanted side's sell floor sits `slippage_pct` under the order book's
    price for `amount` shares (`estimate`); without an estimator, under the
    Gamma mid price. `min_price` = the floor the user confirmed: refuse if
    the book has moved so far that the new floor would sit below it.
    """
    side = side.upper()
    if side not in ("YES", "NO"):
        raise ValueError("Side must be YES or NO")
    if amount <= 0:
        raise ValueError("Amount must be greater than 0")
    if amount > max_usd:
        raise ValueError(
            f"Amount ${amount:.2f} is above the ${max_usd:.2f} limit "
            "(POLYCLAW_MAX_TRADE_USD)"
        )
    if market.version not in SUPPORTED_VERSIONS:
        raise ValueError(
            f"Market {market.id} is on unknown protocol {market.version!r}; "
            f"supported: {', '.join(SUPPORTED_VERSIONS)}"
        )
    if market.closed or not market.active or not market.accepting_orders:
        raise ValueError(f"Market {market.id} is not open for trading")
    if not market.condition_id or not market.yes_token_id or not market.no_token_id:
        raise ValueError(f"Market {market.id} is missing token or condition data")

    wanted, unwanted = (
        (market.yes_token_id, market.no_token_id)
        if side == "YES"
        else (market.no_token_id, market.yes_token_id)
    )
    wanted_price, unwanted_price = (
        (market.yes_price, market.no_price)
        if side == "YES"
        else (market.no_price, market.yes_price)
    )

    sell_price = unwanted_price
    if not skip_sell:
        min_shares = market.order_min_size or DEFAULT_MIN_ORDER_SHARES
        if amount < min_shares:
            raise ValueError(
                f"${amount:.2f} mints {amount:g} shares of each side, below this "
                f"market's {min_shares:g}-share minimum order. Use at least "
                f"${min_shares:g}, or --skip-sell to keep both sides."
            )
        if estimate is not None:
            try:
                sell_price = estimate(unwanted, amount)
            except InsufficientLiquidity as e:
                raise ValueError(
                    f"The order book can't absorb {amount:g} shares of the unwanted "
                    f"side right now ({e}). Try a smaller amount or --skip-sell."
                ) from e
    sell_floor = compute_sell_floor(sell_price, slippage_pct)
    if not skip_sell and min_price is not None:
        if sell_floor < min_price - 1e-9:
            raise ValueError(
                f"The price moved: the sell floor would now be {format_price(sell_floor)}, "
                f"below the {format_price(min_price)} you confirmed (--min-price). "
                "Nothing was spent; preview again."
            )
        sell_floor = max(sell_floor, min_price)

    recovered = 0.0
    if not skip_sell:
        # Worst case: every share sells at the floor, less the taker fee
        # (lowest net there too: net per share rises with the price).
        gross = amount * sell_floor
        fees = taker_fee(amount, sell_floor, market.fee_schedule) + gross * builder_rate
        recovered = round(gross - fees, 4)
    cost = round(amount - recovered, 4)
    return BuyPlan(
        market_id=market.id,
        question=market.question,
        condition_id=market.condition_id,
        protocol=market.version,
        side=side,
        amount=amount,
        wanted_token_id=wanted,
        unwanted_token_id=unwanted,
        wanted_price=wanted_price,
        unwanted_price=unwanted_price,
        sell_unwanted=not skip_sell,
        sell_floor=sell_floor,
        est_recovered=recovered,
        est_cost=cost,
        est_entry_price=round(cost / amount, 4),
        fee_schedule=market.fee_schedule,
        builder_fee_rate=builder_rate,
        wanted_outcome=market.outcome_name(side),
        unwanted_outcome=market.outcome_name("NO" if side == "YES" else "YES"),
    )


def execute_buy(client, plan: BuyPlan, storage: PositionStorage) -> BuyResult:
    """Split on the deposit wallet, sell the unwanted side, record the position.

    Raises only while nothing was spent: the split request was refused, or
    the relayer reports the split failed. Once the relayer accepted it,
    problems are reported on the result instead.
    """
    result = BuyResult(executed=True, plan=plan)

    handle = client.split_position(
        condition_id=plan.condition_id,
        amount=int(round(plan.amount * 1e6)),  # pUSD base units
    )
    result.split_relayer_id = getattr(handle, "transaction_id", None)
    try:
        result.split_tx = handle.wait().transaction_hash
    except TransactionFailedError:
        raise  # the relayer reports it failed: nothing was spent
    except Exception as e:
        # Accepted but not confirmed (e.g. the SDK's poll timed out): it may
        # still land. Record it so `sell` can merge it back; don't sell blind.
        result.split_error = f"Split not confirmed: {e}"

    if plan.sell_unwanted and result.split_tx:
        try:
            resp = client.place_market_order(
                asset_id=plan.unwanted_token_id,
                side="SELL",
                shares=plan.amount,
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
                result.sell_proceeds = net_sale_proceeds(
                    fill.shares,
                    fill.gross,
                    plan.fee_schedule,
                    plan.builder_fee_rate,
                    fills=fill.fills,
                )
                if fill.pending:
                    result.sell_error = (
                        "The exchange delayed the sale and its fill wasn't known in time"
                    )
                # The SDK floors order sizes to 2 decimals: up to 0.01 is dust.
                elif result.sold_shares < plan.amount - DUST_SHARES:
                    result.sell_error = (
                        f"Partial fill: sold {result.sold_shares:g} of {plan.amount:g}"
                    )
            else:
                result.sell_error = getattr(resp, "message", None) or "Order rejected"
        except Exception as e:  # split already happened; report, don't raise
            result.sell_error = str(e)

    pending = "split" if not result.split_tx else ("sale" if result.sale_pending else None)
    entry = PositionEntry(
        position_id=str(uuid.uuid4()),
        market_id=plan.market_id,
        question=plan.question,
        position=plan.side,
        token_id=plan.wanted_token_id,
        entry_time=datetime.now(timezone.utc).isoformat(),
        entry_amount=plan.amount,
        entry_price=plan.est_entry_price,
        split_tx=result.split_tx,
        clob_order_id=result.sell_order_id,
        clob_filled=result.sold_shares > 0,
        condition_id=plan.condition_id,
        holder="deposit",
        unwanted_token_id=plan.unwanted_token_id,
        sold_shares=result.sold_shares,
        # None while the sale is pending: P&L then uses the preview estimate
        sell_proceeds=None if result.sale_pending else result.sell_proceeds,
        protocol=plan.protocol,
        pending=pending,
        split_relayer_id=result.split_relayer_id,
    )
    try:
        storage.add(entry)
        result.position_id = entry.position_id
    except Exception as e:
        result.record_error = f"{e}\nUnrecorded position: {json.dumps(asdict(entry), default=str)}"
    return result


def _side(side: str, name: str) -> str:
    """YES / NO, with Gamma's outcome name when it isn't just Yes/No."""
    return side if not name or name.upper() == side else f'{side} ("{name}")'


def confirm_command(plan: BuyPlan, args) -> str:
    """The exact command that executes this preview at its floor."""
    cmd = f"uv run python scripts/polyclaw.py buy {plan.market_id} {plan.side} "
    cmd += f"{cli_number(plan.amount)} --yes"
    if not plan.sell_unwanted:
        return cmd + " --skip-sell"
    if args.slippage != DEFAULT_SLIPPAGE_PCT:
        cmd += f" --slippage {cli_number(args.slippage)}"
    return cmd + f" --min-price {cli_number(plan.sell_floor)}"


def _print_plan(plan: BuyPlan) -> None:
    other = "NO" if plan.side == "YES" else "YES"
    print(f"Market:   {plan.question}")
    print(
        f"Buy:      {_side(plan.side, plan.wanted_outcome)} with ${plan.amount:.2f} pUSD "
        "(deposit wallet)"
    )
    print(f"Step 1:   split ${plan.amount:.2f} -> {plan.amount:g} YES + {plan.amount:g} NO")
    if plan.sell_unwanted:
        print(
            f"Step 2:   sell {plan.amount:g} {_side(other, plan.unwanted_outcome)} at >= "
            f"{format_price(plan.sell_floor)} (now ~{format_price(plan.unwanted_price)})"
        )
        fees = " after fees" if plan.fee_schedule or plan.builder_fee_rate else ""
        print(
            f"Estimate: cost <= ${plan.est_cost:.2f}{fees}, "
            f"entry <= {plan.est_entry_price:.4f} per {plan.side} share"
        )
    else:
        print(f"Step 2:   skipped (--skip-sell): you keep {plan.amount:g} {other}")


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


async def cmd_buy(args) -> int:
    storage = PositionStorage()
    try:
        market = await GammaClient().get_market(args.market_id)
        plan = plan_buy(
            market,
            args.position,
            args.amount,
            max_usd=max_trade_usd(),
            skip_sell=args.skip_sell,
            slippage_pct=args.slippage,
            estimate=None if args.skip_sell else sdk_estimator(),
            min_price=args.min_price,
            builder_rate=0.0 if args.skip_sell else builder_taker_rate(),
        )
        storage.load_all()  # refuse now, not after the split, if it's unreadable
    except (ValueError, ConfigError) as e:
        print(f"Refused: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as e:
        print(f"Error: could not load market {args.market_id}: {e}", file=sys.stderr)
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
            print("\nPREVIEW ONLY - nothing was spent. To execute at this floor, run:")
            print(f"  {confirm}")
        return EXIT_OK

    if plan.sell_unwanted and args.min_price is None:
        # The preview's promise: never sell below the floor the user saw.
        # Without --min-price the floor would come from the book right now.
        return _refuse_unconfirmed_floor(plan, args, "on a buy that sells the other side")

    try:
        client = create_client()
    except ConfigError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as e:
        print(f"Error: could not connect the deposit wallet: {e}", file=sys.stderr)
        return EXIT_REFUSED

    try:
        result = execute_buy(client, plan, storage)
    except Exception as e:
        print(f"Split failed, nothing was bought: {e}", file=sys.stderr)
        return EXIT_REFUSED

    other = "NO" if plan.side == "YES" else "YES"
    if args.json:
        print(json.dumps(asdict(result), indent=2))
    else:
        _print_plan(plan)
        print(f"\nSplit tx:    {result.split_tx or '- (not confirmed)'}")
        if plan.sell_unwanted and result.split_tx:
            print(f"Sell order:  {result.sell_order_id or '-'} sold {result.sold_shares:g}")
        print(f"Position ID: {result.position_id or '- (not recorded)'}")
        if result.split_error:
            print(f"\nWARNING: {result.split_error} (relayer transaction {result.split_relayer_id}).")
            print(f"It may still land: then you hold {plan.amount:g} YES + {plan.amount:g} NO.")
            print("Don't retry the buy. Check `polyclaw positions` in a minute; `sell` on this")
            print("position merges both sides back into pUSD.")
        elif result.sale_pending:
            print(f"\nWARNING: {result.sell_error} (order {result.sell_order_id}).")
            print(f"It may have filled. Don't retry: check `polyclaw positions` for any {other} left.")
        elif result.sell_error:
            left = plan.amount - result.sold_shares
            print(f"\nWARNING: {result.sell_error}")
            print(f"You still hold {left:g} {other} in the deposit wallet (hedged, not lost).")
        if result.proceeds_estimated:
            print("Sale proceeds are a lower bound (sold shares x the floor).")
    if result.record_error:
        print(f"\nERROR: the position wasn't recorded: {result.record_error}", file=sys.stderr)
    if result.record_error or result.split_error or result.sale_pending:
        return EXIT_UNCONFIRMED
    return EXIT_PARTIAL if result.sell_error else EXIT_OK


def main() -> int:
    parser = argparse.ArgumentParser(description="Buy a Polymarket position")
    sub = parser.add_subparsers(dest="command")
    buy = sub.add_parser("buy", help="Buy YES or NO on a market")
    buy.add_argument("market_id", help="Gamma market ID")
    buy.add_argument("position", type=str.upper, choices=["YES", "NO"])
    buy.add_argument("amount", type=float, help="pUSD to spend on the split")
    buy.add_argument("--yes", action="store_true", help="Execute (default: preview only)")
    buy.add_argument("--skip-sell", action="store_true", help="Keep both sides")
    buy.add_argument(
        "--slippage",
        type=float,
        default=DEFAULT_SLIPPAGE_PCT,
        help="Max %% below the current price for the unwanted-side sell (1-50, default 10)",
    )
    buy.add_argument(
        "--min-price",
        type=float,
        help="Floor you confirmed from the preview: refuse if the new floor is lower",
    )
    buy.add_argument("--json", action="store_true", help="JSON output")

    args = parser.parse_args()
    if args.command == "buy":
        return asyncio.run(cmd_buy(args))
    parser.print_help()
    return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
