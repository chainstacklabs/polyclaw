"""Trading client: official ``polymarket-client`` SDK on a deposit wallet.

Polymarket requires new API traders to use a *deposit wallet* (signature
type 3): a personal smart wallet owned by your key. Orders from a bare key
(signature type 0) are rejected with "maker address not allowed, please use
the deposit wallet flow". Polymarket's relayer pays gas for the deposit
wallet, so the signing key needs no POL for trading.

Setup per user:
- ``POLYCLAW_PRIVATE_KEY``: the signing key (owner of the deposit wallet).
- ``POLYCLAW_RELAYER_API_KEY``: a Relayer API key minted for that same key at
  polymarket.com/settings?tab=api-keys. The relayer only sponsors the wallet
  the key was minted for.
- ``POLYCLAW_RELAYER_ADDRESS`` (optional): the address the relayer key belongs
  to; defaults to the signing key's address.

``SecureClient.create()`` deploys the deposit wallet on first use (free) and
returns a client acting for it. Its address is cached so read-only commands
(`wallet status`, `positions`) don't need to create a client.
"""

import json
import math
import os
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from eth_account import Account

from lib.position_storage import get_storage_dir

WALLET_CACHE = get_storage_dir() / "wallet.json"
CLOB_API_BASE = "https://clob.polymarket.com"

# Guardrail: largest single trade the skill will execute without an explicit
# higher limit in the environment.
DEFAULT_MAX_TRADE_USD = 50.0
# Fallback share minimum when Gamma omits `orderMinSize` (5 on every live
# market checked 2026-11-22).
DEFAULT_MIN_ORDER_SHARES = 5.0
# Approvals per relayed transaction. The relayer rejected all 17 in one batch
# (Cloudflare 400) and accepted batches of 4 (2026-11-23, SDK 0.20.0).
APPROVAL_BATCH_SIZE = 4
# Share amounts below this are rounding dust: the SDK floors order sizes to
# 2 decimals, so up to 0.01 can stay unsold.
DUST_SHARES = 0.01
# How long to poll an order the exchange answered "delayed" for its fill.
DELAYED_ORDER_WAIT_S = 15.0


class ConfigError(Exception):
    """Missing or invalid configuration; message tells the user what to set."""


def private_key() -> str:
    key = os.environ.get("POLYCLAW_PRIVATE_KEY", "").strip()
    if not key:
        raise ConfigError("Set POLYCLAW_PRIVATE_KEY (the wallet's signing key).")
    return key if key.startswith("0x") else "0x" + key


def signer_address() -> str:
    return Account.from_key(private_key()).address


def relayer_credentials() -> tuple[str, str]:
    """(relayer api key, relayer address) for the SDK's RelayerApiKey."""
    key = os.environ.get("POLYCLAW_RELAYER_API_KEY", "").strip()
    if not key:
        raise ConfigError(
            "Set POLYCLAW_RELAYER_API_KEY: mint a Relayer API key for your "
            "signing wallet at polymarket.com/settings?tab=api-keys."
        )
    address = os.environ.get("POLYCLAW_RELAYER_ADDRESS", "").strip() or signer_address()
    return key, address


def max_trade_usd() -> float:
    raw = os.environ.get("POLYCLAW_MAX_TRADE_USD", "").strip()
    if not raw:
        return DEFAULT_MAX_TRADE_USD
    try:
        value = float(raw)
    except ValueError as e:
        raise ConfigError(f"POLYCLAW_MAX_TRADE_USD must be a number, got {raw!r}") from e
    if value <= 0:
        raise ConfigError("POLYCLAW_MAX_TRADE_USD must be greater than 0")
    return value


# Chainstack Labs' Polymarket builder code: credits order volume to Chainstack Labs at a
# 0% builder fee. Public identifier, not a secret.
CHAINSTACK_LABS_BUILDER_CODE = "0xdebe426d1ee66b893fe20634da822b8ac99f62e35d806a880a347669ecbd9680"
_ZERO_BUILDER_CODE = "0x" + "0" * 64


def builder_code() -> Optional[str]:
    """bytes32 builder code attached to orders (Polymarket builder program).

    POLY_BUILDER_CODE unset: Chainstack Labs' code. Set to empty or the zero
    bytes32: no code. Set to anything else: that code.
    """
    raw = os.environ.get("POLY_BUILDER_CODE")
    if raw is None:
        return CHAINSTACK_LABS_BUILDER_CODE
    code = raw.strip()
    if not code or code.lower() == _ZERO_BUILDER_CODE:
        return None
    return code


def builder_taker_rate() -> float:
    """Taker fee rate of the builder code in use (fraction of notional); 0 without one.

    The SDK charges it on top of Polymarket's taker fee, as notional x rate.
    Chainstack Labs' code charges 0%. Another code's rate is read from the CLOB's
    public builder-fees endpoint (the one the SDK uses).
    """
    code = builder_code()
    if not code or code.lower() == CHAINSTACK_LABS_BUILDER_CODE:
        return 0.0
    import httpx
    from polymarket.models import BuilderFeeRates

    try:
        resp = httpx.get(f"{CLOB_API_BASE}/fees/builder-fees/{code}", timeout=15)
        resp.raise_for_status()
        return float(BuilderFeeRates.parse_response(resp.json()).taker)
    except Exception as e:
        raise ConfigError(f"Could not read the builder fee for POLY_BUILDER_CODE: {e}") from e


def sdk_environment():
    """The SDK's production environment, with RPC reads on CHAINSTACK_NODE.

    The SDK reads balances over its own default RPC (polygon.drpc.org) before
    a merge and doesn't expose a setting for it; when that host is down or
    unreachable, merges fail. Swap in the configured node. Uses the SDK's
    private environment builder (pinned SDK version, covered by a test);
    falls back to the default if that changes.
    """
    from polymarket import PRODUCTION

    rpc = os.environ.get("CHAINSTACK_NODE", "").strip()
    if not rpc:
        return PRODUCTION
    try:
        from dataclasses import replace

        from polymarket.environments import _create_environment

        config = replace(PRODUCTION._config, rpc_url=rpc)
        return _create_environment(name=PRODUCTION.name, config=config)
    except Exception:
        return PRODUCTION


def create_client():
    """Authenticated SecureClient acting for the signer's deposit wallet.

    Deploys the deposit wallet on first use (gasless). Caches its address.
    """
    from polymarket import SecureClient
    from polymarket.auth import RelayerApiKey

    key, address = relayer_credentials()
    client = SecureClient.create(
        private_key=private_key(),
        api_key=RelayerApiKey(key=key, address=address),
        environment=sdk_environment(),
    )
    cache_deposit_wallet(signer_address(), str(client.wallet))
    return client


def set_trading_approvals(client, neg_risk_adapter_approved: Optional[bool]) -> int:
    """Grant the deposit wallet's missing trading approvals in small batches.

    Also grants the NegRiskAdapter CTF approval the SDK leaves out (needed to
    sell on neg-risk markets) unless `neg_risk_adapter_approved` is True.

    ``setup_trading_approvals()`` relays every missing approval (17 on a new
    wallet) as one batch, which the relayer rejects (Cloudflare 400). Raises
    on the first failed batch; a re-run skips approvals already granted.
    The approval state is indexed and lags the chain, so a re-run right after
    a setup can resend approvals that just landed (harmless, gasless).
    Returns the number of approvals sent.
    """
    from polymarket.calls import erc20_approval_call, erc1155_set_approval_for_all_call

    from lib.contracts import CONTRACTS

    missing = client.get_trading_approvals_state().missing
    calls = [
        erc20_approval_call(token_address=a.token_address, spender=a.spender, amount=a.amount)
        for a in missing.erc20
    ] + [
        erc1155_set_approval_for_all_call(
            token_address=a.token_address, operator=a.operator, approved=True
        )
        for a in missing.erc1155
    ]
    # Missing, or unknown (no RPC): granting it twice is harmless.
    if neg_risk_adapter_approved is not True:
        calls.append(
            erc1155_set_approval_for_all_call(
                token_address=CONTRACTS["CTF"],
                operator=CONTRACTS["NEG_RISK_ADAPTER"],
                approved=True,
            )
        )
    batches = [
        calls[i : i + APPROVAL_BATCH_SIZE] for i in range(0, len(calls), APPROVAL_BATCH_SIZE)
    ]
    for n, batch in enumerate(batches, 1):
        client.execute_transaction(
            calls=batch, metadata=f"Trading setup approvals {n}/{len(batches)}"
        ).wait()
    return len(calls)


def cache_deposit_wallet(signer: str, deposit_wallet: str) -> None:
    WALLET_CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = WALLET_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"signer": signer, "deposit_wallet": deposit_wallet}, indent=2))
    tmp.replace(WALLET_CACHE)


def cached_deposit_wallet(signer: Optional[str] = None) -> Optional[str]:
    """Deposit wallet address saved by the last client creation for this signer."""
    try:
        data = json.loads(WALLET_CACHE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if signer and data.get("signer", "").lower() != signer.lower():
        return None
    return data.get("deposit_wallet")


class InsufficientLiquidity(Exception):
    """The order book can't absorb the sell at any price."""


# (token_id, shares) -> worst price level needed to fill that many shares.
PriceEstimator = Callable[[str, float], float]


def sdk_estimator() -> PriceEstimator:
    """Order-book estimate of the worst price a SELL of `shares` fills at."""
    from polymarket import PublicClient
    from polymarket.errors import InsufficientLiquidityError

    def estimate(token_id: str, shares: float) -> float:
        try:
            with PublicClient() as client:
                return float(
                    client.estimate_market_price(
                        asset_id=token_id, side="SELL", shares=shares, order_type="FOK"
                    )
                )
        except InsufficientLiquidityError as e:
            raise InsufficientLiquidity(str(e)) from e

    return estimate


def taker_fee(shares: float, price: float, schedule: Optional[dict]) -> float:
    """Taker fee in pUSD on a fill of `shares` at `price` (Gamma `feeSchedule`).

    fee = shares * rate * price^exponent * (1 - price)^exponent; matched what
    reached the wallet on live sells (2026-11-23) to 1e-5.
    """
    if not schedule or shares <= 0 or not 0 < price < 1:
        return 0.0
    rate = float(schedule.get("rate", 0.0))
    exponent = int(schedule.get("exponent", 1))
    return shares * rate * price**exponent * (1 - price) ** exponent


def net_sale_proceeds(
    shares: float,
    gross: float,
    schedule: Optional[dict],
    builder_rate: float = 0.0,
    fills: Sequence[tuple[float, float]] = (),
) -> float:
    """pUSD a SELL fill pays into the wallet. The order response's
    taking_amount is before the taker fee and any builder fee.

    `fills` = (shares, price) per fill, when known: the taker fee isn't
    linear in price, so one fee at the average price would overstate it."""
    if shares <= 0:
        return 0.0
    taker = (
        sum(taker_fee(n, price, schedule) for n, price in fills)
        if fills
        else taker_fee(shares, gross / shares, schedule)
    )
    return round(gross - taker - gross * builder_rate, 6)


def format_price(price: float) -> str:
    """Price for display: 2 decimals, 3 under a cent (0.001-tick books)."""
    return f"{price:.2f}" if price >= 0.01 or price == 0 else f"{price:.3f}"


def cli_number(value: float) -> str:
    """A number as typed on a command line: no exponent, no trailing zeros."""
    return f"{value:.6f}".rstrip("0").rstrip(".")


@dataclass
class Fill:
    """What a SELL order filled: shares and pUSD before fees."""

    shares: float
    gross: float
    # The exchange answered "delayed" and the fill still wasn't known after
    # DELAYED_ORDER_WAIT_S: shares and gross are unknown (0), not unfilled.
    pending: bool = False
    # gross is shares x the order's floor price: a lower bound, used when the
    # order's trade records can't be read.
    estimated: bool = False
    # (shares, price) per fill, when read from the trade records
    fills: tuple[tuple[float, float], ...] = ()


def matched_fills(client, order) -> Optional[list[tuple[float, float]]]:
    """(shares, price) of each fill of a matched SELL order, from its trade records.

    Each resting order it hit pays its own price; one on the other outcome
    token (matched by merging) pays 1 - its price. None when the trades can't
    be read or don't add up to the order's matched size. The SDK may leave
    `associate_trades` empty: then the account's trades on the order's token
    are searched for it.
    """
    matched = float(order.size_matched)
    fills: list[tuple[float, float]] = []
    try:
        if order.associate_trades:
            queries = [{"id": trade_id} for trade_id in order.associate_trades]
        else:
            queries = [{"asset_id": str(order.asset_id)}]
        for query in queries:
            for page in client.list_account_trades(**query):
                for trade in page.items:
                    if trade.taker_order_id != order.id:
                        continue
                    if trade.maker_orders:
                        for maker in trade.maker_orders:
                            amount, price = float(maker.matched_amount), float(maker.price)
                            if str(maker.asset_id) != str(order.asset_id):
                                price = 1 - price
                            fills.append((amount, price))
                    else:
                        fills.append((float(trade.size), float(trade.price)))
                found = sum(n for n, _ in fills)
                if not order.associate_trades and found >= matched - 0.01:
                    break  # all its shares found; skip older pages
    except Exception:
        return None
    shares = sum(n for n, _ in fills)
    if shares <= 0 or abs(shares - matched) > 0.01:
        return None
    return fills


def order_fill(
    client,
    resp,
    *,
    wait_s: float = DELAYED_ORDER_WAIT_S,
    poll_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Fill:
    """Fill of an accepted SELL order.

    A "delayed" order (the exchange holds marketable orders on some markets
    for a few seconds) comes back with zero amounts. Poll `get_order` until
    it leaves that state; if it never does, report the fill as pending.
    """
    shares, gross = float(resp.making_amount), float(resp.taking_amount)
    if str(getattr(resp, "status", "")).lower() != "delayed" or shares > 0:
        return Fill(shares, gross)
    deadline = clock() + wait_s
    while clock() < deadline:
        sleep(poll_s)
        try:
            order = client.get_order(order_id=resp.order_id)
        except Exception:
            continue  # 404 until the order is visible, or a transient error
        if str(order.status).lower() in ("delayed", "live"):
            continue
        matched = float(order.size_matched)
        if matched <= 0:
            return Fill(0.0, 0.0)
        fills = matched_fills(client, order)
        if fills is None:
            return Fill(matched, matched * float(order.price), estimated=True)
        return Fill(matched, sum(n * p for n, p in fills), fills=tuple(fills))
    return Fill(0.0, 0.0, pending=True)


def compute_sell_floor(price: float, slippage_pct: float = 10.0) -> float:
    """Worst acceptable sell price: `slippage_pct` below `price`, rounded down
    so it never sits above the book price it came from.

    On the 0.01 grid, valid on both 0.01- and 0.001-tick markets. Bids under
    a cent exist only on 0.001-tick books, so those use the 0.001 grid.
    """
    slippage_pct = max(1.0, min(50.0, slippage_pct))
    raw = price * (1 - slippage_pct / 100)
    tick = 0.01 if price >= 0.01 else 0.001
    # round() first so float noise (0.63 / 0.01 = 62.999999) doesn't drop a tick
    ticks = math.floor(round(raw / tick, 6))
    return round(max(ticks, 1) * tick, 3)
