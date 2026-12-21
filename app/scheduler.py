"""Background subscription checks; configuration changes wake the scheduler."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from app.bark import send_bark_notification
from app.database import Database
from app.exchange import ExchangeService
from app.subscriptions import (
    CycleState,
    build_dashboard,
    collect_active_cycle_keys,
    cycle_key,
    cycle_needs_reminder,
    is_cycle_renewed,
)

logger = logging.getLogger(__name__)
CHECK_INTERVAL_SECONDS = 300


def today_in_timezone(timezone_name: str) -> date:
    return local_now(timezone_name).date()


def local_now(timezone_name: str) -> datetime:
    return datetime.now(ZoneInfo(timezone_name))


class Scheduler:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.last_check_at: str | None = None
        self._check_seq = 0

    @property
    def check_state(self) -> tuple[int, str]:
        return self._check_seq, self.last_check_at or ""

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, name="barque-scheduler", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()
        if self.thread:
            self.thread.join(timeout=20)

    def wake(self) -> None:
        self.wake_event.set()

    def run(self) -> None:
        while not self.stop_event.is_set():
            self.wake_event.clear()
            interval = CHECK_INTERVAL_SECONDS
            try:
                config = self.database.get_config()
                dashboard = self.run_once(config)
                now = local_now(config.app.timezone)
                hour, minute = map(int, config.app.reminder_time.split(":"))
                target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if target <= now:
                    target += timedelta(days=1)
                interval = min(interval, max(1, (target - now).total_seconds()))
                if config.app.notify_url and now.strftime("%H:%M") >= config.app.reminder_time:
                    keys = {
                        cycle_key(
                            item["subscription_id"], item["payment_date"], item["renewal_date"]
                        )
                        for group in dashboard["category_groups"]
                        for item in group["subscription_items"]
                        if cycle_needs_reminder(CycleState(item["cycle_state"]))
                        and item["notify_enabled"]
                    }
                    retry_at = self.database.next_notification_retry_at(keys)
                    if retry_at is not None:
                        interval = min(interval, max(1, retry_at - time.time()))
            except Exception:
                logger.exception("Scheduler cycle failed")
            self.wake_event.wait(interval)

    def run_once(self, config=None) -> dict:
        config = config or self.database.get_config()
        now = local_now(config.app.timezone)
        today = now.date()
        exchange = ExchangeService(self.database, config.app.timezone)
        try:
            exchange.sync_once_per_day(today, {item.currency for item in config.subscriptions})
        except Exception:
            logger.exception("Exchange task failed")
        rates_cache = exchange.load_rates()
        self.last_check_at = now.isoformat(timespec="seconds")
        self._check_seq += 1
        dashboard = build_dashboard(
            config,
            rates_cache,
            today,
            self.last_check_at,
            self.database.load_renewals(),
        )
        self.database.cleanup_renewals(collect_active_cycle_keys(dashboard), config.subscriptions)
        if config.app.notify_url and now.strftime("%H:%M") >= config.app.reminder_time:
            try:
                self.send_due_notifications(config, dashboard)
            except Exception:
                logger.exception("Reminder task failed")
        return dashboard

    def get_dashboard(
        self,
        config=None,
        rates_cache: dict | None = None,
        renewals: dict[str, bool] | None = None,
    ) -> dict:
        if config is None:
            config, rates_cache, renewals, _ = self.database.get_dashboard_snapshot()
        else:
            if rates_cache is None:
                rates_cache = self.database.read_state("exchange_rates", {"rates": {"CNY": 1.0}})
            if renewals is None:
                renewals = self.database.load_renewals()
        return build_dashboard(
            config,
            rates_cache,
            today_in_timezone(config.app.timezone),
            self.last_check_at,
            renewals,
        )

    def _is_item_deliverable(self, latest, item: dict) -> bool:
        current = next(
            (sub for sub in latest.subscriptions if sub.id == item["subscription_id"]),
            None,
        )
        if current is None or not current.notify_enabled:
            return False
        # Do not send a stale snapshot after an edit changes its contents or billing anchor.
        if (
            any(
                getattr(current, key) != item[key]
                for key in (
                    "name",
                    "category",
                    "billing_cycle",
                    "billing_interval",
                    "payment_date",
                    "currency",
                )
            )
            or round(current.amount, 2) != item["amount"]
        ):
            return False
        return not is_cycle_renewed(
            self.database.load_renewals(),
            item["subscription_id"],
            item["payment_date"],
            item["renewal_date"],
        )

    def send_due_notifications(self, config, dashboard: dict) -> None:
        due_items = [
            item
            for group in dashboard["category_groups"]
            for item in group["subscription_items"]
            if cycle_needs_reminder(CycleState(item["cycle_state"]))
        ]
        if not due_items:
            return
        client: httpx.Client | None = None
        try:
            for item in due_items:
                if self.stop_event.is_set():
                    return
                latest = self.database.get_config()
                if latest.app != config.app:
                    return
                if not self._is_item_deliverable(latest, item):
                    continue
                dedupe_key = cycle_key(
                    item["subscription_id"], item["payment_date"], item["renewal_date"]
                )
                if not self.database.claim_notification(dedupe_key):
                    continue
                due_text = "今天到期" if item["days_left"] == 0 else f"剩余 {item['days_left']} 天"
                body = f"{item['name']} 将于 {item['renewal_date']} 续费，{due_text}，费用 {item['currency']} {item['amount']:.2f}"
                if item["currency"] != "CNY" and item["amount_cny"] is not None:
                    body += f"（约 ¥{item['amount_cny']:.2f}）"
                if client is None:
                    client = httpx.Client(timeout=10)
                try:
                    success = send_bark_notification(
                        config.app.notify_url, "订阅续费提醒", body, client=client
                    )
                except Exception:
                    logger.exception("Notification delivery failed")
                    success = False
                self.database.finish_notification(dedupe_key, success)
        finally:
            if client is not None:
                client.close()
