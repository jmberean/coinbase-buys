"""
Product specifications.

Specs are fetched live from Coinbase at startup (authoritative increments and
min/max sizes). The bundled JSON file is only used as a fallback for products
the live lookup could not return.
"""

import json
import logging
from pathlib import Path
from typing import Optional

from coinbase.rest import RESTClient

from models.types import ProductSpec
from utils.validators import sanitize_error_message

logger = logging.getLogger(__name__)


class ProductCatalog:
    """Product specs keyed by product ID."""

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
                    specs[product_id] = ProductSpec.parse(product_id, rest_client.get_product(product_id))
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
                    specs[product_id] = ProductSpec.parse(product_id, file_specs[product_id])
                    logger.warning(f"⚠️ Using bundled (possibly stale) specs for {product_id}")

        logger.info(f"✅ Loaded specs for {len(specs)}/{len(product_ids)} products")
        return cls(specs)

    def get_product_spec(self, product_id: str) -> Optional[ProductSpec]:
        return self.product_specs.get(product_id)
