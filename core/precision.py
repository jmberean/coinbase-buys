"""
Product specifications and order precision.

Specs are fetched live from Coinbase at startup (authoritative increments and
min/max sizes). The bundled JSON file is only used as a fallback for products
the live lookup could not return.
"""

import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Optional

from coinbase.rest import RESTClient

from models.types import PrecisionData, ProductSpec
from utils.validators import sanitize_error_message

logger = logging.getLogger(__name__)

_SPEC_FIELDS = (
    'base_min_size', 'base_max_size', 'quote_min_size', 'quote_max_size',
    'base_increment', 'quote_increment', 'price_increment',
)


class ProductCatalog:
    """Holds product specs and derived precision data."""

    def __init__(self, specs: dict[str, ProductSpec]):
        self.product_specs = specs

    @classmethod
    def load(
        cls,
        rest_client: Optional[RESTClient],
        product_ids: list[str],
        fallback_path: Path,
    ) -> "ProductCatalog":
        specs: dict[str, ProductSpec] = {}

        if rest_client is not None:
            for product_id in product_ids:
                try:
                    p = rest_client.get_product(product_id)
                    spec = {'product_id': product_id, 'status': str(getattr(p, 'status', ''))}
                    for f in _SPEC_FIELDS:
                        spec[f] = str(getattr(p, f))
                    for flag in ('trading_disabled', 'is_disabled', 'cancel_only', 'limit_only'):
                        spec[flag] = bool(getattr(p, flag, False))
                    specs[product_id] = spec  # type: ignore[assignment]
                except Exception as e:
                    logger.warning(
                        f"⚠️ Live spec lookup failed for {product_id}: {sanitize_error_message(e)}"
                    )

        missing = [p for p in product_ids if p not in specs]
        if missing and fallback_path.exists():
            with open(fallback_path, 'r') as f:
                file_specs = json.load(f)
            for product_id in missing:
                if product_id in file_specs:
                    specs[product_id] = file_specs[product_id]
                    logger.warning(f"⚠️ Using bundled (possibly stale) specs for {product_id}")

        logger.info(f"✅ Loaded specs for {len(specs)}/{len(product_ids)} products")
        return cls(specs)

    def get_product_spec(self, product_id: str) -> Optional[ProductSpec]:
        return self.product_specs.get(product_id)

    def precision(self, product_id: str) -> PrecisionData:
        spec = self.product_specs.get(product_id)
        if not spec:
            raise ValueError(f"No product specification found for {product_id}")
        return {
            'price_increment': Decimal(spec['price_increment']),
            'size_increment': Decimal(spec['base_increment']),
        }
