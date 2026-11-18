#!/usr/bin/env python3
"""
Coinbase Advanced post-only portfolio buyer.

- Buys every product in config/portfolio.yaml concurrently
- Every order is post-only (maker fees only)
- Live level2 order books + user-channel fill detection over WebSocket
- Cancels every open order from this run on exit (including Ctrl+C)
"""

import logging
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from coinbase.rest import RESTClient

from config.settings import ConfigurationError, load_all_config
from core.market_data import MarketDataProvider
from core.order_manager import TradingEngine
from core.precision import ProductCatalog
from models.types import PortfolioConfig, TradeResult, TradingSummary
from utils.logging import setup_logger
from utils.validators import register_secret, sanitize_error_message

PRODUCT_SPECS_FALLBACK = Path("data/coinbase_product_specs.json")

logger = logging.getLogger('bot')
stop_event = threading.Event()


def _handle_signal(signum, frame):
    # Only flag shutdown here; cleanup runs on the main thread in `finally`.
    if not stop_event.is_set():
        logger.info("⏹️ Shutdown signal received; cancelling open orders and stopping...")
    stop_event.set()


def get_usd_available(rest_client: RESTClient) -> Decimal:
    """Sum available USD across all paginated accounts. Raises on failure."""
    total = Decimal('0')
    found = False
    cursor = None
    while True:
        resp = rest_client.get_accounts(limit=250, cursor=cursor)
        for account in getattr(resp, 'accounts', None) or []:
            if getattr(account, 'currency', None) == 'USD':
                bal = account.available_balance
                value = bal['value'] if isinstance(bal, dict) else bal.value
                total += Decimal(str(value))
                found = True
        cursor = getattr(resp, 'cursor', None)
        if not getattr(resp, 'has_next', False) or not cursor:
            break
    if not found:
        raise RuntimeError("No USD account found")
    return total


def perform_health_checks(rest_client: RESTClient, portfolio: PortfolioConfig, catalog: ProductCatalog) -> bool:
    """Fail-closed pre-flight checks: any check that cannot complete aborts."""
    logger.info("🏥 Performing health checks...")

    try:
        usd = get_usd_available(rest_client)
    except Exception as e:
        logger.error(f"❌ Could not verify USD balance: {sanitize_error_message(e)}")
        return False
    if usd < portfolio.total_investment:
        logger.error(f"❌ Insufficient USD: ${usd:.2f} available, ${portfolio.total_investment:.2f} needed")
        return False
    logger.info(f"✅ USD balance ${usd:.2f} available")

    for product_id in portfolio.allocation:
        spec = catalog.get_product_spec(product_id)
        if not spec:
            logger.error(f"❌ No product spec for {product_id}")
            return False
        status = str(spec.get('status', '')).lower()
        if status and status != 'online':
            logger.error(f"❌ {product_id} is not online (status: {status})")
            return False
        if spec.get('trading_disabled') or spec.get('is_disabled') or spec.get('cancel_only'):
            logger.error(f"❌ {product_id} is not accepting new orders")
            return False

    logger.info(f"✅ All {len(portfolio.allocation)} products are tradeable")
    return True


def print_portfolio_summary(portfolio: PortfolioConfig) -> None:
    logger.info("=" * 60)
    logger.info("PORTFOLIO ALLOCATION")
    for product_id, pct in portfolio.allocation.items():
        logger.info(f"  {product_id}: ${portfolio.total_investment * pct:.2f} ({pct * 100:.1f}%)")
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


def main() -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        print("📋 Loading configuration...")
        config = load_all_config()
    except ConfigurationError as e:
        print(f"❌ Configuration error:\n{sanitize_error_message(e, 2000)}")
        return 1

    register_secret(config['api'].api_key)
    register_secret(config['api'].api_secret)

    lc = config['logging']
    setup_logger(Path(lc.log_directory), lc.level, lc.console_output, lc.max_log_files)
    for warning in config['env_warnings']:
        logger.warning(f"🔐 {warning}")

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

        catalog = ProductCatalog.load(rest_client, products, PRODUCT_SPECS_FALLBACK)

        if safety.enable_health_checks and not perform_health_checks(rest_client, portfolio, catalog):
            logger.error("❌ Health checks failed, aborting")
            return 1

        market_data = MarketDataProvider(
            rest_client, config['api'].api_key, config['api'].api_secret,
            products, config['websocket'],
        )
        market_data.start()
        market_data.wait_for_data(timeout=config['websocket'].connection_timeout)

        engine = TradingEngine(
            rest_client=rest_client,
            market_data=market_data,
            catalog=catalog,
            config=config['trading'],
            circuit_breaker_config=config['circuit_breaker'],
            stop_event=stop_event,
            dry_run=safety.dry_run,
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
                amount = portfolio.total_investment * portfolio.allocation[product_id]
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
