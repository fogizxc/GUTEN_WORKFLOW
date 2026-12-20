#!/usr/bin/env python3
"""Dynamic pricing calculator for packaged ebooks based on config/pricing.json."""

import json
import math
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("config/pricing.json")


def load_pricing_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    if config_path.exists():
        return json.loads(config_path.read_text(encoding="utf-8"))
    return {
        "currency": "INR",
        "currency_symbol": "₹",
        "compare_at_markup_percent": 40,
        "round_to_ending": 9,
        "page_tiers": [
            {"max_pages": 100, "price": 49},
            {"max_pages": 250, "price": 99},
            {"max_pages": 500, "price": 149},
            {"max_pages": 999999, "price": 199},
        ],
        "niche_overrides": {},
    }


def _round_retail(value: float, ending: int | None) -> int:
    val = max(1, int(math.ceil(value)))
    if ending is None or not (0 <= ending <= 9):
        return val
    base = (val // 10) * 10 + ending
    return base if base >= val else base + 10


def calculate_pricing(
    metadata: dict,
    fixed_price: float | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> dict:
    cfg = load_pricing_config(config_path)
    currency = cfg.get("currency", "INR")
    symbol = cfg.get("currency_symbol", "₹")
    ending = cfg.get("round_to_ending", 9)
    markup_pct = float(cfg.get("compare_at_markup_percent", 40))

    pages = int(metadata.get("reading_stats", {}).get("estimated_pages") or 0)
    niche = (metadata.get("niche") or "general").lower()

    if fixed_price is not None and fixed_price > 0:
        price = round(float(fixed_price), 2)
        rule_used = "manual_override"
    else:
        niche_overrides = cfg.get("niche_overrides") or {}
        if niche in niche_overrides:
            price = float(niche_overrides[niche])
            rule_used = f"niche_override:{niche}"
        else:
            price = 49.0
            rule_used = "default"
            for tier in cfg.get("page_tiers", []):
                if pages <= int(tier.get("max_pages", 999999)):
                    price = float(tier["price"])
                    rule_used = f"page_tier:<={tier['max_pages']}"
                    break

    compare_at = float(_round_retail(price * (1.0 + markup_pct / 100.0), ending))
    if compare_at <= price:
        compare_at = float(_round_retail(price + 20, ending))
    discount_pct = round(((compare_at - price) / compare_at) * 100)

    return {
        "price": int(price) if float(price).is_integer() else price,
        "compare_at_price": int(compare_at) if float(compare_at).is_integer() else compare_at,
        "discount_percent": discount_pct,
        "currency": currency,
        "currency_symbol": symbol,
        "formatted_price": f"{symbol}{int(price) if float(price).is_integer() else f'{price:.2f}'}",
        "pricing_rule": rule_used,
    }
