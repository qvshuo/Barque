import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from app.config import AppConfig, Config, SubscriptionConfig, validate_subscription_id
from app.database import Database, NotificationStatus, SubscriptionConflictError
from app.exchange import ExchangeService, RateStatus, convert_to_cny, resolve_rate_status
from app.scheduler import Scheduler
from app.subscriptions import (
    CycleState,
    add_cycles,
    build_dashboard,
    build_subscription_item,
    current_period_start,
    cycle_counts_in_monthly_due,
    cycle_needs_reminder,
    is_multi_year_period,
    next_renewal_date,
    resolve_cycle_state,
    toggle_subscription_renewal,
)


def subscription(**values):
    return SubscriptionConfig(
        **{
            **dict(
                name="测试",
                category="软件",
                billing_cycle="month",
                payment_date="2024-01-31",
                amount=10,
                currency="CNY",
                id="a" * 32,
            ),
            **values,
        }
    )


class BillingTests(unittest.TestCase):
    def test_calendar_boundaries(self):
        cases = [
            ("2024-01-31", "month", "2024-02-01", "2024-02-29"),
            ("2024-01-31", "month", "2024-03-01", "2024-03-31"),
            ("2023-01-31", "month", "2023-02-28", "2023-02-28"),
            ("2024-02-29", "year", "2025-02-28", "2025-02-28"),
            ("2024-02-29", "year", "2028-02-28", "2028-02-29"),
            ("2000-02-29", "year", "2100-02-28", "2100-02-28"),
            ("2024-01-31", "quarter", "2024-05-01", "2024-07-31"),
            ("2024-12-30", "week", "2025-01-01", "2025-01-06"),
            ("2026-01-31", "month", "2025-12-01", "2026-01-31"),
            ("2024-01-31", "month", "2044-03-01", "2044-03-31"),
        ]
        for anchor, cycle, today, expected in cases:
            with self.subTest(anchor=anchor, cycle=cycle, today=today):
                self.assertEqual(
                    next_renewal_date(date.fromisoformat(anchor), cycle, date.fromisoformat(today)),
                    date.fromisoformat(expected),
                )

    def test_progress_and_reminder_edges(self):
        def convert(amount, currency, cache):
            return amount

        for today, days, state, progress in [
            ("2024-02-21", 8, "normal", 72.41),
            ("2024-02-22", 7, "soon", 75.86),
            ("2024-02-29", 0, "urgent", 100),
            ("2024-03-01", 30, "normal", 3.23),
        ]:
            with self.subTest(today=today):
                item = build_subscription_item(
                    subscription(),
                    7,
                    {},
                    date.fromisoformat(today),
                    amount_to_cny=convert,
                )
                self.assertEqual(
                    (item["days_left"], item["cycle_state"], item["progress_percent"]),
                    (days, state, progress),
                )
        item = build_subscription_item(
            subscription(payment_date="2025-01-31"),
            7,
            {},
            date(2024, 12, 31),
            amount_to_cny=convert,
        )
        self.assertEqual(item["progress_percent"], 0)

    def test_renewal_mark_is_independent_per_cycle(self):
        key = f"{'a' * 32}:2024-01-31:2024-02-29"

        def convert(*args):
            return None

        paid = build_subscription_item(
            subscription(currency="ZZZ"),
            7,
            {},
            date(2024, 2, 29),
            {key: True},
            amount_to_cny=convert,
        )
        next_item = build_subscription_item(
            subscription(),
            7,
            {},
            date(2024, 3, 1),
            {key: True},
            amount_to_cny=convert,
        )
        self.assertEqual(paid["cycle_state"], "paid")
        self.assertEqual(next_item["cycle_state"], "normal")
        self.assertIsNone(paid["amount_cny"])
        self.assertEqual(paid["renewal_date"], "2024-02-29")

    def test_zero_day_reminder_and_anchored_periods(self):
        def convert(amount, currency, cache):
            return amount

        for cycle in ("week", "month", "quarter", "year"):
            for count in (1, 2, 12, 48, 100):
                with self.subTest(cycle=cycle, count=count):
                    anchor = date(2000, 2, 29)
                    due = add_cycles(anchor, cycle, count)
                    self.assertEqual(next_renewal_date(anchor, cycle, due), due)
                    self.assertEqual(
                        current_period_start(anchor, cycle, due),
                        add_cycles(anchor, cycle, count - 1),
                    )
        before = build_subscription_item(
            subscription(), 0, {}, date(2024, 2, 28), amount_to_cny=convert
        )
        due = build_subscription_item(
            subscription(), 0, {}, date(2024, 2, 29), amount_to_cny=convert
        )
        self.assertEqual(before["cycle_state"], "normal")
        self.assertEqual(due["cycle_state"], "urgent")

    def test_cycle_state_machine_and_rate_status(self):
        self.assertEqual(resolve_cycle_state(10, False, 7), CycleState.NORMAL)
        self.assertEqual(resolve_cycle_state(7, False, 7), CycleState.SOON)
        self.assertEqual(resolve_cycle_state(0, False, 7), CycleState.URGENT)
        self.assertEqual(resolve_cycle_state(0, True, 7), CycleState.PAID)
        self.assertFalse(cycle_needs_reminder(CycleState.NORMAL))
        self.assertTrue(cycle_needs_reminder(CycleState.SOON))
        self.assertTrue(cycle_needs_reminder(CycleState.URGENT))
        self.assertFalse(cycle_needs_reminder(CycleState.PAID))
        self.assertTrue(cycle_counts_in_monthly_due(CycleState.URGENT))
        self.assertFalse(cycle_counts_in_monthly_due(CycleState.PAID))

        def convert(amount, currency, cache):
            return amount if currency == "CNY" else None

        due_today = build_subscription_item(
            subscription(payment_date="2024-02-29"),
            7,
            {},
            date(2024, 2, 29),
            amount_to_cny=convert,
        )
        self.assertEqual(due_today["cycle_state"], "urgent")
        self.assertEqual(due_today["progress_percent"], 0)
        self.assertEqual(due_today["visual_progress_percent"], 100)
        self.assertEqual(due_today["rate_status"], "base")

        unsupported = build_subscription_item(
            subscription(currency="ZZZ"), 7, {}, date(2024, 2, 20), amount_to_cny=convert
        )
        pending = build_subscription_item(
            subscription(currency="USD"),
            7,
            {"rates": {"CNY": 1.0}},
            date(2024, 2, 20),
            amount_to_cny=convert,
        )
        self.assertEqual(unsupported["rate_status"], "unsupported")
        self.assertEqual(pending["rate_status"], "pending")
        self.assertEqual(
            resolve_rate_status("USD", {"rates": {"CNY": 1.0, "USD": 0.14}}),
            RateStatus.AVAILABLE,
        )

    def test_multi_interval_calendar_boundaries_and_rollover(self):
        cases = [
            ("2024-01-01", "year", 3, "2025-01-01", "2024-01-01", "2027-01-01"),
            ("2024-01-01", "year", 3, "2027-01-01", "2024-01-01", "2027-01-01"),
            ("2024-01-01", "year", 3, "2027-01-02", "2027-01-01", "2030-01-01"),
            ("2024-02-29", "year", 4, "2025-02-28", "2024-02-29", "2028-02-29"),
            ("2024-02-29", "year", 3, "2025-03-01", "2024-02-29", "2027-02-28"),
            ("2024-01-31", "month", 6, "2024-03-01", "2024-01-31", "2024-07-31"),
            ("2024-01-31", "month", 6, "2024-08-01", "2024-07-31", "2025-01-31"),
            ("2024-01-31", "quarter", 2, "2024-05-01", "2024-01-31", "2024-07-31"),
            ("2024-12-30", "week", 2, "2025-01-01", "2024-12-30", "2025-01-13"),
        ]
        for anchor, cycle, interval, today, expected_start, expected_renewal in cases:
            with self.subTest(anchor=anchor, cycle=cycle, interval=interval, today=today):
                anchor_d = date.fromisoformat(anchor)
                expected_d = date.fromisoformat(expected_renewal)
                self.assertEqual(
                    next_renewal_date(anchor_d, cycle, date.fromisoformat(today), interval),
                    expected_d,
                )
                self.assertEqual(
                    current_period_start(anchor_d, cycle, expected_d, interval),
                    date.fromisoformat(expected_start),
                )
        for cycle, interval, expected in (
            ("year", 1, False),
            ("year", 2, True),
            ("quarter", 4, False),
            ("quarter", 5, True),
            ("month", 6, False),
            ("month", 12, False),
            ("month", 13, True),
            ("week", 52, False),
            ("week", 53, True),
        ):
            with self.subTest(cycle=cycle, interval=interval):
                self.assertEqual(is_multi_year_period(cycle, interval), expected)

    def test_multi_year_annualized_cost_and_final_expiry_reminder(self):
        sub = subscription(
            billing_cycle="year",
            billing_interval=3,
            payment_date="2024-01-01",
            amount=300,
        )
        cfg = Config(AppConfig(remind_before_days=7), [sub])

        def convert(amount, currency, cache):
            return float(amount)

        for anniversary in (date(2025, 1, 1), date(2026, 1, 1)):
            dash = build_dashboard(cfg, {}, anniversary, amount_to_cny=convert)
            item = dash["category_groups"][0]["subscription_items"][0]
            self.assertEqual(item["renewal_date"], "2027-01-01")
            self.assertEqual(item["cycle_state"], "normal")
            self.assertEqual(item["yearly_estimated_cny"], 100.0)
            self.assertEqual(dash["summary"]["expiring_subscription_count"], 0)
            self.assertEqual(dash["summary"]["monthly_due_cny"], 0.0)
            self.assertEqual(dash["summary"]["yearly_estimated_cny"], 100.0)

        soon_day = date(2026, 12, 26)
        soon_dash = build_dashboard(cfg, {}, soon_day, amount_to_cny=convert)
        self.assertEqual(
            soon_dash["category_groups"][0]["subscription_items"][0]["cycle_state"], "soon"
        )
        self.assertEqual(soon_dash["summary"]["expiring_subscription_count"], 1)
        self.assertEqual(soon_dash["summary"]["monthly_due_cny"], 0.0)
        self.assertEqual(soon_dash["summary"]["yearly_estimated_cny"], 100.0)

        toggled = toggle_subscription_renewal(
            cfg,
            {},
            {},
            soon_day,
            sub.id,
            "2024-01-01",
            "2027-01-01",
            True,
            amount_to_cny=convert,
        )
        self.assertEqual(toggled["cycle_state"], "paid")
        self.assertEqual(toggled["summary"]["expiring_subscription_count"], 0)
        self.assertEqual(toggled["summary"]["yearly_estimated_cny"], 100.0)

        due_day = date(2027, 1, 1)
        due_dash = build_dashboard(cfg, {}, due_day, amount_to_cny=convert)
        self.assertEqual(
            due_dash["category_groups"][0]["subscription_items"][0]["cycle_state"], "urgent"
        )
        self.assertEqual(due_dash["summary"]["monthly_due_cny"], 300.0)
        self.assertEqual(due_dash["summary"]["yearly_estimated_cny"], 100.0)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name))
        self.addCleanup(self.db.close)
        self.scheduler = Scheduler(self.db)

    def save(self, data):
        groups = self.db.get_subscription_groups()
        groups["categories"] = [{"name": data["category"], "subscriptions": [data]}]
        return self.db.save_subscription_groups(groups)

    def test_currency_format_decoupled_and_json_roundtrip(self):
        self.save(asdict(subscription(currency="zzz")))
        item = self.db.get_config().subscriptions[0]
        self.assertEqual(item.currency, "ZZZ")
        data = self.db.export_config()
        self.assertEqual(data["version"], 1)
        self.db.save_subscription_groups({**self.db.get_subscription_groups(), "categories": []})
        self.db.import_config(data)
        self.assertEqual(self.db.export_config(), data)
        reopened = Database(Path(self.temp.name))
        self.assertEqual(reopened.export_config(), data)
        groups = self.db.get_subscription_groups()
        groups["categories"][0]["subscriptions"][0]["currency"] = "ABC"
        self.db.save_subscription_groups(groups)
        with self.assertRaises(SubscriptionConflictError):
            self.db.save_subscription_groups(groups)
        with self.assertRaises(ValueError):
            self.save(asdict(subscription(currency="C1Y")))
        with self.assertRaises(ValueError):
            self.db.write_state("subscriptions", {})

    def test_notification_retry_and_pending_recovery(self):
        with patch("app.database.time.time", return_value=1000):
            self.assertTrue(self.db.claim_notification("cycle"))
            self.assertFalse(self.db.claim_notification("cycle"))
        with patch("app.database.time.time", return_value=1301):
            self.assertTrue(self.db.claim_notification("cycle"))
            self.db.finish_notification("cycle", False)
            self.assertFalse(self.db.claim_notification("cycle"))
        with patch("app.database.time.time", return_value=1362):
            self.assertTrue(self.db.claim_notification("cycle"))
            self.db.finish_notification("cycle", True)
        with patch("app.database.time.time", return_value=2000):
            self.assertFalse(self.db.claim_notification("cycle"))
            self.assertFalse(Database(Path(self.temp.name)).claim_notification("cycle"))
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM notification_attempts").fetchone()
            self.assertEqual(
                (row["status"], row["attempts"], row["retry_at"], row["error"]),
                (NotificationStatus.SUCCESS, 3, 0.0, None),
            )

    def test_concurrent_claim_only_one_sender(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            claimed = list(pool.map(lambda _: self.db.claim_notification("same-cycle"), range(8)))
        self.assertEqual(sum(claimed), 1)

    def test_subscription_ids_and_atomic_validation(self):
        valid = "0123456789abcdef" * 2
        self.assertEqual(validate_subscription_id(valid), valid)
        self.save(asdict(subscription(id=valid)))
        before = self.db.export_config()
        self.db.import_config(before)
        self.assertEqual(self.db.export_config(), before)
        for invalid_id in (
            "a" * 16,
            "a" * 31,
            "a" * 33,
            "A" * 32,
            "g" * 32,
            "a" * 32 + "\n",
            "",
            None,
            123,
        ):
            with self.subTest(subscription_id=invalid_id):
                with self.assertRaises(ValueError):
                    validate_subscription_id(invalid_id)
                invalid = {
                    **before,
                    "subscriptions": [
                        *before["subscriptions"],
                        {**before["subscriptions"][0], "id": invalid_id},
                    ],
                }
                with self.assertRaises(ValueError):
                    self.db.import_config(invalid)
                self.assertEqual(self.db.export_config(), before)
                groups = self.db.get_subscription_groups()
                groups["categories"][0]["subscriptions"][0]["id"] = invalid_id
                with self.assertRaises(ValueError):
                    self.db.save_subscription_groups(groups)
                self.assertEqual(self.db.export_config(), before)

    def test_legacy_interval_is_removed_from_database_and_backup(self):
        import json

        self.save(asdict(subscription()))
        backup = self.db.export_config()
        backup["settings"]["check_interval_seconds"] = 3600
        legacy_db_settings = {**backup["settings"], "site_title": "Custom"}
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE settings SET value=? WHERE id=1", (json.dumps(legacy_db_settings),)
            )
        reopened = Database(Path(self.temp.name))
        self.assertEqual(len(reopened.get_config().subscriptions), 1)
        self.assertNotIn("check_interval_seconds", reopened.export_config()["settings"])
        self.assertNotIn("site_title", reopened.export_config()["settings"])
        with reopened.connect() as connection:
            saved_settings = json.loads(
                connection.execute("SELECT value FROM settings").fetchone()[0]
            )
            self.assertNotIn("check_interval_seconds", saved_settings)
            self.assertNotIn("site_title", saved_settings)
        reopened.import_config(backup)
        self.assertNotIn("check_interval_seconds", reopened.export_config()["settings"])
        self.assertEqual(len(reopened.get_config().subscriptions), 1)

    @patch("app.scheduler.today_in_timezone", return_value=date(2024, 2, 22))
    @patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9))
    @patch("app.scheduler.send_bark_notification", return_value=True)
    @patch("app.exchange.httpx.get")
    def test_first_exchange_sync_is_used_by_reminder(self, get, send, now, today):
        get.return_value.json.return_value = {"rates": {"USD": 0.2}}
        self.save(asdict(subscription(currency="USD")))
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        self.scheduler.run_once()
        self.scheduler.run_once()
        self.assertIn("¥50.00", send.call_args.args[2])
        send.assert_called_once()
        get.assert_called_once()

    @patch("app.scheduler.today_in_timezone", return_value=date(2024, 2, 22))
    @patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9))
    @patch("app.scheduler.send_bark_notification", return_value=False)
    @patch("app.scheduler.ExchangeService.sync_once_per_day")
    def test_scheduler_waits_for_eligible_retry(self, rates, send, now, today):
        self.save(asdict(subscription()))
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        with patch("app.database.time.time", return_value=1000):
            self.scheduler.run_once()
            with (
                patch.object(
                    self.scheduler, "run_once", return_value=self.scheduler.get_dashboard()
                ),
                patch.object(
                    self.scheduler.wake_event,
                    "wait",
                    side_effect=lambda _: self.scheduler.stop_event.set(),
                ) as wait,
            ):
                self.scheduler.run()
            wait.assert_called_once_with(60)
            key = f"{'a' * 32}:2024-01-31:2024-02-29"
            self.assertIsNone(self.db.next_notification_retry_at({"obsolete"}))
            self.assertEqual(self.db.next_notification_retry_at({key}), 1060)
            self.db.finish_notification(key, True)
            self.assertIsNone(self.db.next_notification_retry_at({key}))
            self.assertTrue(self.db.claim_notification("pending-cycle"))
            self.assertEqual(self.db.next_notification_retry_at({"pending-cycle"}), 1300)
            self.scheduler.wake()
            self.assertTrue(self.scheduler.wake_event.is_set())

    @patch("app.scheduler.today_in_timezone", return_value=date(2024, 2, 22))
    @patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9))
    @patch("app.scheduler.send_bark_notification", side_effect=[False, True])
    @patch("app.scheduler.ExchangeService.sync_once_per_day", side_effect=RuntimeError("offline"))
    def test_exchange_failure_does_not_block_reminder_and_retry(self, rates, send, now, today):
        self.save(asdict(subscription(currency="ZZZ")))
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        with patch("app.database.time.time", return_value=1000):
            self.scheduler.run_once()
        with patch("app.database.time.time", return_value=1061):
            self.scheduler.run_once()
            self.scheduler.run_once()
        self.assertEqual(send.call_count, 2)

    @patch("app.scheduler.today_in_timezone", return_value=date(2024, 2, 22))
    @patch("app.scheduler.ExchangeService.sync_once_per_day")
    @patch("app.scheduler.send_bark_notification", return_value=True)
    def test_reminder_time_boundary_and_disabled_or_paid(self, send, rates, today):
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        self.save(asdict(subscription()))
        item = self.db.get_config().subscriptions[0]
        with patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 8, 59)):
            self.scheduler.run_once()
        send.assert_not_called()
        self.save(asdict(replace(item, notify_enabled=False)))
        with patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9)):
            self.scheduler.run_once()
        send.assert_not_called()
        self.save(asdict(item))
        key = f"{item.id}:2024-01-31:2024-02-29"
        self.db.set_renewed(key, True)
        with patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9)):
            self.scheduler.run_once()
        send.assert_not_called()
        self.db.set_renewed(key, False)
        with patch("app.scheduler.local_now", return_value=datetime(2024, 2, 22, 9)):
            self.scheduler.run_once()
        send.assert_called_once()
        self.assertNotIn("约 ¥", send.call_args.args[2])
        self.assertIn("剩余 7 天", send.call_args.args[2])

    @patch("app.exchange.httpx.get", side_effect=httpx.ConnectError("offline"))
    def test_failed_rates_keep_successful_cache(self, get):
        cache = {
            "date": "2024-01-01",
            "updated_at": "2024-01-01T00:00:00",
            "rates": {"CNY": 1, "USD": 0.14},
        }
        self.db.write_state("exchange_rates", cache)
        service = ExchangeService(self.db, "UTC")
        result = service.sync_once_per_day(date(2024, 1, 2), {"USD"})
        self.assertEqual(result, cache)
        self.assertEqual(self.db.read_state("exchange_rates", {}), cache)
        self.assertAlmostEqual(convert_to_cny(10, "USD", result), 71.43)

    @patch("app.exchange.httpx.get")
    def test_unknown_currency_does_not_poison_rates_request(self, get):
        get.return_value.json.return_value = {"rates": {"USD": 0.14}}
        service = ExchangeService(self.db, "UTC")
        cache = service.sync_once_per_day(date(2024, 1, 1), {"USD", "ZZZ"})
        self.assertEqual(get.call_args.kwargs["params"]["to"], "USD")
        self.assertIsNone(convert_to_cny(10, "ZZZ", cache))
        self.assertAlmostEqual(convert_to_cny(10, "USD", cache), 71.43)

    def test_write_through_cache_isolation_and_versioning(self):
        v0 = self.db.data_version
        self.save(asdict(subscription()))
        v1 = self.db.data_version
        self.assertGreater(v1, v0)

        # Returned copies must never mutate internal cache state.
        cfg = self.db.get_config()
        cfg.subscriptions.clear()
        self.assertEqual(len(self.db.get_config().subscriptions), 1)

        groups = self.db.get_subscription_groups()
        groups["categories"][0]["subscriptions"][0]["name"] = "mutated"
        self.assertEqual(
            self.db.get_subscription_groups()["categories"][0]["subscriptions"][0]["name"],
            "测试",
        )

        # No-op set_renewed must not bump data_version; actual changes must bump it.
        key = f"{'a' * 32}:2024-01-31:2024-02-29"
        self.db.set_renewed(key, False)
        self.assertEqual(self.db.data_version, v1)
        self.db.set_renewed(key, True)
        v2 = self.db.data_version
        self.assertGreater(v2, v1)
        self.db.set_renewed(key, True)
        self.assertEqual(self.db.data_version, v2)

        renewals = self.db.load_renewals()
        renewals["fake"] = True
        self.assertNotIn("fake", self.db.load_renewals())

        self.db.close()
        self.assertEqual(len(self.db.get_config().subscriptions), 1)
        self.db.close()

    def test_cleanup_renewals_prunes_obsolete_notification_attempts(self):
        sub = subscription()
        self.save(asdict(sub))
        cfg = self.db.get_config()
        active_key = f"{sub.id}:2024-01-31:2024-02-29"
        stale_key = f"{sub.id}:2023-12-31:2024-01-31"
        self.db.claim_notification(active_key)
        self.db.claim_notification(stale_key)
        v_before = self.db.data_version

        self.db.cleanup_renewals({active_key}, cfg.subscriptions)
        with self.db.connect() as conn:
            remaining = {
                row[0] for row in conn.execute("SELECT cycle_key FROM notification_attempts")
            }
        self.assertEqual(remaining, {active_key})
        self.assertEqual(self.db.data_version, v_before)

    @patch("app.scheduler.today_in_timezone", return_value=date(2024, 2, 22))
    @patch("app.scheduler.send_bark_notification", return_value=True)
    def test_send_due_notifications_aborts_immediately_on_app_change(self, send, _today):
        sub1 = asdict(subscription(id="a" * 32, name="第一个"))
        sub2 = asdict(subscription(id="b" * 32, name="第二个"))
        groups = self.db.get_subscription_groups()
        groups["categories"] = [{"name": "分类", "subscriptions": [sub1, sub2]}]
        self.db.save_subscription_groups(groups)
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        config = self.db.get_config()
        dashboard = self.scheduler.get_dashboard(config)
        changed = replace(config, app=replace(config.app, remind_before_days=3))

        with patch.object(self.db, "get_config", return_value=changed) as get_cfg:
            self.scheduler.send_due_notifications(config, dashboard)

        get_cfg.assert_called_once_with()
        send.assert_not_called()

    def test_deleting_subscription_prunes_notification_attempts(self):
        sub = subscription()
        self.save(asdict(sub))
        key = f"{sub.id}:2024-01-31:2024-02-29"
        self.db.claim_notification(key)
        groups = self.db.get_subscription_groups()
        groups["categories"] = []
        self.db.save_subscription_groups(groups)
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM notification_attempts").fetchone()[0], 0
            )

    def test_legacy_auth_artifacts_are_cleaned_on_init(self):
        import sqlite3
        from contextlib import closing

        legacy_dir = tempfile.TemporaryDirectory()
        self.addCleanup(legacy_dir.cleanup)
        db_path = Path(legacy_dir.name) / "barque.sqlite3"
        with closing(sqlite3.connect(db_path)) as conn:
            with conn:
                conn.executescript("""
                    CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id = 1), value TEXT NOT NULL);
                    CREATE TABLE subscriptions (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                        billing_cycle TEXT NOT NULL,
                        billing_interval INTEGER NOT NULL DEFAULT 1 CHECK(billing_interval >= 1),
                        payment_date TEXT NOT NULL,
                        amount REAL NOT NULL CHECK(amount >= 0), currency TEXT NOT NULL,
                        notify_enabled INTEGER NOT NULL CHECK(notify_enabled IN (0, 1))
                    );
                    CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL);
                    CREATE TABLE notification_attempts (
                        cycle_key TEXT PRIMARY KEY, status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, retry_at REAL NOT NULL,
                        error TEXT
                    );
                    CREATE TABLE renewals (cycle_key TEXT PRIMARY KEY);
                    INSERT INTO settings VALUES (1, '{"timezone":"Asia/Shanghai","remind_before_days":7,"notify_url":"","reminder_time":"09:00"}');
                    INSERT INTO state VALUES ('access', '{"password_hash":"scrypt:legacy"}');
                    INSERT INTO state VALUES ('exchange_rates', '{"date":"2026-01-01","rates":{"CNY":1.0}}');
                    INSERT INTO sessions VALUES ('deadbeef', 9999999999.0);
                    INSERT INTO subscriptions VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '旧订阅', '软件', 'year', 1, '2024-01-01', 100, 'CNY', 1);
                """)
                conn.execute("PRAGMA user_version=2")
        reopened = Database(Path(legacy_dir.name))
        self.addCleanup(reopened.close)
        with reopened.connect() as conn:
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertNotIn("sessions", tables)
            state_keys = {row[0] for row in conn.execute("SELECT key FROM state")}
            self.assertNotIn("access", state_keys)
            self.assertIn("exchange_rates", state_keys)
        self.assertEqual(len(reopened.get_config().subscriptions), 1)

    def test_billing_interval_validation_and_roundtrip(self):
        for valid in (1, 3, 100):
            with self.subTest(valid=valid):
                self.save(asdict(subscription(billing_interval=valid)))
                self.assertEqual(self.db.get_config().subscriptions[0].billing_interval, valid)
        self.save(asdict(subscription(billing_interval=3)))
        exported = self.db.export_config()
        self.assertEqual(exported["subscriptions"][0]["billing_interval"], 3)
        self.db.import_config(exported)
        self.assertEqual(self.db.get_config().subscriptions[0].billing_interval, 3)
        for invalid in (0, -1, 101, 1.5, "3", True, False, None):
            with self.subTest(invalid=invalid):
                payload = asdict(subscription())
                payload["billing_interval"] = invalid
                with self.assertRaises(ValueError):
                    self.save(payload)

    def test_legacy_schema_migration_and_backup_import_default_interval(self):
        import json
        import sqlite3
        from contextlib import closing

        legacy_dir = tempfile.TemporaryDirectory()
        self.addCleanup(legacy_dir.cleanup)
        db_path = Path(legacy_dir.name) / "barque.sqlite3"
        with closing(sqlite3.connect(db_path)) as conn:
            with conn:
                conn.executescript("""
                    CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id = 1), value TEXT NOT NULL);
                    CREATE TABLE subscriptions (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                        billing_cycle TEXT NOT NULL, payment_date TEXT NOT NULL,
                        amount REAL NOT NULL CHECK(amount >= 0), currency TEXT NOT NULL,
                        notify_enabled INTEGER NOT NULL CHECK(notify_enabled IN (0, 1))
                    );
                    CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE notification_attempts (
                        cycle_key TEXT PRIMARY KEY, status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, retry_at REAL NOT NULL,
                        error TEXT
                    );
                    CREATE TABLE renewals (cycle_key TEXT PRIMARY KEY);
                    INSERT INTO settings VALUES (1, '{"timezone":"Asia/Shanghai","remind_before_days":7,"notify_url":"","reminder_time":"09:00"}');
                    INSERT INTO subscriptions VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '旧订阅', '软件', 'year', '2024-01-01', 100, 'CNY', 1);
                """)
                conn.execute("PRAGMA user_version=1")
        migrated = Database(Path(legacy_dir.name))
        self.addCleanup(migrated.close)
        with migrated.connect() as conn:
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(subscriptions)")}
            self.assertIn("billing_interval", cols)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(migrated.get_config().subscriptions[0].billing_interval, 1)

        backup = migrated.export_config()
        del backup["subscriptions"][0]["billing_interval"]
        migrated.import_config(json.loads(json.dumps(backup)))
        self.assertEqual(migrated.get_config().subscriptions[0].billing_interval, 1)

    @patch("app.scheduler.send_bark_notification", return_value=True)
    @patch("app.scheduler.ExchangeService.sync_once_per_day")
    def test_multi_year_scheduler_skips_anniversaries_until_final_expiry(self, _rates, send):
        self.db.update_settings(asdict(replace(AppConfig(), notify_url="https://example.com/key")))
        self.save(
            asdict(
                subscription(
                    billing_cycle="year",
                    billing_interval=3,
                    payment_date="2024-01-01",
                    amount=300,
                )
            )
        )
        for day in (date(2025, 1, 1), date(2026, 1, 1)):
            with (
                patch("app.scheduler.today_in_timezone", return_value=day),
                patch(
                    "app.scheduler.local_now",
                    return_value=datetime(day.year, day.month, day.day, 9, 0),
                ),
            ):
                self.scheduler.run_once()
        send.assert_not_called()

        with (
            patch("app.scheduler.today_in_timezone", return_value=date(2027, 1, 1)),
            patch("app.scheduler.local_now", return_value=datetime(2027, 1, 1, 9, 0)),
        ):
            self.scheduler.run_once()
        send.assert_called_once()
        self.assertIn("今天到期", send.call_args.args[2])
        self.assertNotIn("约 ¥", send.call_args.args[2])

    def test_changing_billing_interval_prunes_renewals_and_blocks_stale_delivery(self):
        sub = subscription(billing_cycle="year", billing_interval=1, payment_date="2024-01-31")
        self.save(asdict(sub))
        key = f"{sub.id}:2024-01-31:2025-01-31"
        self.db.set_renewed(key, True)
        self.db.claim_notification(key)
        with patch("app.scheduler.today_in_timezone", return_value=date(2025, 1, 28)):
            old_item = self.scheduler.get_dashboard()["category_groups"][0]["subscription_items"][0]

        self.save(asdict(replace(sub, billing_interval=3)))
        self.assertEqual(self.db.load_renewals(), {})
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM notification_attempts").fetchone()[0], 0
            )
        self.assertFalse(self.scheduler._is_item_deliverable(self.db.get_config(), old_item))


if __name__ == "__main__":
    unittest.main()
