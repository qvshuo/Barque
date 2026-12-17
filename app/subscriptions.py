"""Subscription billing cycles, renewal state machine, and dashboard aggregation."""

from __future__ import annotations

import calendar
from collections.abc import Callable
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from app.config import Config, SubscriptionConfig
from app.exchange import convert_to_cny, resolve_rate_status

YEARLY_MULTIPLIERS = {"week": 52, "month": 12, "quarter": 4, "year": 1}
CYCLE_MONTHS = {"month": 1, "quarter": 3, "year": 12}


class CycleState(StrEnum):
    """Canonical lifecycle state for a subscription's current billing period."""

    NORMAL = "normal"
    SOON = "soon"
    URGENT = "urgent"
    PAID = "paid"


_CYCLE_VALUETEXT = {
    CycleState.PAID: "已付费，不再提醒",
    CycleState.URGENT: "今天到期",
    CycleState.SOON: "即将到期",
    CycleState.NORMAL: "正常账期",
}


def cycle_key(subscription_id: str, payment_date: str, renewal_date: str) -> str:
    return f"{subscription_id}:{payment_date}:{renewal_date}"


def is_cycle_renewed(
    state: dict[str, Any], subscription_id: str, payment_date: str, renewal_date: str
) -> bool:
    return bool(state.get(cycle_key(subscription_id, payment_date, renewal_date)))


def resolve_cycle_state(days_left: int, cycle_renewed: bool, remind_before_days: int) -> CycleState:
    if cycle_renewed:
        return CycleState.PAID
    if days_left <= 0:
        return CycleState.URGENT
    if days_left <= remind_before_days:
        return CycleState.SOON
    return CycleState.NORMAL


def cycle_needs_reminder(state: CycleState) -> bool:
    return state in {CycleState.SOON, CycleState.URGENT}


def cycle_counts_in_monthly_due(state: CycleState) -> bool:
    return state is not CycleState.PAID


def visual_progress_percent(days_left: int, progress_percent: float) -> float:
    return 100 if days_left == 0 else progress_percent


def _button_state_for(state: CycleState) -> dict[str, Any]:
    paid = state is CycleState.PAID
    return {
        "cycle_state": state.value,
        "action_label": "已付" if paid else "标记已付",
        "action_aria_label": "已付，点击撤销" if paid else "标记已付",
        "action_title": "点击撤销本期续费" if paid else "标记后，本期不再提醒",
        "progress_valuetext": _CYCLE_VALUETEXT[state],
    }


def cycle_index(
    payment_date: date, billing_cycle: str, target: date, billing_interval: int = 1
) -> int:
    if target <= payment_date:
        return 0
    if billing_cycle == "week":
        return (target - payment_date).days // (7 * billing_interval)
    months = (target.year - payment_date.year) * 12 + target.month - payment_date.month
    return months // (CYCLE_MONTHS[billing_cycle] * billing_interval)


def add_cycles(
    payment_date: date, billing_cycle: str, cycle_count: int, billing_interval: int = 1
) -> date:
    if billing_cycle == "week":
        return payment_date + timedelta(days=cycle_count * 7 * billing_interval)
    total_months = (
        payment_date.year * 12
        + (payment_date.month - 1)
        + cycle_count * CYCLE_MONTHS[billing_cycle] * billing_interval
    )
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    return date(year, month, min(payment_date.day, calendar.monthrange(year, month)[1]))


def next_renewal_date(
    payment_date: date, billing_cycle: str, today: date, billing_interval: int = 1
) -> date:
    count = cycle_index(payment_date, billing_cycle, today, billing_interval)
    renewal = add_cycles(payment_date, billing_cycle, count, billing_interval)
    return (
        add_cycles(payment_date, billing_cycle, count + 1, billing_interval)
        if renewal < today
        else renewal
    )


def current_period_start(
    payment_date: date, billing_cycle: str, renewal_date: date, billing_interval: int = 1
) -> date:
    count = cycle_index(payment_date, billing_cycle, renewal_date, billing_interval)
    return add_cycles(payment_date, billing_cycle, max(0, count - 1), billing_interval)


def _period_metrics(
    payment_date: date, billing_cycle: str, today: date, billing_interval: int = 1
) -> tuple[date, date, int, float, float]:
    renewal_date = next_renewal_date(payment_date, billing_cycle, today, billing_interval)
    period_start = current_period_start(payment_date, billing_cycle, renewal_date, billing_interval)
    total_days = max((renewal_date - period_start).days, 1)
    progress_percent = round(max(0, min((today - period_start).days / total_days * 100, 100)), 2)
    days_left = (renewal_date - today).days
    return (
        renewal_date,
        period_start,
        days_left,
        progress_percent,
        visual_progress_percent(days_left, progress_percent),
    )


def _yearly_cny(
    amount_cny: float | None, billing_cycle: str, billing_interval: int = 1
) -> float | None:
    return (
        None
        if amount_cny is None
        else round(amount_cny * YEARLY_MULTIPLIERS[billing_cycle] / billing_interval, 2)
    )


def is_multi_year_period(billing_cycle: str, billing_interval: int = 1) -> bool:
    """Return True when a single billing period spans strictly more than one year."""
    return billing_interval > YEARLY_MULTIPLIERS[billing_cycle]


def build_subscription_item(
    subscription: SubscriptionConfig,
    remind_before_days: int,
    rates_cache: dict,
    amount_to_cny,
    today: date,
    renewed_cycles: dict | None = None,
) -> dict:
    payment_date = date.fromisoformat(subscription.payment_date)
    renewal_date, period_start, days_left, progress_percent, visual_progress = _period_metrics(
        payment_date, subscription.billing_cycle, today, subscription.billing_interval
    )
    payment_iso, renewal_iso = payment_date.isoformat(), renewal_date.isoformat()
    cycle_renewed = is_cycle_renewed(
        renewed_cycles or {}, subscription.id, payment_iso, renewal_iso
    )
    cycle_state = resolve_cycle_state(days_left, cycle_renewed, remind_before_days)
    amount_cny = amount_to_cny(subscription.amount, subscription.currency, rates_cache)
    return {
        "subscription_id": subscription.id,
        "name": subscription.name,
        "category": subscription.category,
        "billing_cycle": subscription.billing_cycle,
        "billing_interval": subscription.billing_interval,
        "is_multi_year": is_multi_year_period(
            subscription.billing_cycle, subscription.billing_interval
        ),
        "payment_date": payment_iso,
        "period_start": period_start.isoformat(),
        "renewal_date": renewal_iso,
        "days_left": days_left,
        "progress_percent": progress_percent,
        "visual_progress_percent": visual_progress,
        "cycle_state": cycle_state.value,
        "amount": round(subscription.amount, 2),
        "currency": subscription.currency,
        "amount_cny": amount_cny,
        "rate_status": resolve_rate_status(subscription.currency, rates_cache).value,
        "yearly_estimated_cny": _yearly_cny(
            amount_cny, subscription.billing_cycle, subscription.billing_interval
        ),
        "notify_enabled": subscription.notify_enabled,
        "button_state": _button_state_for(cycle_state),
    }


def _totals(items: list[dict], today_month: str) -> tuple[int, float, float]:
    expiring = sum(1 for i in items if cycle_needs_reminder(CycleState(i["cycle_state"])))
    monthly = sum(
        i["amount_cny"]
        for i in items
        if i["renewal_date"][:7] == today_month
        and i["amount_cny"] is not None
        and cycle_counts_in_monthly_due(CycleState(i["cycle_state"]))
    )
    yearly = sum(i["yearly_estimated_cny"] for i in items if i["yearly_estimated_cny"] is not None)
    return expiring, round(monthly, 2), round(yearly, 2)


def build_dashboard(
    config: Config,
    rates_cache: dict,
    amount_to_cny,
    today: date,
    last_check_at: str | None = None,
    renewed_cycles: dict | None = None,
) -> dict:
    renewed_cycles = renewed_cycles or {}
    items = [
        build_subscription_item(
            sub, config.app.remind_before_days, rates_cache, amount_to_cny, today, renewed_cycles
        )
        for sub in config.subscriptions
    ]
    expiring, monthly_due, yearly_est = _totals(items, today.isoformat()[:7])
    grouped: dict[str, list[dict]] = {}
    for item in items:
        grouped.setdefault(item["category"], []).append(item)
    category_groups = [
        {
            "category_name": name,
            "subscription_count": len(group_items),
            "yearly_estimated_cny": round(
                sum(i["yearly_estimated_cny"] or 0 for i in group_items), 2
            ),
            "subscription_items": group_items,
        }
        for name, group_items in grouped.items()
    ]
    return {
        "summary": {
            "total_subscription_count": len(items),
            "total_category_count": len(category_groups),
            "expiring_subscription_count": expiring,
            "remind_before_days": config.app.remind_before_days,
            "monthly_due_cny": monthly_due,
            "yearly_estimated_cny": yearly_est,
            "last_check_at": last_check_at,
            "exchange_rate_updated_at": rates_cache.get("updated_at"),
        },
        "category_groups": category_groups,
    }


def summarize_dashboard(
    config: Config,
    rates_cache: dict,
    today: date,
    renewed_cycles: dict | None = None,
    amount_to_cny=convert_to_cny,
) -> tuple[int, float, float]:
    """Compute lightweight summary totals without building full card payloads."""
    renewed = renewed_cycles or {}
    today_month = today.isoformat()[:7]
    remind_before_days = config.app.remind_before_days
    expiring = 0
    monthly = 0.0
    yearly = 0.0
    for sub in config.subscriptions:
        payment_date = date.fromisoformat(sub.payment_date)
        renewal_date = next_renewal_date(
            payment_date, sub.billing_cycle, today, sub.billing_interval
        )
        days_left = (renewal_date - today).days
        is_paid = is_cycle_renewed(
            renewed, sub.id, payment_date.isoformat(), renewal_date.isoformat()
        )
        state = resolve_cycle_state(days_left, is_paid, remind_before_days)
        if cycle_needs_reminder(state):
            expiring += 1
        amount_cny = amount_to_cny(sub.amount, sub.currency, rates_cache)
        if amount_cny is None:
            continue
        if renewal_date.isoformat()[:7] == today_month and cycle_counts_in_monthly_due(state):
            monthly += amount_cny
        yearly += _yearly_cny(amount_cny, sub.billing_cycle, sub.billing_interval) or 0.0
    return expiring, round(monthly, 2), round(yearly, 2)


def toggle_subscription_renewal(
    config: Config,
    rates_cache: dict,
    renewals: dict[str, Any],
    today: date,
    subscription_id: Any,
    payment_date: Any,
    renewal_date: Any,
    renewed: Any,
    persist_renewal: Callable[[str, bool], None] | None = None,
    amount_to_cny=convert_to_cny,
) -> dict[str, Any]:
    """Validate a billing period, persist its paid status, and return updated card/summary state."""
    if (
        not all(isinstance(v, str) and v for v in (subscription_id, payment_date, renewal_date))
        or type(renewed) is not bool
    ):
        raise ValueError("缺少有效的订阅、账期或续费状态")
    subscription = next((sub for sub in config.subscriptions if sub.id == subscription_id), None)
    if subscription is None:
        raise ValueError("该账期已失效，请刷新页面")
    anchor = date.fromisoformat(subscription.payment_date)
    expected_renewal, _, days_left, _, visual_progress = _period_metrics(
        anchor, subscription.billing_cycle, today, subscription.billing_interval
    )
    if anchor.isoformat() != payment_date or expected_renewal.isoformat() != renewal_date:
        raise ValueError("该账期已失效，请刷新页面")
    key = cycle_key(subscription_id, payment_date, renewal_date)
    if persist_renewal is not None:
        persist_renewal(key, renewed)
    updated_renewals = dict(renewals) | {key: renewed}
    expiring_count, monthly_due_cny, yearly_estimated_cny = summarize_dashboard(
        config, rates_cache, today, updated_renewals, amount_to_cny=amount_to_cny
    )
    state = resolve_cycle_state(days_left, renewed, config.app.remind_before_days)
    return _button_state_for(state) | {
        "renewed": renewed,
        "visual_progress_percent": visual_progress,
        "summary": {
            "total_subscription_count": len(config.subscriptions),
            "expiring_subscription_count": expiring_count,
            "monthly_due_cny": monthly_due_cny,
            "yearly_estimated_cny": yearly_estimated_cny,
        },
    }


def collect_active_cycle_keys(dashboard: dict) -> set[str]:
    return {
        cycle_key(item["subscription_id"], item["payment_date"], item["renewal_date"])
        for group in dashboard["category_groups"]
        for item in group["subscription_items"]
    }
