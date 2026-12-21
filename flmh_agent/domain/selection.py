from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import re
from typing import Any


def binding_issue(product: Any, slots: Mapping[str, Any]) -> str | None:
    if not isinstance(product, Mapping) or product.get("id") != slots["product_id"]:
        return "指定商品不存在或编号不符"
    if not slots.get("region") or product.get("region") != slots["region"]:
        return "商品不属于指定市场"
    if product.get("offShelf") is not False:
        return "商品已下架或在售状态未知"
    currency = product.get("currency")
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        return "商品币种未知"
    if slots.get("product_currency") and currency != slots["product_currency"]:
        return "商品币种与指定币种不符，无法直接比较"
    try:
        price = Decimal(str(product.get("price")))
    except InvalidOperation:
        return "商品单价未知"
    if not price.is_finite() or price < 0:
        return "商品单价无效"
    limit = slots.get("product_max_price")
    if limit is not None and price > Decimal(str(limit)):
        return "商品单价超过上限"
    if not isinstance(product.get("title"), str) or not product["title"].strip():
        return "商品标题缺失"
    return None
