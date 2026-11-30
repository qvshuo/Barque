"""Exchange-rate synchronization, caching and currency conversion."""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from sys import float_info
from zoneinfo import ZoneInfo

import httpx

from app.database import Database

logger = logging.getLogger(__name__)

DEFAULT_CURRENCIES: dict[str, str] = json.loads(
    Path(__file__).with_name("currencies.json").read_text(encoding="utf-8")
)

DEFAULT_CACHE = {
    "base": "CNY",
    "date": None,
    "updated_at": None,
    "rates": {"CNY": 1.0},
}


class RateStatus(StrEnum):
    """Availability status of a currency's CNY conversion rate."""

    BASE = "base"
    AVAILABLE = "available"
    UNSUPPORTED = "unsupported"
    PENDING = "pending"


def valid_rate(value) -> bool:
    return type(value) in (int, float) and 0 < value <= float_info.max


def resolve_rate_status(currency: str, rates_cache: dict | None = None) -> RateStatus:
    """Determine whether a currency is base CNY, available, pending sync, or unsupported."""
    code = currency.upper()
    if code == "CNY":
        return RateStatus.BASE
    if code not in DEFAULT_CURRENCIES:
        return RateStatus.UNSUPPORTED
    rate = (rates_cache or {}).get("rates", {}).get(code)
    return RateStatus.AVAILABLE if valid_rate(rate) else RateStatus.PENDING


def convert_to_cny(amount: float, currency: str, rates_cache: dict | None = None) -> float | None:
    """Convert an amount in the given currency to CNY using cached rates."""
    code = currency.upper()
    if code == "CNY":
        return round(amount, 2)
    rate = (rates_cache or {}).get("rates", {}).get(code)
    if not valid_rate(rate):
        logger.warning("Missing or invalid exchange rate for %s", code)
        return None
    converted = amount / rate
    return round(converted, 2) if math.isfinite(converted) else None


class ExchangeService:
    def __init__(self, database: Database, timezone: str) -> None:
        self.database = database
        self.timezone = timezone

    def load_rates(self) -> dict:
        cache = self.database.read_state("exchange_rates", DEFAULT_CACHE)
        cache.setdefault("rates", {"CNY": 1.0})
        cache["rates"].setdefault("CNY", 1.0)
        return cache

    def sync_once_per_day(self, today: date, required_currencies: set[str] | None = None) -> dict:
        cache = self.load_rates()
        required = {c.upper() for c in required_currencies or set()} & set(DEFAULT_CURRENCIES)
        required.add("CNY")
        rates = cache.get("rates", {})
        if cache.get("date") == today.isoformat() and all(
            c == "CNY" or valid_rate(rates.get(c)) for c in required
        ):
            return cache

        targets = sorted(c for c in required if c != "CNY")
        now_iso = datetime.now(ZoneInfo(self.timezone)).isoformat(timespec="seconds")
        if not targets:
            cache = {
                "base": "CNY",
                "date": today.isoformat(),
                "updated_at": now_iso,
                "rates": {"CNY": 1.0},
            }
            self.database.write_state("exchange_rates", cache)
            return cache

        try:
            response = httpx.get(
                "https://api.frankfurter.dev/v1/latest",
                params={"from": "CNY", "to": ",".join(targets)},
                follow_redirects=True,
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            fetched = payload.get("rates") if isinstance(payload, dict) else None
            if not isinstance(fetched, dict) or not all(
                valid_rate(fetched.get(c)) for c in targets
            ):
                raise ValueError("Frankfurter response contains missing or invalid rates")
            cache = {
                "base": "CNY",
                "date": today.isoformat(),
                "updated_at": now_iso,
                "rates": {c: float(fetched[c]) for c in targets} | {"CNY": 1.0},
            }
            self.database.write_state("exchange_rates", cache)
            logger.info("Exchange rates synced for %s", today.isoformat())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Exchange rate sync failed: %s", exc)
        return cache

    def amount_to_cny(
        self, amount: float, currency: str, rates_cache: dict | None = None
    ) -> float | None:
        cache = rates_cache if rates_cache is not None else self.load_rates()
        return convert_to_cny(amount, currency, cache)
