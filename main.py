#!/usr/bin/env python3
"""
Coinbase Advanced post-only portfolio buyer.

- Buys every product in config/portfolio.yaml concurrently
- Every order is post-only (maker fees only)
- Live level2 order books + user-channel fill detection over WebSocket
- Cancels every open order from this run on exit (including Ctrl+C)
"""

import argparse
import fcntl
import json
import logging
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from coinbase.rest import RESTClient

from config.settings import ConfigurationError, load_all_config, move_secret_to_keychain
from core.exchange import CoinbaseExchange, Exchange, SimulatedExchange
from core.market_data import MarketDataProvider
from core.order_manager import TradingEngine
from core.products import ProductCatalog
from models.types import PortfolioConfig, TradeResult, TradingSummary
from utils.logging import setup_logger, setup_stderr_logging
from utils.network import force_ipv4
from utils.validators import register_secret, sanitize_error_message

PRODUCT_SPECS_FALLBACK = Path("data/coinbase_product_specs.json")
RUN_LOCK = Path(".bot.lock")

logger = logging.getLogger('bot')
stop_event = threading.Event()


def _handle_signal(signum, frame):
    # Only flag shutdown here; cleanup runs on the main thread in `finally`.
    if not stop_event.is_set():
        logger.info("⏹️ Shutdown signal received; cancelling open orders and stopping...")
    stop_event.set()


def perform_health_checks(exchange: Exchange, portfolio: PortfolioConfig, catalog: ProductCatalog) -> bool:
    """Fail-closed pre-flight checks: any check that cannot complete aborts."""
    logger.info("🏥 Performing health checks...")

    try:
        usd = exchange.usd_available()
    except Exception as e:
        logger.error(f"❌ Could not verify USD balance: {sanitize_error_message(e)}")
        return False
    try:
        fee_rate = exchange.maker_fee_rate()
    except Exception as e:
        fee_rate = Decimal('0')
        logger.warning(f"⚠️ Could not read fee tier ({sanitize_error_message(e)}); checking balance without fees")
    # Coinbase charges the fee on top of the order value for buys
    needed = portfolio.total_investment * (1 + fee_rate)
    if usd < needed:
        fee_note = f" incl. {fee_rate * 100:.2f}% maker fee" if fee_rate else ""
        logger.error(f"❌ Insufficient USD: ${usd:.2f} available, ${needed:.2f} needed{fee_note}")
        return False
    logger.info(f"✅ USD balance ${usd:.2f} available (maker fee {fee_rate * 100:.2f}%)")

    for product_id in portfolio.allocation:
        spec = catalog.get_product_spec(product_id)
        if not spec:
            logger.error(f"❌ No product spec for {product_id}")
            return False
        if not spec.accepts_new_orders:
            logger.error(f"❌ {product_id} is not accepting new orders (status: {spec.status or 'unknown'})")
            return False

    logger.info(f"✅ All {len(portfolio.allocation)} products are tradeable")
    return True


def print_portfolio_summary(portfolio: PortfolioConfig) -> None:
    logger.info("=" * 60)
    logger.info("PORTFOLIO ALLOCATION")
    for product_id, amount in portfolio.amounts.items():
        pct = portfolio.allocation[product_id]
        logger.info(f"  {product_id}: ${amount:.2f} ({pct * 100:.1f}%)")
    logger.info(f"TOTAL INVESTMENT: ${portfolio.total_investment:.2f}")
    logger.info("=" * 60)


def print_execution_summary(summary: TradingSummary) -> None:
    logger.info("=" * 60)
    logger.info("EXECUTION SUMMARY")
    logger.info(f"Products: {summary.total_trades} | ✅ {summary.successful_trades} | ❌ {summary.failed_trades}")
    logger.info(f"⏱️ Wall-clock time: {summary.total_execution_time:.1f}s")
    for r in summary.results:
        status = "✅" if r.success else "❌"
        logger.info(
            f"  {status} {r.product_id}: ${r.filled_value:.2f} / ${r.quote_amount:.2f} "
            f"({r.completion_percentage:.1f}%), {r.filled_size} units, "
            f"{r.attempts} orders, {r.execution_time:.1f}s"
        )
        if r.error_message:
            logger.info(f"     {r.error_message}")
    logger.info("=" * 60)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Post-only Coinbase portfolio buyer")
    parser.add_argument("--portfolio", type=Path, default=Path("config/portfolio.yaml"),
                        help="portfolio YAML (fractions or exact 'amounts')")
    parser.add_argument("--balance", action="store_true",
                        help="print available USD and maker fee rate as JSON, then exit")
    parser.add_argument("--move-secret-to-keychain", action="store_true",
                        help="move COINBASE_API_SECRET from .env into the macOS Keychain, then exit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=None,
                      help="simulate orders (overrides config.yaml)")
    mode.add_argument("--live", dest="dry_run", action="store_false",
                      help="place real orders (overrides config.yaml)")
    return parser.parse_args(argv)


def print_balance(config: dict) -> int:
    """`--balance`: one JSON line on stdout for the Mac app. No log file is written."""
    setup_stderr_logging()
    if config['network'].force_ipv4:
        force_ipv4()
    rest_client = RESTClient(api_key=config['api'].api_key, api_secret=config['api'].api_secret, timeout=10)
    exchange = CoinbaseExchange(rest_client, config['trading'].min_api_interval)
    try:
        result = {"usd_available": str(exchange.usd_available())}
    except Exception as e:
        print(json.dumps({"error": sanitize_error_message(e, 200)}))
        return 1
    try:
        result["maker_fee_rate"] = str(exchange.maker_fee_rate())
    except Exception:
        result["maker_fee_rate"] = None
    print(json.dumps(result))
    return 0


def acquire_run_lock():
    """Only one buy at a time (e.g. two app windows, or app + terminal). Released on exit."""
    handle = open(RUN_LOCK, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def main(argv=None) -> int:
    args = parse_args(argv)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    if args.move_secret_to_keychain:
        try:
            print(f"🔐 {move_secret_to_keychain()}")
            return 0
        except ConfigurationError as e:
            print(f"❌ {sanitize_error_message(e, 500)}")
            return 1

    try:
        print("📋 Loading configuration...")
        config = load_all_config(portfolio_path=args.portfolio, dry_run=args.dry_run)
    except ConfigurationError as e:
        print(f"❌ Configuration error:\n{sanitize_error_message(e, 2000)}")
        return 1

    register_secret(config['api'].api_key)
    register_secret(config['api'].api_secret)
    if args.balance:
        return print_balance(config)

    run_lock = acquire_run_lock()
    if run_lock is None:
        print("❌ Another buy is already running - wait for it to finish (or stop it) first.")
        return 1

    lc = config['logging']
    setup_logger(Path(lc.log_directory), lc.level, lc.console_output, lc.max_log_files)
    for warning in config['env_warnings']:
        logger.warning(f"🔐 {warning}")

    if config['network'].force_ipv4:
        force_ipv4()
        logger.info("🌐 IPv4-only networking enabled (matches an IPv4 API key whitelist)")

    safety = config['safety']
    portfolio: PortfolioConfig = config['portfolio']
    products = list(portfolio.allocation)

    if safety.dry_run:
        logger.info("🧪 DRY RUN MODE - No real orders will be placed")
    print_portfolio_summary(portfolio)

    market_data = None
    engine = None
    try:
        rest_client = RESTClient(
            api_key=config['api'].api_key,
            api_secret=config['api'].api_secret,
            rate_limit_headers=True,
            timeout=10,
        )
        exchange: Exchange = CoinbaseExchange(rest_client, config['trading'].min_api_interval)
        if safety.dry_run:
            exchange = SimulatedExchange(exchange)

        catalog = ProductCatalog.load(exchange, products, PRODUCT_SPECS_FALLBACK)

        if safety.enable_health_checks and not perform_health_checks(exchange, portfolio, catalog):
            logger.error("❌ Health checks failed, aborting")
            return 1

        market_data = MarketDataProvider(
            exchange, config['api'].api_key, config['api'].api_secret,
            products, config['websocket'],
        )
        market_data.start()
        market_data.wait_for_data(timeout=config['websocket'].connection_timeout)

        engine = TradingEngine(
            exchange=exchange,
            market_data=market_data,
            catalog=catalog,
            config=config['trading'],
            circuit_breaker_config=config['circuit_breaker'],
            stop_event=stop_event,
        )
        logger.info(f"🏁 Buying {len(products)} products concurrently (run id {engine.run_prefix})")

        start = time.time()
        results: list[TradeResult] = []
        workers = min(config['trading'].max_concurrent_products, len(products))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="buy") as pool:
            futures = {}
            for product_id in products:
                spec = catalog.get_product_spec(product_id)
                if not spec:
                    logger.error(f"❌ No product spec for {product_id}, skipping")
                    continue
                amount = portfolio.amounts[product_id]
                futures[product_id] = pool.submit(engine.execute_trade, product_id, amount, spec)

            # Poll so the main thread stays responsive to Ctrl+C
            while any(not f.done() for f in futures.values()):
                time.sleep(0.2)

            for product_id, fut in futures.items():
                try:
                    results.append(fut.result())
                except Exception:
                    logger.exception(f"💥 {product_id} trade crashed")

        summary = TradingSummary(
            total_trades=len(results),
            successful_trades=sum(1 for r in results if r.success),
            failed_trades=sum(1 for r in results if not r.success),
            total_execution_time=time.time() - start,
            results=results,
        )
        print_execution_summary(summary)
        if safety.dry_run:
            logger.info("🧪 DRY RUN COMPLETE - No real orders were placed")

        return 0 if summary.failed_trades == 0 and not stop_event.is_set() else 2

    except Exception:
        logger.exception("💥 Unexpected error")
        return 1

    finally:
        stop_event.set()
        if engine:
            try:
                engine.cleanup_open_orders(products)
            except Exception:
                logger.exception("⚠️ Cleanup failed - check Coinbase for open orders")
        if market_data:
            market_data.stop()
        logger.info("TRADING BOT SESSION ENDED")


if __name__ == "__main__":
    sys.exit(main())
