# Coinbase WebSocket Trading Bot (Refactored)

A sophisticated, real-time cryptocurrency trading bot for Coinbase Advanced that combines WebSocket market data with intelligent order placement strategies. **Fully refactored** with modular architecture, comprehensive bug fixes, and enhanced safety features.

## 🎯 Version 2.0 - Refactored Release

This is a completely refactored version with:
- ✅ **33 bugs fixed** from comprehensive code review
- ✅ **Modular architecture** - 13 files instead of 1 monolithic file
- ✅ **External configuration** - No code changes needed for portfolio adjustments
- ✅ **Enhanced safety** - Dry-run mode, health checks, graceful shutdown
- ✅ **Better testing** - Type hints, validation, structured logging
- ✅ **Improved maintainability** - Each file has single responsibility



---

## 🚀 Features

### Core Trading Features
- **Concurrent Buys**: Every product in the portfolio is bought at the same time
- **Post-Only Orders Only**: Every order is a maker order (lower fees) - there is no taker fallback
- **Top-of-Book Pricing**: Orders are placed one tick below the ask (the most aggressive maker price)
- **Reprice Only When Outbid**: A resting order keeps its queue position; it is only cancelled and
  re-placed when someone posts a higher bid. Partial fills keep working instead of being cancelled
- **Live Order Books**: WebSocket `level2` channel keeps an accurate best bid/ask at all times
- **Instant Fill Detection**: WebSocket `user` channel reports fills as they happen (REST polling is
  only a fallback)
- **Exact Fill Accounting**: Fills are tracked per order as cumulative totals, so a fill can never be
  counted twice, and fills that race a cancel are confirmed before the next order is sized
- **Live Product Specs**: Increments and min/max sizes fetched from Coinbase at startup
  (`data/coinbase_product_specs.json` is only a fallback)
- **Portfolio Allocation**: Distribute investments across cryptocurrencies via YAML config

### Safety & Reliability
- **🆕 Dry-Run Mode**: Test without placing real orders
- **🆕 Health Checks**: Pre-flight validation (API connectivity, balances, product status)
- **🆕 Graceful Shutdown**: Ctrl+C cancels pending orders and closes connections properly
- **Orders Expire on Their Own**: Every order is good-til-date. Coinbase cancels it 60 seconds after
  its coin's time limit, so an order left open by a crash, a force-quit or a lost network can't
  fill hours later
- **No Duplicate Orders**: If an order request gets no answer, the bot looks the order up and, if
  it isn't listed yet, sends the identical request again. Coinbase never creates a second order for
  the same `client_order_id`, so this can't buy twice
- **Rate Limiting**: Built-in API call throttling
- **Error Recovery**: Robust error handling with automatic retries
- **Circuit Breakers**: Prevents infinite loops with configurable thresholds
- **Order Validation**: Validates minimums before placing orders
- **Comprehensive Logging**: Sanitized logs with auto-rotation

### New in v2.0
- **External Configuration**: Portfolio and settings in YAML files
- **Type Hints**: Full type coverage for better IDE support
- **WebSocket Reconnection**: Automatic reconnection with exponential backoff
- **Execution Summary**: Detailed trading summary after completion
- **Log Rotation**: Automatic cleanup (keeps last 30 logs by default)
- **Sensitive Data Sanitization**: API keys redacted from logs

---

## 📋 Prerequisites

- Python 3.10+
- Active Coinbase Advanced account with API access
- Sufficient USD balance (minimum $1 per asset)

---

## 🛠️ Installation

### 1. Clone or Download

```bash
git clone <your-repo-url>
cd coinbase-buys
```

### 2. Install Dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
```

`requirements.txt` is a lock file with exact versions and hashes for every package, generated
from `requirements.in`:
- `coinbase-advanced-py` - Official Coinbase SDK
- `python-dotenv` - `.env` file loading
- `PyYAML` - Configuration file parsing

To upgrade, edit `requirements.in` and regenerate:

```bash
.venv/bin/pip install pip-tools
.venv/bin/pip-compile --generate-hashes --strip-extras -o requirements.txt requirements.in
```

### 3. Set Up API Credentials

Create `.env` file from template:

```bash
cp .env.example .env
```

Edit `.env` with your Coinbase API credentials:

```env
COINBASE_API_KEY=your_api_key_here
COINBASE_API_SECRET=your_api_secret_here
```

**Get API credentials:**
1. Log into [Coinbase Advanced](https://coinbase.com/advanced-trade)
2. Go to Settings → API
3. Create new API key with **View** and **Trade** permissions only - **never Transfer**: a leaked
   Transfer key could send your crypto out of the account
4. Choose the portfolio your bank deposits land in (usually **Default**), so no moving USD
   between portfolios is needed
5. **Restrict the key to your IP address (required).** The key can trade everything in its
   portfolio. It can't withdraw, but this makes a copied secret useless anywhere else
6. Copy the key name and secret to `.env` (a PEM secret can be on one line with `\n` escapes, in
   quotes), then `chmod 600 .env`
7. Move the secret into the macOS Keychain, so it can't leak through backups, cloud sync or a
   commit:
   ```bash
   .venv/bin/python main.py --move-secret-to-keychain
   ```
   It stores the secret, checks the copy reads back correctly, then removes it from `.env`. The
   bot uses `.env` if the secret is there, otherwise the Keychain (item `coinbase-buys`)

⚠️ **Important**: Never commit your `.env` file! It's already in `.gitignore`.

---

## 🖥️ Mac App (one-click buys)

A small window where you list coins and USD amounts and click one button.

```bash
app/build_mac_app.sh          # installs ~/Applications/Crypto Buys.app
```

Open **Crypto Buys** from Finder or Spotlight, then drag it to the Dock to keep it there.

- One row per coin (`BTC`, `ETH`, … - `-USD` is added for you)
- **Dollar amounts** mode: type a dollar amount per coin (min $1 each)
- **Percentages** mode: type one *Total to spend* and a % per coin; each row shows its dollar
  value, **Split evenly** fills equal shares, and percentages must total 100% (33.33 × 3 is fine).
  Switching modes converts what you typed
- **Available to buy** at the top shows the USD in the API key's portfolio (read live from
  Coinbase, minus room for your maker fee). **Use all** fills that in as the total; in percentage
  mode the total starts at it automatically. Orders larger than it are blocked
- **Test run** checkbox simulates everything with live prices but places no orders
- **Buy** asks for confirmation before spending real money, then shows a live log
- **Stop** cancels any open orders and exits cleanly
- Your last order is remembered (`.last_order.json`, git-ignored)

The app runs `main.py --portfolio <your order> --dry-run|--live` from this repo, so code changes
apply without rebuilding. Rebuild only if you move the repo. Launcher errors go to
`~/Library/Logs/CryptoBuys.log`.

You can do the same from the terminal with an exact-amounts file:

```yaml
# my-order.yaml
amounts:
  BTC-USD: 25
  ETH-USD: 10
```

```bash
.venv/bin/python main.py --portfolio my-order.yaml --dry-run   # or --live
.venv/bin/python main.py --balance                              # available USD + maker fee as JSON
```

---

## ⚙️ Configuration

### Portfolio Configuration

Edit `config/portfolio.yaml`:

```yaml
portfolio:
  # Adjust allocations to your preference (must sum to 1.0)
  SOL-USD: 1.00     # 100% in Solana (example)

  # Or diversify:
  # BTC-USD: 0.30    # 30% Bitcoin
  # ETH-USD: 0.30    # 30% Ethereum
  # SOL-USD: 0.20    # 20% Solana
  # XRP-USD: 0.20    # 20% Ripple

total_investment: 333.00
```

**Benefits of YAML configuration:**
- ✅ No code changes needed
- ✅ Easy to maintain multiple portfolios
- ✅ Automatic validation on load
- ✅ Comments preserved

### Trading Settings

Edit `config/config.yaml`:

```yaml
trading:
  max_chase_time: 300                  # Max seconds to work each product
  max_reprices: 50                     # Max cancel/re-place cycles (only when outbid)
  min_api_interval: 0.05               # Min spacing between private REST calls (shared)
  loop_interval: 0.1                   # How often each product re-checks the in-memory book
  min_reprice_interval: 1.0            # Min time an order rests before it may be repriced
  order_poll_interval: 2.0             # REST status poll if the WebSocket is quiet on an order
  completion_threshold_percentage: 99.0  # % of target that must fill to count as success
  max_concurrent_products: 10          # Products bought in parallel

circuit_breakers:
  max_post_only_failures: 20    # Consecutive post-only rejections before giving up
  max_order_failures: 5         # Consecutive other placement failures before giving up

websocket:
  connection_timeout: 15        # Wait for initial order books at startup
  data_freshness_timeout: 5     # Max age of book data before REST fallback
  stale_reconnect_timeout: 15   # Reconnect if no message (incl. heartbeats) for this long

logging:
  level: INFO                   # DEBUG, INFO, WARNING, ERROR, CRITICAL
  log_directory: logs           # Log file location (created 0700, files 0600)
  console_output: true          # Print to console
  max_log_files: 30             # Keep last N log files (0 = unlimited)

safety:
  dry_run: false                # 🧪 Set true to test without real orders!
  allocation_tolerance: 0.01    # Portfolio must sum to 1.0 within this tolerance
  enable_health_checks: true    # Pre-flight checks; any check that can't complete aborts
```

> **Small orders:** Coinbase rejects orders under the product's `quote_min_size` (usually $1).
> With post-only orders, if a partial fill leaves less than that remaining, the rest cannot be
> bought and the product stops short of 100%. Larger per-product amounts avoid this.

---

## 🏃 Usage

### Basic Usage

```bash
python main.py
```

That's it! The bot will:
1. Load configuration from YAML files
2. Validate API credentials and portfolio
3. Run health checks (optional)
4. Start WebSocket connection
5. Execute trades according to portfolio
6. Print execution summary

### Dry-Run Mode (Recommended First)

Test without placing real orders:

1. Edit `config/config.yaml`:
   ```yaml
   safety:
     dry_run: true  # ← Enable this
   ```

2. Run:
   ```bash
   python main.py
   ```

3. Review logs to see what would happen
4. Disable `dry_run` when ready

### Example Output

```
🚀 COINBASE TRADING BOT - REFACTORED VERSION
============================================================
PORTFOLIO ALLOCATION
============================================================
SOL-USD: $333.00 (100.0%)
============================================================
TOTAL INVESTMENT: $333.00
============================================================

✅ REST client initialized
🏥 Performing health checks...
✅ API connectivity check passed
✅ USD balance check passed ($500.00 available)
✅ All 1 products are online
✅ All health checks passed

📏 Loading product specifications...
✅ Loaded specs for 11 products

📡 Initializing market data provider...
🔌 WebSocket thread started
⏳ Waiting for WebSocket market data...
✅ WebSocket ready! Got data for: ['SOL-USD']

🏁 Starting trade execution: 1 products
============================================================

[1/1] Processing SOL-USD...

⚡ Trading SOL-USD ($333.00)
📏 SOL-USD: price=2dp (inc: 0.01), size=8dp (inc: 0.00000001)
    ⚡ INITIAL #1: Bid=$175.65 | Ask=$175.66 | Limit=$175.65 (tight-spread)
    ✅ Order placed successfully
    ✅ Order filled! Size: 1.89531139
    ⚡ SOL-USD completed in 3.2s!

============================================================
EXECUTION SUMMARY
============================================================
Total trades: 1
✅ Successful: 1
❌ Failed: 0
⏱️ Total time: 5.8s
📊 Average time per successful trade: 5.8s

Detailed results:
  ✅ SOL-USD: $333.00 in 5.8s (1 attempts)
     Filled: 1.89531139 units
============================================================
💰 All orders used post-only (maker fees)
```

---

## 📁 Project Structure

```
coinbase-buys/
├── main.py                      # Entry point - run this!
│
├── config/                      # Configuration files
│   ├── portfolio.yaml          # Portfolio allocation (EDIT THIS)
│   └── config.yaml             # Trading settings (EDIT THIS)
│
├── core/                        # Core trading logic
│   ├── exchange.py             # Coinbase REST adapter + dry-run SimulatedExchange
│   ├── products.py             # Live product specs (typed, Decimal)
│   ├── market_data.py          # WebSocket order books, order updates, watchdog
│   └── order_manager.py        # BuyJob (per-product buy loop), order client, engine
│
├── app/                         # Mac app: buy_app.py (Tk UI), build_mac_app.sh, icon
│
├── strategies/                  # Pricing strategies
│   └── limit_price.py          # Limit price calculation
│
├── utils/                       # Utility modules
│   ├── logging.py              # Logging setup & sanitization
│   └── validators.py           # Input validation functions
│
├── models/                      # Type definitions
│   └── types.py                # TypedDicts and dataclasses
│
├── tests/                       # Offline tests (fake exchange, no network)
│   ├── fakes.py                # Fake Coinbase REST client
│   └── test_*.py               # engine, exchange, market data, config, end-to-end
│
├── data/coinbase_product_specs.json # Fallback product specs
├── .env                        # API credentials (CREATE THIS)
├── .env.example               # API credentials template
├── requirements.in            # Direct dependencies
├── requirements.txt           # Hash-pinned lock file
├── README.md                  # This file
└── logs/                     # Log files (auto-created)
```

### What to Edit

**Frequently:**
- `config/portfolio.yaml` - Your investment allocation
- `config/config.yaml` - Trading behavior

**Rarely:**
- `.env` - Only when rotating API keys
- `coinbase_product_specs.json` - Only if Coinbase changes specs

**Never:**
- Files in `core/`, `utils/`, `models/`, `strategies/` - Core logic

---

## 🧪 Testing

### 0. Offline Tests

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

These run against a fake exchange (no network): the buy loop (partial fills, repricing, fills racing a
cancel, ambiguous placement, rejections, cleanup), WebSocket parsing, the exchange adapter, config
loading, secret redaction, and a full `main()` run.

### 1. Dry-Run Mode

Test without real orders:

```yaml
# config/config.yaml
safety:
  dry_run: true
```

```bash
python main.py
```

### 2. Small Amounts

Test with real orders using small amounts:

```yaml
# config/portfolio.yaml
total_investment: 10.00  # Just $10
```

### 3. Review Logs

```bash
# Watch live logs
tail -f logs/trading_bot_*.log

# Or view latest log
ls -t logs/ | head -1 | xargs -I {} cat logs/{}
```

---

## 🐛 Bug Fixes in v2.0

All bugs from comprehensive code review fixed:

### Critical Bugs Fixed
1. ✅ Precision calculation crash on zero decimals
2. ✅ WebSocket thread never terminates properly
3. ✅ Chase count logic error (counted initial order)
4. ✅ Race condition in order fill detection
5. ✅ Empty .env causes immediate crash

### Logic Errors Fixed
6. ✅ Post-only price adjustment insufficient
7. ✅ Order size validation never called
8. ✅ Final fill checks too quick
9. ✅ Insufficient funds not tracked
10. ✅ Portfolio allocation not validated

### Security Issues Fixed
11. ✅ API errors leak sensitive data
12. ✅ No input validation for configuration
13. ✅ Environment variables not validated

### Code Quality Improvements
14. ✅ Duplicate data (product specs)
15. ✅ Magic numbers replaced with config
16. ✅ Inconsistent error handling standardized
17. ✅ Type hints added throughout
18. ✅ Broad exception handling narrowed
19. ✅ WebSocket reconnection logic added
20. ✅ Logger configuration fixed
21. ✅ Decimal context configured
22. ✅ Log directory rotation added
23. ✅ Dry-run mode added
24. ✅ Graceful shutdown implemented

Plus 9 major improvements! See code review in original issue for details.

---

## 🔒 Security

### Best Practices
- ✅ Never commit `.env` file (already in `.gitignore`)
- ✅ API keys sanitized from logs automatically
- ✅ Use API keys with minimal permissions (View + Trade only)
- ✅ Rotate API keys periodically
- ✅ Keep only necessary USD in trading account
- ✅ Enable IP whitelisting on Coinbase if possible

### Sensitive Data Handling
- The exact API key and secret values are registered at startup and redacted from every log line,
  including tracebacks and SDK log output
- PEM private keys, JWTs, bearer tokens, CDP key names and `key=value` secrets are also redacted
- Log directory is created `0700` and log files `0600`
- Each run tags its orders with a `client_order_id` prefix; on exit (including Ctrl+C) only open
  orders with that prefix are cancelled, so orders you placed by hand are never touched

---

## 📊 Supported Cryptocurrencies

The bot includes precision settings for:

| Crypto | Pair | Size Precision | Price Precision |
|--------|------|----------------|-----------------|
| Bitcoin | BTC-USD | 8 decimals | 2 decimals |
| Ethereum | ETH-USD | 8 decimals | 2 decimals |
| Solana | SOL-USD | 8 decimals | 2 decimals |
| Ripple | XRP-USD | 6 decimals | 4 decimals |
| Chainlink | LINK-USD | 2 decimals | 3 decimals |
| Avalanche | AVAX-USD | 8 decimals | 2 decimals |
| Uniswap | UNI-USD | 6 decimals | 3 decimals |
| Quant | QNT-USD | 3 decimals | 2 decimals |
| Polkadot | DOT-USD | 8 decimals | 3 decimals |
| Cardano | ADA-USD | 8 decimals | 4 decimals |
| Dogecoin | DOGE-USD | 1 decimal | 5 decimals |

**Add new cryptocurrencies:** add the pair to `config/portfolio.yaml`. Specs are fetched live from
Coinbase at startup; `data/coinbase_product_specs.json` is only used if that lookup fails.

---

## ⚠️ Important Notes

### Risk Management
- Start with **dry-run mode** (`dry_run: true`)
- Test with **small amounts** ($10-20) first
- Monitor the first few runs closely
- Understand that crypto trading involves risk
- Only invest what you can afford to lose

### Minimum Requirements
- **Per asset**: $1 USD minimum (Coinbase requirement)
- **Total recommended**: $50+ for meaningful diversification
- **BTC/ETH**: Consider larger allocations due to high prices

### Market Conditions
- Works best in **liquid markets** with tight spreads
- In a fast-rising market a post-only buy may never fill before the time limit - by design there
  is no taker fallback
- Repricing only happens when outbid, and is capped by `max_reprices`

### API Limits
- One shared, thread-safe rate limiter for all private REST calls (default 0.05s spacing;
  Coinbase allows ~30 req/s)
- Fills and prices come from the WebSocket, so REST is mostly used only to place/cancel orders

---

## 🔧 Troubleshooting

### Configuration Errors

**"Portfolio config not found"**
```bash
# Make sure config files exist
ls config/
# Should show: portfolio.yaml config.yaml
```

**"API credentials validation failed"**
```bash
# Check .env file
cat .env
# Should have both: COINBASE_API_KEY and COINBASE_API_SECRET
```

**"Portfolio allocation sums to X, expected 1.0"**
```yaml
# In portfolio.yaml, ensure allocations sum to 1.0:
portfolio:
  BTC-USD: 0.50  # 50%
  ETH-USD: 0.50  # 50%
  # Total: 1.00 ✅
```

### Runtime Errors

**"Insufficient USD balance"**
- Check your Coinbase account has enough USD
- Reduce `total_investment` in `portfolio.yaml`

**"WebSocket timeout"**
- Check internet connection
- Bot will fall back to REST API automatically

**"Order validation failed"**
- Amount too small for asset (increase `total_investment`)
- Check logs for specific validation errors

### Getting Help

1. Enable debug logging:
   ```yaml
   # config/config.yaml
   logging:
     level: DEBUG
   ```

2. Check latest log:
   ```bash
   ls -t logs/ | head -1
   ```

3. Review the detailed logs for error messages

---

## 📈 Performance Tips

1. **Optimal Investment**: $100-500 total for good diversification
2. **Timing**: Run during high liquidity hours (US market hours)
3. **Portfolio**: Avoid too many small allocations (under $5 each)
4. **Network**: Stable, fast internet improves WebSocket performance
5. **Monitoring**: Check logs for first few runs

---

## 🤝 Contributing

Contributions welcome! When contributing:
- Maintain existing code style
- Add type hints to new code
- Update configuration schema if needed
- Test with dry-run mode first
- Update documentation

---

## 📄 License

This project is for educational and personal use. Use at your own risk.

---

## 📝 Changelog

### Unreleased
- Orders are good-til-date: Coinbase cancels any order still open 60s after its coin's time limit
- A placement that gets no answer is re-sent with the same `client_order_id` (Coinbase returns the
  existing order rather than creating a second), instead of a new order after a lookup that may lag
- Shutdown cleanup retries listing open orders and says clearly if it couldn't check
- API secret can live in the macOS Keychain (`main.py --move-secret-to-keychain`)

### v2.1.0 - Faster, accurate fills
- Fixed double/triple counting of partial fills (could report a 40% fill as success)
- Fills racing a cancel are confirmed before the next order is sized (no over-buying)
- Order size rounds down (never exceeds the remaining budget)
- Ambiguous placement errors check for the order before retrying (no orphaned duplicates);
  shutdown cancels every open order from the run
- All products bought concurrently
- `level2` order book + `user` channel fills + heartbeats; watchdog reconnects a dead feed
- Price one tick below the ask; reprice only when outbid; partial fills keep resting
- Live product specs; Decimal money throughout
- Fail-closed health checks with paginated balance lookup
- Stronger secret redaction, private log files, `.env` permission check, hash-pinned dependencies
- Offline test suite

### v2.0.0 - Refactored Release
- Complete refactor into modular architecture
- 33 bugs fixed from code review
- External YAML configuration
- Dry-run mode
- Health checks
- Graceful shutdown
- WebSocket reconnection
- Type hints throughout
- Log rotation
- Sensitive data sanitization
- Execution summary

### v1.0.0 - Original Release
- Single-file monolithic design
- Hardcoded configuration
- Basic trading functionality
- WebSocket market data
- Post-only orders

---

## 💡 Quick Start Checklist

- [ ] Install Python 3.10+
- [ ] Run `.venv/bin/pip install --require-hashes -r requirements.txt`
- [ ] Create `.env` with API credentials
- [ ] Edit `config/portfolio.yaml` with your allocation
- [ ] Review `config/config.yaml` settings
- [ ] Set `dry_run: true` in `config/config.yaml`
- [ ] Run `python main.py` (dry-run test)
- [ ] Review logs in `logs/` directory
- [ ] Set `dry_run: false` when ready
- [ ] Run `python main.py` (real trading)

---

**Ready to trade? Start with dry-run mode and small amounts!**

```bash
python main.py
```
