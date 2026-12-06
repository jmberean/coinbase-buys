# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Coinbase Advanced Trade buyer: given a set of products and USD amounts, it buys all of them concurrently using **post-only (maker) limit orders only** — there is no taker fallback, by design. It has a CLI (`main.py`) and a small Tk Mac app (`app/buy_app.py`) that drives the CLI as a child process. It spends real money, so safety invariants (below) matter more than anything else.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements.txt

# All tests (offline, fake exchange, no network)
.venv/bin/python -m unittest discover -s tests -t . -v
# One file / class / test
.venv/bin/python -m unittest tests.test_engine -v
.venv/bin/python -m unittest tests.test_engine.DuplicateSafetyTests -v
.venv/bin/python -m unittest tests.test_engine.EngineTests.<test_name> -v

# Run
.venv/bin/python main.py --portfolio my-order.yaml --dry-run   # or --live
.venv/bin/python main.py --balance        # one JSON line: usd_available + maker_fee_rate
app/build_mac_app.sh                      # installs ~/Applications/Crypto Buys.app
```

- `--dry-run` / `--live` override `safety.dry_run` in `config/config.yaml`. Default to `--dry-run` when running anything yourself; never run `--live` unless the user explicitly asks.
- Dependencies: edit `requirements.in`, then regenerate the hash-pinned lock: `.venv/bin/pip-compile --generate-hashes --strip-extras -o requirements.txt requirements.in`.
- No linter/formatter is configured.
- The Mac app runs `main.py` from this repo with `.venv`, so code changes apply without rebuilding the app. Launcher errors go to `~/Library/Logs/CryptoBuys.log`.

## Architecture

Flow in `main.py`: load config → acquire `.bot.lock` (one buy at a time; held until the process exits) → build `CoinbaseExchange` → wrap in `SimulatedExchange` for dry runs → `ProductCatalog` loads live specs (falls back to `data/coinbase_product_specs.json`) → fail-closed health checks (USD balance incl. maker fee, products tradeable) → `MarketDataProvider` WebSocket → `TradingEngine.execute_trade` per product in a thread pool → summary → `finally`: cancel every open order from this run, stop WebSocket.

- **`core/exchange.py`** is the *only* module that touches the Coinbase REST SDK. It converts SDK responses into project types (`OrderSnapshot`, `PlaceResult`, `ProductSpec`) and raises `ExchangeError` with secrets already redacted. `Exchange` is a `Protocol`; `SimulatedExchange` passes reads to the real exchange and fakes writes. New Coinbase calls belong here, behind the protocol.
- **`core/market_data.py`**: WebSocket `level2` (order books), `user` (our order fills), `heartbeats`; a watchdog reconnects on staleness or sequence gaps. `OrderStore` merges WS and REST order state monotonically as *cumulative* fills.
- **`core/order_manager.py`**: `OrderClient` (placement with ambiguity handling) and the per-product `BuyJob` loop inside `TradingEngine`. Pricing comes from `strategies/limit_price.py` (always strictly below best ask, on the price increment).
- **`config/settings.py`** loads `config/config.yaml` + a portfolio YAML (either `portfolio:` fractions + `total_investment`, or exact `amounts:`) + credentials into dataclasses in `models/types.py`. The API key name comes from `.env`; the secret from `.env` if present, else the macOS Keychain (`utils/keychain.py`, item `coinbase-buys`, written via `security -i` on stdin so it never appears in argv). `main.py --move-secret-to-keychain` migrates it. Tests must pass `read_keychain=` (or mock `utils.keychain`) so they never read the real Keychain.
- **`app/`**: `buy_app.py` (Tk UI) talks to the bot only via subprocess — `main.py --balance` (one JSON line: `usd_available` and `maker_fee_rate`, or `error`) for the available-USD display, and `main.py --portfolio <tmpfile> --dry-run|--live` for buys, parsing its log lines. Stop sends SIGINT so the bot's normal shutdown cancels orders. Pure order math (percent splits, $1.01-per-coin minimum) is in `app/order_math.py`.

## Safety invariants (do not weaken)

Documented at the top of `core/order_manager.py`; tests in `tests/test_engine.py` (`DuplicateSafetyTests`, `RejectionTests`) enforce them.

- Every order is post-only and good-til-date (`limit_order_gtd_buy`); the test fake asserts `post_only is True` and a future `end_time`. Orders expire `ORDER_EXPIRY_MARGIN` (60s) after their product's time limit, so an order orphaned by a crash or lost network can't fill later. Never place GTC orders.
- Fill accounting is per order and cumulative; a product's total is the sum of each order's latest cumulative fill, so fills are never double-counted.
- After a cancel, the order's final fill is confirmed via REST before sizing the next order (fills racing a cancel are never lost).
- Every order's `client_order_id` carries the run prefix. If a placement gets no answer, the order is looked up by that id; if it isn't listed (the list can lag), the identical request is re-sent with the same id — Coinbase returns the existing order for a known `client_order_id` instead of creating a second. A job moves on to a new id only after a clear answer; otherwise the result is `outcome_unknown` and the job stops. Never risk a duplicate order. Shutdown cancels all open orders with the run prefix.
- A resting order is only repriced when outbid (keeps queue position).
- Health checks fail closed: a check that cannot complete aborts the run.
- Secrets are registered with `register_secret` and redacted from logs/errors via `sanitize_error_message`.
- The API key is View + Trade only (never Transfer) and belongs to the user's main (Default) portfolio, where bank deposits land, so no USD is moved between portfolios. Never add code that moves, deposits or withdraws funds: it would need a Transfer key, and a leaked Transfer key can send crypto out of the account.
- That portfolio also holds the user's own coins and manually placed orders. Never cancel or touch an order unless its `client_order_id` carries this run's prefix.
- The key is IP-allowlisted to the user's IPv4 address. Scripts that call Coinbase must call `utils.network.force_ipv4()` first, as `main.py` does; without it you get a 401.

## Tests

`tests/fakes.py` provides `FakeRestClient`, shaped like the SDK's responses. Tests never hit the network; `tests/test_main.py` runs `main()` end to end against the fake with the WebSocket start patched out.

## Local state (git-ignored)

`.env` (credentials, should be `chmod 600`), `.last_order.json` (Mac app's last order), `.bot.lock` (run lock), `logs/`.
