"""Manual renewal marking, cycle state machine, and UI button state."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class CycleState(StrEnum):
    """Canonical lifecycle state for a subscription's current billing period."""

    NORMAL = "normal"
    SOON = "soon"
    URGENT = "urgent"
    PAID = "paid"


_STATE_META: dict[CycleState, dict[str, str]] = {
    CycleState.PAID: {
        "status_kind": "renewed",
        "status_label": "已付",
        "action_label": "已付",
        "action_aria_label": "已付，点击撤销",
        "action_title": "点击撤销本期续费",
        "progress_valuetext": "已付费，不再提醒",
        "action_intent": "unmark",
    },
    CycleState.URGENT: {
        "status_kind": "renewal_pending",
        "status_label": "今天到期",
        "action_label": "标记已付",
        "action_aria_label": "标记已付",
        "action_title": "标记后，本期不再提醒",
        "progress_valuetext": "今天到期",
        "action_intent": "mark",
    },
    CycleState.SOON: {
        "status_kind": "renewal_pending",
        "status_label": "即将到期",
        "action_label": "标记已付",
        "action_aria_label": "标记已付",
        "action_title": "标记后，本期不再提醒",
        "progress_valuetext": "即将到期",
        "action_intent": "mark",
    },
    CycleState.NORMAL: {
        "status_kind": "normal",
        "status_label": "正常",
        "action_label": "标记已付",
        "action_aria_label": "标记已付",
        "action_title": "标记后，本期不再提醒",
        "progress_valuetext": "正常账期",
        "action_intent": "mark",
    },
}


def cycle_key(subscription_id: str, payment_date: str, renewal_date: str) -> str:
    return f"{subscription_id}:{payment_date}:{renewal_date}"


def is_cycle_renewed(
    state: dict[str, Any], subscription_id: str, payment_date: str, renewal_date: str
) -> bool:
    return bool(state.get(cycle_key(subscription_id, payment_date, renewal_date)))


def resolve_cycle_state(days_left: int, cycle_renewed: bool, remind_before_days: int) -> CycleState:
    """Resolve the single authoritative state for the current billing period."""
    if cycle_renewed:
        return CycleState.PAID
    if days_left <= 0:
        return CycleState.URGENT
    if days_left <= remind_before_days:
        return CycleState.SOON
    return CycleState.NORMAL


def cycle_needs_reminder(state: CycleState) -> bool:
    """Return True when an unpaid cycle is inside the reminder window."""
    return state in {CycleState.SOON, CycleState.URGENT}


def cycle_counts_in_monthly_due(state: CycleState) -> bool:
    """Return True when the cycle still contributes to unpaid monthly totals."""
    return state is not CycleState.PAID


def visual_progress_percent(days_left: int, progress_percent: float) -> float:
    """Clamp progress bar display to 100% on the renewal day."""
    return 100 if days_left == 0 else progress_percent


def build_button_state(
    days_left: int, cycle_renewed: bool, remind_before_days: int
) -> dict[str, Any]:
    """Return the renewal status and available action for the current billing period."""
    state = resolve_cycle_state(days_left, cycle_renewed, remind_before_days)
    return {
        "cycle_state": state.value,
        **_STATE_META[state],
        "can_toggle": True,
    }


def build_toggle_response(days_left: int, renewed: bool, remind_before_days: int) -> dict[str, Any]:
    return build_button_state(days_left, renewed, remind_before_days) | {"renewed": renewed}
