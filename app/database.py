"""SQLite persistence with thread-local pooling and single-snapshot read caching."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from app.config import (
    AppConfig,
    Config,
    SubscriptionConfig,
    validate_settings,
    validate_subscription,
    validate_subscription_id,
)


class SubscriptionConflictError(ValueError):
    pass


class NotificationStatus(StrEnum):
    """Delivery states for per-cycle Bark notification attempts."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"


NOTIFICATION_LEASE_SECONDS = 300
NOTIFICATION_RETRY_SECONDS = 60
RUNTIME_STATE_KEYS = {"exchange_rates"}
_SUBSCRIPTION_KEYS = {
    "id",
    "name",
    "category",
    "billing_cycle",
    "payment_date",
    "amount",
    "currency",
    "notify_enabled",
}
_SETTINGS_KEYS = {"timezone", "remind_before_days", "notify_url", "reminder_time"}


@dataclass(frozen=True)
class _Snapshot:
    settings: AppConfig
    subscriptions: list[SubscriptionConfig]
    groups_payload: dict
    rates: dict | None
    renewals: dict[str, bool]


def _copy_rates(data: dict) -> dict:
    rates = data.get("rates")
    return {**data, "rates": dict(rates)} if isinstance(rates, dict) else dict(data)


def _copy_groups_payload(payload: dict) -> dict:
    return {
        "categories": [
            {
                "name": group["name"],
                "subscriptions": [dict(item) for item in group["subscriptions"]],
            }
            for group in payload["categories"]
        ],
        "revision": payload["revision"],
    }


def _close_connections(connections: set[sqlite3.Connection], lock: threading.Lock) -> None:
    with lock:
        items = list(connections)
        connections.clear()
    for connection in items:
        try:
            connection.close()
        except sqlite3.Error:
            pass


class Database:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "barque.sqlite3"
        self._local = threading.local()
        self._connections_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()
        self._finalize = weakref.finalize(
            self, _close_connections, self._connections, self._connections_lock
        )
        self._cache_lock = threading.RLock()
        self._version = 1
        self._snapshot: _Snapshot | None = None
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id = 1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                    billing_cycle TEXT NOT NULL,
                    billing_interval INTEGER NOT NULL DEFAULT 1 CHECK(billing_interval >= 1),
                    payment_date TEXT NOT NULL,
                    amount REAL NOT NULL CHECK(amount >= 0), currency TEXT NOT NULL,
                    notify_enabled INTEGER NOT NULL CHECK(notify_enabled IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS notification_attempts (
                    cycle_key TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('pending','success','failed')),
                    attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, retry_at REAL NOT NULL,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS renewals (cycle_key TEXT PRIMARY KEY);
            """)
        self._initialize()

    @property
    def data_version(self) -> int:
        with self._cache_lock:
            return self._version

    def _invalidate(self) -> None:
        with self._cache_lock:
            self._snapshot = None
            self._version += 1

    def _open_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.executescript(
            "PRAGMA synchronous=NORMAL; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-8000; PRAGMA busy_timeout=30000;"
        )
        return connection

    @contextmanager
    def connect(self):
        connection = getattr(self._local, "conn", None)
        if connection is None:
            connection = self._open_connection()
            self._local.conn = connection
            with self._connections_lock:
                self._connections.add(connection)
        try:
            yield connection
            if connection.in_transaction:
                connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise

    def close(self) -> None:
        _close_connections(self._connections, self._connections_lock)
        self._local.conn = None

    def _initialize(self):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT value FROM settings WHERE id = 1").fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO settings VALUES (1, ?)", (json.dumps(asdict(AppConfig())),)
                )
                connection.execute("PRAGMA user_version=2")
            else:
                settings = json.loads(row[0])
                cleaned = {key: value for key, value in settings.items() if key in _SETTINGS_KEYS}
                if cleaned != settings:
                    connection.execute(
                        "UPDATE settings SET value = ? WHERE id = 1", (json.dumps(cleaned),)
                    )
            columns = {
                col["name"] for col in connection.execute("PRAGMA table_info(subscriptions)")
            }
            if "billing_interval" not in columns:
                connection.execute(
                    "ALTER TABLE subscriptions ADD COLUMN billing_interval INTEGER NOT NULL DEFAULT 1 CHECK(billing_interval >= 1)"
                )
                connection.execute("PRAGMA user_version=2")
            connection.execute("DROP TABLE IF EXISTS sessions")
            connection.execute("DELETE FROM state WHERE key = 'access'")

    @staticmethod
    def _ordered(subscriptions, order):
        categories = list(dict.fromkeys(item.category for item in subscriptions))
        saved = [name for name in order.get("categories", []) if name in categories]
        categories = saved + [name for name in categories if name not in saved]
        category_ranks = {name: i for i, name in enumerate(categories)}
        ranks = {value: i for i, value in enumerate(order.get("subscriptions", []))}
        return sorted(
            subscriptions,
            key=lambda item: (category_ranks[item.category], ranks.get(item.id, len(ranks))),
        )

    @staticmethod
    def _groups_payload(subscriptions: list[SubscriptionConfig], order: dict) -> dict:
        groups = {name: [] for name in order.get("categories", [])}
        for item in subscriptions:
            groups.setdefault(item.category, []).append(asdict(item))
        categories = [{"name": name, "subscriptions": items} for name, items in groups.items()]
        revision = hashlib.sha256(json.dumps(categories, sort_keys=True).encode()).hexdigest()
        return {"categories": categories, "revision": revision}

    @staticmethod
    def _read_ordered_and_payload(connection) -> tuple[list[SubscriptionConfig], dict]:
        raw_subs = [
            SubscriptionConfig(**{**dict(row), "notify_enabled": bool(row["notify_enabled"])})
            for row in connection.execute("SELECT * FROM subscriptions ORDER BY rowid")
        ]
        order_row = connection.execute(
            "SELECT value FROM state WHERE key='display_order'"
        ).fetchone()
        order = json.loads(order_row[0]) if order_row else {}
        ordered = Database._ordered(raw_subs, order)
        return ordered, Database._groups_payload(ordered, order)

    def _load_snapshot(self) -> _Snapshot:
        with self._cache_lock:
            if self._snapshot is not None:
                return self._snapshot
            with self.connect() as connection:
                connection.execute("BEGIN")
                settings = AppConfig(
                    **json.loads(
                        connection.execute("SELECT value FROM settings WHERE id = 1").fetchone()[0]
                    )
                )
                ordered, groups_payload = self._read_ordered_and_payload(connection)
                rate_row = connection.execute(
                    "SELECT value FROM state WHERE key = 'exchange_rates'"
                ).fetchone()
                rates = json.loads(rate_row[0]) if rate_row else None
                renewals = {
                    row[0]: True for row in connection.execute("SELECT cycle_key FROM renewals")
                }
            self._snapshot = _Snapshot(settings, ordered, groups_payload, rates, renewals)
            return self._snapshot

    def get_dashboard_snapshot(self) -> tuple[Config, dict, dict[str, bool], int]:
        with self._cache_lock:
            snap = self._load_snapshot()
            rates = _copy_rates(snap.rates) if snap.rates is not None else {}
            return (
                Config(snap.settings, list(snap.subscriptions)),
                rates,
                dict(snap.renewals),
                self._version,
            )

    def get_config(self) -> Config:
        snap = self._load_snapshot()
        return Config(snap.settings, list(snap.subscriptions))

    def get_subscription_groups(self) -> dict:
        return _copy_groups_payload(self._load_snapshot().groups_payload)

    def update_settings(self, data: dict) -> AppConfig:
        settings = validate_settings(data)
        with self.connect() as connection:
            connection.execute(
                "UPDATE settings SET value = ? WHERE id = 1", (json.dumps(asdict(settings)),)
            )
        self._invalidate()
        return settings

    @staticmethod
    def _parse_subscription(
        item: dict, seen: set[str], category: str | None = None, require_keys: bool = False
    ) -> SubscriptionConfig:
        if not isinstance(item, dict):
            raise ValueError("订阅数据格式无效")
        if require_keys and not (_SUBSCRIPTION_KEYS <= item.keys()):
            raise ValueError("订阅数据缺少必填字段")
        subscription_id = validate_subscription_id(item.get("id"))
        if subscription_id in seen:
            raise ValueError("订阅 ID 无效或重复")
        seen.add(subscription_id)
        payload = item if category is None else {**item, "category": category}
        return validate_subscription(payload, subscription_id)

    def save_subscription_groups(self, data: dict) -> dict:
        if not isinstance(data.get("categories"), list) or not isinstance(
            data.get("revision"), str
        ):
            raise ValueError("缺少有效的订阅分类或版本")
        categories, subscriptions, seen = [], [], set()
        for group in data["categories"]:
            if not isinstance(group, dict) or not isinstance(group.get("subscriptions"), list):
                raise ValueError("订阅分类格式无效")
            name = group.get("name")
            if (
                not isinstance(name, str)
                or not name.strip()
                or len(name.strip()) > 100
                or name.strip() in categories
            ):
                raise ValueError("分类名称不能为空、重复或超过 100 个字符")
            clean_name = name.strip()
            categories.append(clean_name)
            for item in group["subscriptions"]:
                subscriptions.append(self._parse_subscription(item, seen, category=clean_name))
        order = {"categories": categories, "subscriptions": [item.id for item in subscriptions]}
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._read_ordered_and_payload(connection)[1]["revision"] != data["revision"]:
                raise SubscriptionConflictError("订阅已在其他页面更新，请重新加载后再编辑")
            self._replace_subscriptions(connection, subscriptions)
            self._write_state(connection, "display_order", order)
        self._invalidate()
        return self._groups_payload(subscriptions, order)

    def _replace_subscriptions(self, connection, subscriptions: list[SubscriptionConfig]):
        old = {
            row["id"]: (row["payment_date"], row["billing_cycle"], row["billing_interval"])
            for row in connection.execute(
                "SELECT id, payment_date, billing_cycle, billing_interval FROM subscriptions"
            )
        }
        for sub in subscriptions:
            if old.get(sub.id) == (sub.payment_date, sub.billing_cycle, sub.billing_interval):
                old.pop(sub.id)
        if old:
            patterns = [(sub_id + ":%",) for sub_id in old]
            connection.executemany("DELETE FROM renewals WHERE cycle_key LIKE ?", patterns)
            connection.executemany(
                "DELETE FROM notification_attempts WHERE cycle_key LIKE ?", patterns
            )
        connection.execute("DELETE FROM subscriptions")
        if subscriptions:
            connection.executemany(
                """INSERT INTO subscriptions (id, name, category, billing_cycle, billing_interval, payment_date, amount, currency, notify_enabled)
                VALUES (:id, :name, :category, :billing_cycle, :billing_interval, :payment_date, :amount, :currency, :notify_enabled)""",
                [asdict(sub) for sub in subscriptions],
            )

    def export_config(self) -> dict:
        snap = self._load_snapshot()
        groups = snap.groups_payload["categories"]
        return {
            "version": 1,
            "settings": asdict(snap.settings),
            "categories": [group["name"] for group in groups],
            "subscriptions": [dict(item) for group in groups for item in group["subscriptions"]],
        }

    def import_config(self, data: dict) -> Config:
        if (
            type(data.get("version")) is not int
            or data["version"] != 1
            or not isinstance(data.get("settings"), dict)
            or not isinstance(data.get("subscriptions"), list)
        ):
            raise ValueError("配置文件格式或版本无效")
        if not (_SETTINGS_KEYS <= data["settings"].keys()):
            raise ValueError("配置缺少必填设置")
        settings = validate_settings(data["settings"])
        seen: set[str] = set()
        subscriptions = [
            self._parse_subscription(item, seen, require_keys=True)
            for item in data["subscriptions"]
        ]
        categories = data.get(
            "categories", list(dict.fromkeys(item.category for item in subscriptions))
        )
        if not isinstance(categories, list) or any(
            not isinstance(name, str) or not name.strip() or name != name.strip() or len(name) > 100
            for name in categories
        ):
            raise ValueError("配置中的分类格式无效")
        if len(set(categories)) != len(categories) or not (
            {item.category for item in subscriptions} <= set(categories)
        ):
            raise ValueError("配置中的分类重复或缺失")
        order = {"categories": categories, "subscriptions": [item.id for item in subscriptions]}
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._replace_subscriptions(connection, subscriptions)
            self._write_state(connection, "display_order", order)
            connection.execute(
                "UPDATE settings SET value = ? WHERE id = 1", (json.dumps(asdict(settings)),)
            )
        self._invalidate()
        return self.get_config()

    @staticmethod
    def _write_state(connection, key: str, value):
        connection.execute(
            "INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def read_state(self, key: str, default: dict) -> dict:
        if key not in RUNTIME_STATE_KEYS:
            raise ValueError("运行状态键无效")
        rates = self._load_snapshot().rates
        return _copy_rates(rates) if rates is not None else _copy_rates(default)

    def write_state(self, key: str, value: dict):
        if key not in RUNTIME_STATE_KEYS:
            raise ValueError("运行状态键无效")
        with self.connect() as connection:
            self._write_state(connection, key, value)
        self._invalidate()

    def load_renewals(self) -> dict:
        return dict(self._load_snapshot().renewals)

    def set_renewed(self, cycle_key: str, renewed: bool):
        if bool(self._load_snapshot().renewals.get(cycle_key)) == renewed:
            return
        with self.connect() as connection:
            if renewed:
                connection.execute("INSERT OR IGNORE INTO renewals VALUES (?)", (cycle_key,))
            else:
                connection.execute("DELETE FROM renewals WHERE cycle_key = ?", (cycle_key,))
        self._invalidate()

    def cleanup_renewals(self, active_keys: set[str], subscriptions: list[SubscriptionConfig]):
        anchors = {
            item.id: (item.payment_date, item.billing_cycle, item.billing_interval)
            for item in subscriptions
        }
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            unchanged = {
                row["id"]
                for row in connection.execute(
                    "SELECT id, payment_date, billing_cycle, billing_interval FROM subscriptions"
                )
                if anchors.get(row["id"])
                == (row["payment_date"], row["billing_cycle"], row["billing_interval"])
            }

            # Preserve marks created after a concurrent billing-anchor edit.
            def stale_keys(table: str) -> list[tuple[str]]:
                return [
                    (row[0],)
                    for row in connection.execute(f"SELECT cycle_key FROM {table}")
                    if row[0] not in active_keys and row[0].split(":", 1)[0] in unchanged
                ]

            expired_renewals = stale_keys("renewals")
            expired_attempts = stale_keys("notification_attempts")
            if expired_renewals:
                connection.executemany("DELETE FROM renewals WHERE cycle_key = ?", expired_renewals)
            if expired_attempts:
                connection.executemany(
                    "DELETE FROM notification_attempts WHERE cycle_key = ?", expired_attempts
                )
        if expired_renewals:
            self._invalidate()

    def next_notification_retry_at(self, cycle_keys: set[str]) -> float | None:
        if not cycle_keys:
            return None
        placeholders = ",".join("?" for _ in cycle_keys)
        with self.connect() as connection:
            return connection.execute(
                f"SELECT MIN(retry_at) FROM notification_attempts WHERE status IN (?, ?) AND cycle_key IN ({placeholders})",
                (NotificationStatus.PENDING, NotificationStatus.FAILED, *cycle_keys),
            ).fetchone()[0]

    def claim_notification(self, cycle_key: str) -> bool:
        """Lease before I/O. A crash leaves pending work retryable after five minutes."""
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM notification_attempts WHERE cycle_key=?", (cycle_key,)
            ).fetchone()
            if row and (row["status"] == NotificationStatus.SUCCESS or row["retry_at"] > now):
                return False
            connection.execute(
                """INSERT INTO notification_attempts VALUES (?, ?, 1, ?, ?, NULL)
                ON CONFLICT(cycle_key) DO UPDATE SET status=excluded.status, attempts=attempts+1,
                updated_at=excluded.updated_at, retry_at=excluded.retry_at, error=NULL""",
                (cycle_key, NotificationStatus.PENDING, now, now + NOTIFICATION_LEASE_SECONDS),
            )
            return True

    def finish_notification(self, cycle_key: str, success: bool):
        now = time.time()
        status = NotificationStatus.SUCCESS if success else NotificationStatus.FAILED
        retry_at = 0.0 if success else now + NOTIFICATION_RETRY_SECONDS
        error = None if success else "Bark 发送失败"
        with self.connect() as connection:
            connection.execute(
                "UPDATE notification_attempts SET status=?, updated_at=?, retry_at=?, error=? WHERE cycle_key=?",
                (status, now, retry_at, error, cycle_key),
            )
