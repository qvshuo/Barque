"""Same-origin JSON API, server-rendered pages and local static assets."""

import gzip
import hashlib
import threading
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.exceptions import HTTPException

from app.bark import send_bark_notification
from app.config import MAX_BILLING_INTERVAL, validate_settings
from app.database import Database, SubscriptionConflictError
from app.exchange import DEFAULT_CURRENCIES
from app.scheduler import Scheduler, today_in_timezone
from app.subscriptions import toggle_subscription_renewal

STATIC_DIR = Path(__file__).resolve().parent / "static"
CYCLE_UNITS = {"week": "周", "month": "月", "quarter": "季度", "year": "年"}
_MULTI_UNITS = {**CYCLE_UNITS, "month": "个月"}


def cycle_label(billing_cycle: str, billing_interval: int = 1) -> str:
    """Format a billing cycle unit for display on dashboard cards."""
    if billing_interval == 1:
        return CYCLE_UNITS[billing_cycle]
    return f"{billing_interval} {_MULTI_UNITS[billing_cycle]}"


_SYMBOLS = {"CNY": "¥", "USD": "US$", "EUR": "€", "GBP": "£", "JPY": "JP¥", "HKD": "HK$"}
_ZERO_DEC = {
    "JPY",
    "KRW",
    "VND",
    "CLP",
    "ISK",
    "XAF",
    "XOF",
    "XPF",
    "BIF",
    "DJF",
    "GNF",
    "KMF",
    "PYG",
    "RWF",
    "UGX",
    "VUV",
}
_THREE_DEC = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
_COMPRESSIBLE = {
    "text/html",
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/json",
    "image/svg+xml",
}


def _prefers_gzip() -> bool:
    encodings = request.accept_encodings
    return encodings["gzip"] > 0 and encodings["gzip"] >= encodings["identity"]


def create_app(
    database: Database,
    scheduler: Scheduler,
    static_dir: Path | None = None,
) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    dist = static_dir or STATIC_DIR

    @lru_cache(maxsize=64)
    def asset_version(filename):
        return hashlib.sha256((dist / filename).read_bytes()).hexdigest()[:16]

    def asset(filename):
        return url_for("assets", filename=filename, v=asset_version(filename))

    def money(value, currency="CNY"):
        symbol = _SYMBOLS.get(currency, currency + "\u00a0")
        digits = 0 if currency in _ZERO_DEC else 3 if currency in _THREE_DEC else 2
        return f"{symbol}{value:,.{digits}f}"

    app.jinja_env.filters["money"] = money
    app.jinja_env.globals.update(
        asset=asset,
        cycle_units=CYCLE_UNITS,
        cycle_label=cycle_label,
        max_billing_interval=MAX_BILLING_INTERVAL,
    )
    render_lock = threading.Lock()
    render_cache: dict[tuple[str, bool], bytes] = {}

    def dashboard_etag(timezone: str, data_version: int) -> str:
        today = today_in_timezone(timezone).isoformat()
        seq, checked_at = scheduler.check_state
        raw = f"{data_version}:{today}:{seq}:{checked_at}"
        return f'W/"{hashlib.sha256(raw.encode()).hexdigest()[:16]}"'

    @app.before_request
    def same_origin_mutations():
        if request.method not in {"POST", "PUT", "DELETE", "PATCH"}:
            return None
        # JSON plus a custom header requires a same-origin request or a CORS preflight.
        if request.headers.get("X-Barque-Request") != "1" or not request.is_json:
            return jsonify(error="请求必须来自 Barque 界面并使用 JSON", code="forbidden"), 403
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="不允许跨站修改", code="forbidden"), 403

    @app.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error), code="validation_error"), 400

    @app.errorhandler(SubscriptionConflictError)
    def subscription_conflict(error):
        return jsonify(error=str(error), code="revision_conflict"), 409

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.endpoint == "index":
            return render_template("error.html", page="error"), error.code
        return jsonify(error=error.description, code=f"http_{error.code}"), error.code

    def body():
        value = request.get_json()
        if not isinstance(value, dict):
            raise ValueError("请求内容必须是 JSON 对象")
        return value

    @app.get("/api/settings")
    def settings():
        return jsonify(asdict(database.get_config().app))

    @app.put("/api/settings")
    def update_settings():
        updated = database.update_settings(body())
        scheduler.wake()
        return jsonify(asdict(updated))

    @app.get("/api/configuration")
    def export_configuration():
        return jsonify(database.export_config())

    @app.put("/api/configuration")
    def import_configuration():
        request.max_content_length = 2 * 1024 * 1024
        config = database.import_config(body())
        scheduler.wake()
        return jsonify(asdict(config.app))

    @app.get("/api/subscription-groups")
    def subscription_groups():
        return jsonify(database.get_subscription_groups())

    @app.put("/api/subscription-groups")
    def update_subscription_groups():
        request.max_content_length = 2 * 1024 * 1024
        groups = database.save_subscription_groups(body())
        scheduler.wake()
        return jsonify(groups)

    @app.put("/api/renewal-status")
    def renewal_status():
        data = body()
        config, rates_cache, renewals, data_version = database.get_dashboard_snapshot()
        previous_etag = dashboard_etag(config.app.timezone, data_version)
        result = toggle_subscription_renewal(
            config=config,
            rates_cache=rates_cache,
            renewals=renewals,
            today=today_in_timezone(config.app.timezone),
            subscription_id=data.get("subscription_id"),
            payment_date=data.get("payment_date"),
            renewal_date=data.get("renewal_date"),
            renewed=data.get("renewed"),
            persist_renewal=database.set_renewed,
        )
        return jsonify(
            result
            | {
                "monthly_due_cny_formatted": money(result["summary"]["monthly_due_cny"]),
                "previous_etag": previous_etag,
                "dashboard_etag": dashboard_etag(config.app.timezone, database.data_version),
            }
        )

    @app.post("/api/test-notification")
    def test_notification():
        data = body()
        cfg = validate_settings(
            {**asdict(database.get_config().app), "notify_url": data.get("notify_url", "")}
        )
        if not cfg.notify_url:
            raise ValueError("请输入 Bark 推送地址")
        if not send_bark_notification(
            cfg.notify_url, "Barque 测试通知", "通知配置成功，订阅续费提醒将在到期前发送。"
        ):
            return jsonify(
                error="发送失败，请检查 Bark 地址和网络连接", code="notification_failed"
            ), 502
        return jsonify(message="测试通知已发送")

    @app.get("/health")
    def health():
        database.get_config()
        return jsonify(status="ok")

    @app.get("/")
    def index():
        page = request.args.get("page", "home")
        if page == "settings":
            return render_template(
                "settings.html", page=page, settings=asdict(database.get_config().app)
            )
        if page == "subscriptions":
            blank = {
                "id": "",
                "name": "",
                "billing_cycle": "month",
                "billing_interval": 1,
                "payment_date": "",
                "amount": 0,
                "currency": "",
                "notify_enabled": True,
            }
            return render_template(
                "subscriptions.html",
                page=page,
                groups=database.get_subscription_groups(),
                currencies=sorted(DEFAULT_CURRENCIES.items()),
                blank_group={"name": "", "subscriptions": []},
                blank_subscription=blank,
            )
        is_fragment = request.headers.get("X-Barque-Fragment") == "dashboard"
        config, rates_cache, renewals, data_version = database.get_dashboard_snapshot()
        etag = dashboard_etag(config.app.timezone, data_version)
        if is_fragment and request.headers.get("If-None-Match") == etag:
            response = Response(status=304, mimetype="text/html")
            response.headers["ETag"] = etag
            return response
        cache_key = (etag, is_fragment)
        with render_lock:
            raw_bytes = render_cache.get(cache_key)
        if raw_bytes is None:
            dashboard_data = scheduler.get_dashboard(config, rates_cache, renewals)
            missing_rates = any(
                item["amount_cny"] is None
                for group in dashboard_data["category_groups"]
                for item in group["subscription_items"]
            )
            raw_bytes = render_template(
                "dashboard.html" if is_fragment else "home.html",
                page="home",
                dashboard=dashboard_data,
                dashboard_etag=etag,
                missing_rates=missing_rates,
            ).encode("utf-8")
            with render_lock:
                if len(render_cache) >= 8:
                    render_cache.clear()
                render_cache[cache_key] = raw_bytes
        response = Response(raw_bytes, mimetype="text/html")
        if is_fragment:
            response.headers["ETag"] = etag
        return response

    @app.get("/assets/<path:filename>")
    def assets(filename):
        compressed = (
            filename.endswith((".js", ".css"))
            and not request.headers.get("Range")
            and _prefers_gzip()
            and (dist / (filename + ".gz")).is_file()
        )
        response = send_from_directory(
            dist, filename + ".gz" if compressed else filename, max_age=0
        )
        if compressed:
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Content-Type"] = (
                "text/css; charset=utf-8"
                if filename.endswith(".css")
                else "text/javascript; charset=utf-8"
            )
        if filename.endswith((".js", ".css")):
            response.vary.add("Accept-Encoding")
        if response.status_code in {200, 304} and request.args.get("v") == asset_version(filename):
            response.cache_control.max_age = 31536000
            response.cache_control.immutable = True
            response.cache_control.no_cache = None
        return response

    @app.get("/favicon.ico")
    @app.get("/apple-touch-icon.png")
    def icons():
        return send_from_directory(dist, request.path.lstrip("/"), max_age=0)

    @app.after_request
    def response_headers(response):
        if request.endpoint not in {"assets", "icons"} or response.status_code >= 400:
            response.headers["Cache-Control"] = "no-store"
        if response.mimetype in _COMPRESSIBLE:
            response.vary.add("Accept-Encoding")
            if (
                response.status_code == 200
                and not response.headers.get("Content-Encoding")
                and not response.headers.get("Content-Range")
                and _prefers_gzip()
            ):
                response.direct_passthrough = False
                data = response.get_data()
                packed = gzip.compress(data, compresslevel=1, mtime=0)
                if len(packed) < len(data):
                    response.set_data(packed)
                    response.headers["Content-Encoding"] = "gzip"
                    etag, _ = response.get_etag()
                    if etag:
                        response.set_etag(etag, weak=True)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    return app
