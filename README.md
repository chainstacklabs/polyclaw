<img width="1200" alt="Labs" src="https://user-images.githubusercontent.com/99700157/213291931-5a822628-5b8a-4768-980d-65f324985d32.png">

<p>
 <h3 align="center">Chainstack is the leading suite of services connecting developers with Web3 infrastructure</h3>
</p>

<p align="center">
  • <a target="_blank" href="https://chainstack.com/?utm_source=github&utm_medium=referral&utm_campaign=polyclaw">Homepage</a> •
  <a target="_blank" href="https://chainstack.com/protocols/?utm_source=github&utm_medium=referral&utm_campaign=polyclaw">Supported protocols</a> •
  <a target="_blank" href="https://chainstack.com/blog/?utm_source=github&utm_medium=referral&utm_campaign=polyclaw">Chainstack blog</a> •
  <a target="_blank" href="https://docs.chainstack.com/reference/blockchain-apis?utm_source=github&utm_medium=referral&utm_campaign=polyclaw">Blockchain API reference</a> • <br>
  • <a target="_blank" href="https://console.chainstack.com/sign-up?utm_source=github&utm_medium=referral&utm_campaign=polyclaw">Start for free</a> •
</p>

An [OpenClaw](https://github.com/openclaw/openclaw) agent skill for trading on **Polymarket**. It lets your AI agent browse prediction markets, buy and sell YES or NO, track P&L, redeem winnings, and find hedging pairs with an LLM. Trades run from your Polymarket deposit wallet on Polygon through Polymarket's official SDK, with a preview before any money moves.

📺 [Watch the video explainer](https://www.youtube.com/watch?v=s_uP802NVTE)

> **Also by Chainstack**
> - [**polymarket-alpha-bot**](https://github.com/chainstacklabs/polymarket-alpha-bot) — dashboard that finds hedging pairs across correlated markets and trades them.
> - [**pumpclaw**](https://github.com/chainstacklabs/pumpclaw) — the same kind of agent skill for trading pump.fun and Raydium LaunchLab coins on Solana.
> - [**hyperliquid-hip-4**](https://github.com/chainstacklabs/hyperliquid-hip-4) — examples and a market-maker bot for Hyperliquid's outcome markets.

---

**🚨 Scam alert:** scam bots post in Issues with links to sites that drain your wallet. Never share your private key, and don't follow links in issue comments. Deleted comments were scams; genuine contributors are welcome.

**⚠️ Not for production:** this code is for learning, it isn't audited, and it isn't financial advice. An agent using it trades real funds; keep only what you can afford to lose in the wallet. Polymarket restricts trading in some regions; check that you're allowed to trade where you are.

---

## Getting started

### 1. Prerequisites

- [uv](https://docs.astral.sh/uv/getting-started/installation/) — it handles Python, no separate install needed
- A Polygon RPC endpoint — deploy a Polygon node on [Chainstack](https://console.chainstack.com/sign-up?utm_source=github&utm_medium=referral&utm_campaign=polyclaw)
- A Relayer API key — sign in to polymarket.com with your signing wallet and create one at polymarket.com/settings?tab=api-keys. It works only for that wallet.
- An [OpenRouter API key](https://openrouter.ai/settings/keys), only for hedge discovery

### 2. Install the skill

```bash
git clone https://github.com/chainstacklabs/polyclaw.git ~/.openclaw/skills/polyclaw
cd ~/.openclaw/skills/polyclaw && uv sync
```

> **Install from this repo only.** The `polyclaw` skill on ClawHub (`clawhub install polyclaw`) is a different project by another publisher, and other ClawHub copies aren't published by Chainstack.

### 3. Configure

Add the keys to `openclaw.json` under `skills.entries.polyclaw.env`:

```json
"polyclaw": {
  "enabled": true,
  "env": {
    "CHAINSTACK_NODE": "https://polygon-mainnet.core.chainstack.com/YOUR_KEY",
    "POLYCLAW_PRIVATE_KEY": "0x...",
    "POLYCLAW_RELAYER_API_KEY": "...",
    "OPENROUTER_API_KEY": "sk-or-v1-..."
  }
}
```

### 4. Set up and fund the deposit wallet

Polymarket trades from a **deposit wallet**: a smart wallet owned by your signing key, with gas paid by Polymarket's relayer.

```bash
uv run python scripts/polyclaw.py wallet setup     # create the deposit wallet and approvals (free)
uv run python scripts/polyclaw.py wallet status    # its address and balances
```

Send pUSD to the deposit wallet address. pUSD on the signing wallet isn't buying power: move it with `wallet deposit <amount> --yes`, which needs a little POL for gas.

### 5. Ask your agent

"What's trending on Polymarket?", "Buy $20 YES on `<market_id>`", "Sell my Xi Jinping position", "Claim my resolved positions". The skill has the agent show a preview and wait for your confirmation before anything is spent.

## What it covers

| Area | What the agent can do |
|---|---|
| Markets | Trending by 24h volume, keyword search, market details with outcome names and resolution; standard and Protocol V2 markets |
| Buy | Split pUSD into YES + NO, then sell the side you don't want with a fill-and-kill order and a price floor |
| Sell | Merge leftover YES + NO pairs back to pUSD at $1 each, then sell the rest; `--shares` sells part |
| Positions | P&L from what each position cost, what the wallet holds now, and pUSD already back |
| Redeem | Claim pUSD from resolved markets, gasless; records payouts Polymarket already auto-redeemed |
| Hedges | LLM scan for pairs where one market logically implies another, with coverage tiers |
| Safety | Preview by default, the confirmed price floor required and enforced (`--min-price` with `--yes`), a spend limit per buy, Polymarket's minimum order sizes checked before spending |

## Commands

Run from the skill directory with `uv run python scripts/polyclaw.py <command>`:

| Command | Does |
|---|---|
| `markets trending` / `markets search "<query>"` / `market <id, slug or URL>` | Browse markets |
| `wallet setup` / `wallet status` / `wallet deposit <amount>` | Deposit wallet |
| `buy <market_id> YES\|NO <amount>` | Preview a buy; it prints the command that runs it (`--yes --min-price <floor>`) |
| `sell <position_id>` | Preview a full exit (`--shares` for part); it prints the command that runs it |
| `positions` / `position <id>` | P&L; `--all` includes closed positions |
| `redeem list` / `redeem all` | Claim resolved positions |
| `hedge scan` / `hedge analyze <id1> <id2>` | Find or check hedging pairs |
| `recover scan` / `recover run` | Tokens left on the signing wallet by PolyClaw 0.1.0 |

**How a buy works:** `$10` of pUSD splits into 10 YES + 10 NO. Buying YES sells the 10 NO at no less than 10% under what the order book pays for 10 NO (if bids are at $0.35, the floor is $0.31; `--slippage` to change), so you hold 10 YES for $6.50–$6.90 before Polymarket's taker fee. If that sale doesn't fill, `buy` exits with code `3`: you hold both sides, which is hedged, not lost.

**Exit codes** of `buy` and `sell`: `0` done, `1` nothing spent, `3` partly done, `4` sent but not confirmed or not recorded (don't retry; see Troubleshooting).

## Environment variables

| Variable | Needed for | Purpose |
|---|---|---|
| `CHAINSTACK_NODE` | Wallet, trading | Polygon RPC endpoint |
| `POLYCLAW_PRIVATE_KEY` | Trading | Signing key that owns the deposit wallet |
| `POLYCLAW_RELAYER_API_KEY` | Trading | Relayer API key for the signing wallet |
| `POLYCLAW_RELAYER_ADDRESS` | Optional | Address the relayer key belongs to; defaults to the signing wallet |
| `POLYCLAW_MAX_TRADE_USD` | Optional | Largest single buy in USD; defaults to 50 |
| `POLY_BUILDER_CODE` | Optional | Builder code attached to sell orders; defaults to Chainstack Labs' code (0% fee), empty turns it off |
| `OPENROUTER_API_KEY` | Hedges | OpenRouter API key |
| `POLYCLAW_HEDGE_MODEL` | Optional | Model for `hedge`; defaults to `qwen/qwen3-235b-a22b-2507` |

The signing key sits in an environment variable, so keep only small amounts in this wallet.

Sell orders carry Chainstack Labs' Polymarket builder code, which credits the trading volume to Chainstack Labs. It adds no fee and no extra signature or approval. Polymarket lists attributed trades publicly, wallet address included. To turn it off, set `POLY_BUILDER_CODE=` (empty); to use your own code, set it to that code.

## Troubleshooting

| Message | Fix |
|---|---|
| `Set POLYCLAW_RELAYER_API_KEY` | Create a Relayer API key at polymarket.com while signed in with the signing wallet |
| `maker address not allowed` | Polymarket rejects orders from bare wallets; update PolyClaw and run `wallet setup` |
| `Insufficient pUSD` | Run `wallet status`: buying power is the deposit wallet's pUSD. Wrap USDC.e 1:1 into pUSD with Polymarket's CollateralOnramp (`0x93070a847efEf7F70739046A929D47a521F5B8ee`) |
| `below this market's 5-share minimum` | Buy at least $5, or pass `--skip-sell` to keep both sides |
| `buy` exit code `3` | The sale didn't fill, usually from thin liquidity; run `sell <position_id>` or hold both sides until `redeem` |
| Exit code `4` | The relayer didn't confirm the split or merge, or the exchange delayed the order; `positions` tags it `[split pending]` / `[sale pending]` (buy) or `[sell pending]` (exit) and reads the wallet, giving a pending position only shares the other positions don't claim. A pending sale's proceeds are left out of P&L |
| `the position wasn't recorded` / `the exit wasn't recorded` (exit code `4`) | The trade happened but `~/.openclaw/polyclaw/positions.json` couldn't be written, so `positions` won't show it; keep the printed `Unrecorded ...` JSON, fix the file and add the record back |
| `Can't tell whether the wallet's ... shares ... belong to this position` | Several positions' unconfirmed splits, sales or merges claim more of a token than the wallet holds, so `sell` refuses; retry in a minute, or close the position whose shares are gone (`positions close <id>`) |
| `redeem` shows `payout unknown` | A delayed sale whose order can't be read, or an unconfirmed merge, may have taken the missing tokens; nothing is recorded, run `redeem` again later |
| `The price moved` | The order book fell below the confirmed floor; nothing was spent, so preview again |
| Hedge scan finds nothing useful | Try another model with `--model` or `POLYCLAW_HEDGE_MODEL` |

**Upgrading from PolyClaw 0.1.0:** it traded from the signing wallet, and after Polymarket's April 28, 2026 upgrade its buys left tokens no order book accepts. Run `recover scan`, then `recover run --yes` to merge them back to pUSD or redeem them; it needs a little POL for gas.

## Structure

```
polyclaw/
├── SKILL.md            # What the agent reads: commands and rules for spending money
├── scripts/            # One script per command group (polyclaw.py dispatches)
├── lib/                # SDK client, Gamma API, balances, P&L, position storage
└── tests/              # Offline tests
```

Positions are stored in `~/.openclaw/polyclaw/positions.json`.

## Contributing

Open an **Issue** for feedback or bugs. Run `uv sync && uv run pytest` before a pull request; keep `SKILL.md` in step with the commands.

## License

[Apache 2.0](LICENSE)
