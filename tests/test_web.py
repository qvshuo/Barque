"""HTTP rendering, authentication, content negotiation and cache regression."""

import gzip
import hashlib
import json
import os
import re
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

from waitress.adjustments import Adjustments
from waitress.proxy_headers import proxy_headers_middleware

from app.config import AppConfig
from app.database import Database
from app.main import main
from app.scheduler import Scheduler
from app.web import STATIC_DIR, create_app


class WebTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name))
        self.addCleanup(self.db.close)
        self.scheduler = Scheduler(self.db)
        self.app = create_app(self.db, self.scheduler, initial_password="test-password")
        self.client = self.app.test_client()
        self.headers = {"X-Barque-Request": "1"}
        self.client.post(
            "/api/auth/login", json={"password": "test-password"}, headers={"X-Barque-Request": "1"}
        )

    def get(self, path, **kwargs):
        response = self.client.get(path, **kwargs)
        self.addCleanup(response.close)
        return response

    def head(self, path, **kwargs):
        response = self.client.head(path, **kwargs)
        self.addCleanup(response.close)
        return response

    @patch("app.bark.httpx.get")
    def test_test_bark_uses_unsaved_input(self, send):
        send.return_value.json.return_value = {"code": 200}
        url = "https://example.com/new-key?level=critical&call=1"
        response = self.client.post(
            "/api/test-notification",
            json={"notify_url": url},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("/new-key/", send.call_args.args[0])
        self.assertTrue(send.call_args.args[0].endswith("?level=critical&call=1"))
        self.assertEqual(self.db.get_config().app.notify_url, "")
        response = self.client.post(
            "/api/test-notification", json={"notify_url": "invalid"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 400)

    def test_bark_query_settings_and_backup_roundtrip(self):
        for query in ("", "?level=timeSensitive", "?level=critical", "?level=critical&call=1"):
            with self.subTest(query=query):
                url = "https://example.com/key" + query
                settings = asdict(replace(AppConfig(), notify_url=url))
                response = self.client.put("/api/settings", json=settings, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["notify_url"], url)
                backup = self.client.get("/api/configuration").json
                self.db.update_settings(asdict(AppConfig()))
                response = self.client.put("/api/configuration", json=backup, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.client.get("/api/settings").json["notify_url"], url)
                self.assertEqual(self.client.get("/api/configuration").json, backup)
        for url in (
            "ftp://example.com/key?level=critical",
            "https:///key?level=critical",
            "https://user:password@example.com/key?level=critical",
            "https://example.com:invalid/key?level=critical",
            "https://example.com/key?level=critical#fragment",
            "https://example.com/key?level=critical call=1",
            "https://example.com/key?value=" + "x" * 2048,
        ):
            with self.subTest(url=url):
                response = self.client.put(
                    "/api/settings",
                    json=asdict(replace(AppConfig(), notify_url=url)),
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 400)

    def test_security_headers_and_proxy_cookie(self):
        for trust in (False, True):
            with self.subTest(trust_proxy=trust):

                def create_server(application, expected_secure=trust, **options):
                    settings = Adjustments(**options)
                    application.wsgi_app = proxy_headers_middleware(
                        application.wsgi_app,
                        trusted_proxy=settings.trusted_proxy,
                        trusted_proxy_headers=settings.trusted_proxy_headers,
                        clear_untrusted=settings.clear_untrusted_proxy_headers,
                    )

                    def check_request():
                        response = application.test_client().post(
                            "/api/auth/login",
                            json={"password": "test-password"},
                            headers={
                                **self.headers,
                                "X-Forwarded-Proto": "https",
                                "X-Forwarded-Host": "attacker.invalid",
                            },
                            environ_base={"REMOTE_ADDR": "127.0.0.1"},
                        )
                        self.assertEqual(response.status_code, 200)
                        cookie = response.headers["Set-Cookie"]
                        for flag in ("HttpOnly", "SameSite=Strict"):
                            self.assertIn(flag, cookie)
                        self.assertEqual("Secure" in cookie, expected_secure)
                        self.assertEqual(
                            "Strict-Transport-Security" in response.headers, expected_secure
                        )
                        self.assertIn("Content-Security-Policy", response.headers)

                    return Mock(run=Mock(side_effect=check_request))

                application = (
                    create_app(self.db, self.scheduler, initial_password="test-password")
                    if trust
                    else self.app
                )
                with (
                    patch.dict(
                        os.environ,
                        {"BARQUE_TRUST_PROXY": "1" if trust else "0", "BARQUE_SECURE_COOKIE": "0"},
                    ),
                    patch("app.main.Database", return_value=self.db),
                    patch("app.main.Scheduler"),
                    patch("app.main.create_app", return_value=application),
                    patch("app.main.create_server", side_effect=create_server),
                    patch("app.main.signal.signal"),
                    patch("app.main.logging.basicConfig"),
                ):
                    main()
        self.assertEqual(
            self.client.put(
                "/api/settings", data=b"x", content_type="application/octet-stream"
            ).status_code,
            403,
        )

    def test_production_assets_match_sources(self):
        from tools.prepare_assets import prepare

        prepare(check=True)

    def test_server_rendered_pages_and_unauthenticated_isolation(self):
        for path, text in [
            ("/", "概览"),
            ("/?page=subscriptions", "订阅"),
            ("/?page=settings", "Bark 地址"),
            ("/admin/", "订阅"),
        ]:
            response = self.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(text, response.text)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertNotIn("SpendingChart", response.text)
        anonymous = self.app.test_client()
        for path in ["/", "/?page=settings", "/admin/", "/?page=subscriptions"]:
            response = anonymous.get(path)
            self.assertIn('id="login-form"', response.text)
            self.assertNotIn("Bark 地址", response.text)
        self.assertEqual(anonymous.get("/api/settings").status_code, 401)

    def test_gzip_dynamic_head_and_api_contract(self):
        for path in ["/", "/?page=settings", "/?page=subscriptions", "/api/configuration"]:
            identity = self.get(path, headers={"Accept-Encoding": "identity"})
            packed = self.get(path, headers={"Accept-Encoding": "gzip"})
            if packed.headers.get("Content-Encoding") == "gzip":
                self.assertLess(len(packed.data), len(identity.data))
                self.assertEqual(gzip.decompress(packed.data), identity.data)
            else:
                self.assertNotIn("Content-Encoding", packed.headers)
                self.assertEqual(packed.data, identity.data)
            self.assertEqual(int(packed.headers["Content-Length"]), len(packed.data))
            self.assertIn("Accept-Encoding", packed.headers["Vary"])
            head = self.head(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(head.data, b"")
            self.assertEqual(head.headers["Content-Length"], packed.headers["Content-Length"])
            self.assertEqual(
                head.headers.get("Content-Encoding"), packed.headers.get("Content-Encoding")
            )
            self.assertEqual(identity.headers["Cache-Control"], "no-store")
        dashboard = self.scheduler.get_dashboard(self.db.get_config())
        self.assertEqual(set(dashboard), {"summary", "category_groups"})
        self.assertIn("yearly_estimated_cny", dashboard["summary"])

    def test_small_response_does_not_expand_with_gzip(self):
        plain = self.get("/api/auth/session", headers={"Accept-Encoding": "identity"})
        response = self.get("/api/auth/session", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(response.data, plain.data)
        self.assertEqual(int(response.headers["Content-Length"]), len(response.data))
        self.assertIn("Accept-Encoding", response.headers["Vary"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        head = self.head("/api/auth/session", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(head.data, b"")
        self.assertNotIn("Content-Encoding", head.headers)
        self.assertEqual(head.headers["Content-Length"], response.headers["Content-Length"])

    def test_static_precompression_negotiation_head_and_cache(self):
        for filename in ["app.js", "app.css", "vendor/basecoat-1.1.0.min.css"]:
            digest = hashlib.sha256((STATIC_DIR / filename).read_bytes()).hexdigest()[:16]
            path = f"/assets/{filename}?v={digest}"
            plain = self.get(path, headers={"Accept-Encoding": "identity"})
            packed = self.get(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(gzip.decompress(packed.data), plain.data)
            self.assertEqual(packed.mimetype, plain.mimetype)
            self.assertEqual(packed.headers["Content-Encoding"], "gzip")
            self.assertEqual(int(packed.headers["Content-Length"]), len(packed.data))
            self.assertIn("immutable", packed.headers["Cache-Control"])
            self.assertIn("max-age=31536000", packed.headers["Cache-Control"])
            self.assertIn("Accept-Encoding", packed.headers["Vary"])
            head = self.head(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(head.data, b"")
            self.assertEqual(head.headers["Content-Length"], packed.headers["Content-Length"])
            self.assertEqual(head.headers["ETag"], packed.headers["ETag"])
            for enc in ["identity", "gzip;q=0", "gzip;q=0.5, identity;q=1"]:
                response = self.get(path, headers={"Accept-Encoding": enc})
                self.assertNotIn("Content-Encoding", response.headers)
                self.assertEqual(response.data, plain.data)
            for original, encoding in [(plain, "identity"), (packed, "gzip")]:
                response = self.get(
                    path,
                    headers={
                        "If-None-Match": original.headers["ETag"],
                        "Accept-Encoding": encoding,
                    },
                )
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.data, b"")
                self.assertIn("Accept-Encoding", response.headers["Vary"])
            for suffix in ["", "?v=outdated"]:
                response = self.get(f"/assets/{filename}{suffix}")
                self.assertNotIn("immutable", response.headers["Cache-Control"])
                self.assertIn("max-age=0", response.headers["Cache-Control"])
            response = self.get(path, headers={"Range": "bytes=0-15", "Accept-Encoding": "gzip"})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, plain.data[:16])
            self.assertNotIn("Content-Encoding", response.headers)

    def test_binary_no_gzip_error_no_cache_traversal_and_integrity(self):
        for path in ["/favicon.ico", "/apple-touch-icon.png", "/assets/logo.webp"]:
            response = self.get(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Content-Encoding", response.headers)
            self.assertNotIn("immutable", response.headers["Cache-Control"])
        for path in ["/assets/../../app/auth.py", "/assets/missing.js", "/api/missing"]:
            response = self.get(path)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        html = self.get("/").text
        for filename, version in re.findall(r'/assets/([^"?]+)\?v=([0-9a-f]+)', html):
            self.assertEqual(
                version, hashlib.sha256((STATIC_DIR / filename).read_bytes()).hexdigest()[:16]
            )
        for path in STATIC_DIR.rglob("*.gz"):
            self.assertEqual(gzip.decompress(path.read_bytes()), path.with_suffix("").read_bytes())

    def test_forbidden_identity_and_unsupported_content_codings(self):
        for path in ["/", "/assets/logo.webp", "/api/auth/session"]:
            response = self.get(path, headers={"Accept-Encoding": "br, identity;q=0"})
            self.assertEqual(response.status_code, 406)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        response = self.get("/", headers={"Accept-Encoding": "gzip;q=0, *;q=0"})
        self.assertEqual(response.status_code, 406)
        response = self.get("/api/auth/session", headers={"Accept-Encoding": "gzip, identity;q=0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(gzip.decompress(response.data)), {"authenticated": True})

    def test_page_load_failure_has_safe_retry_and_preserves_api_errors(self):
        with patch(
            "app.scheduler.Scheduler.get_dashboard", side_effect=RuntimeError("private failure")
        ):
            with self.assertLogs(self.app.logger, level="ERROR"):
                response = self.get("/")
            self.assertEqual(response.status_code, 500)
            self.assertIn("无法加载页面", response.text)
            self.assertIn("重试", response.text)
            self.assertNotIn("private failure", response.text)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.get("/").status_code, 200)

    def test_escaped_html_and_fragment_protects_secrets(self):
        groups = self.db.get_subscription_groups()
        item = {
            "id": "a" * 32,
            "name": '<script>alert("x")</script>',
            "category": '<img src=x onerror="alert(1)">',
            "billing_cycle": "month",
            "payment_date": "2024-01-31",
            "amount": 12.34,
            "currency": "CNY",
            "notify_enabled": True,
        }
        groups["categories"] = [{"name": item["category"], "subscriptions": [item]}]
        self.db.save_subscription_groups(groups)
        response = self.get("/")
        self.assertIn("&lt;script&gt;", response.text)
        self.assertNotIn('<script>alert("x")</script>', response.text)
        fragment = self.get("/", headers={"X-Barque-Fragment": "dashboard"})
        self.assertNotIn("<!doctype", fragment.text)
        self.assertIn('id="dashboard"', fragment.text)
        anonymous = self.app.test_client().get("/", headers={"X-Barque-Fragment": "dashboard"})
        self.assertNotIn('id="dashboard"', anonymous.text)
        self.assertEqual(anonymous.headers["Cache-Control"], "no-store")

    def test_structured_error_codes_rate_limit_and_observable_dom_states(self):
        # Unauthenticated session endpoint keeps exact payload contract.
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get("/api/auth/session").json, {"authenticated": False})
        unauth = anonymous.get("/api/settings")
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(unauth.json["code"], "unauthorized")

        forbidden = self.client.put("/api/settings", json={})
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.json["code"], "forbidden")

        bad_setting = self.client.put("/api/settings", json={"timezone": ""}, headers=self.headers)
        self.assertEqual(bad_setting.status_code, 400)
        self.assertEqual(bad_setting.json["code"], "validation_error")

        groups = self.db.get_subscription_groups()
        groups["revision"] = "0" * 64
        conflict = self.client.put("/api/subscription-groups", json=groups, headers=self.headers)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json["code"], "revision_conflict")

        with patch("app.web.send_bark_notification", return_value=False):
            bark_fail = self.client.post(
                "/api/test-notification",
                json={"notify_url": "https://example.com/key"},
                headers=self.headers,
            )
            self.assertEqual(bark_fail.status_code, 502)
            self.assertEqual(bark_fail.json["code"], "notification_failed")

        # Rate limiting computes real remaining Retry-After seconds.
        with patch("app.auth.time.time", side_effect=[1000 + i for i in range(11)]):
            for _ in range(10):
                wrong = anonymous.post(
                    "/api/auth/login", json={"password": "wrong"}, headers=self.headers
                )
                self.assertEqual(wrong.status_code, 401)
                self.assertEqual(wrong.json["code"], "invalid_credentials")
            limited = anonymous.post(
                "/api/auth/login", json={"password": "wrong"}, headers=self.headers
            )
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(limited.json["code"], "rate_limited")
            self.assertEqual(limited.headers["Retry-After"], "50")

        # SSR pages expose observable state attributes and contextual reauth cancel label.
        login_html = anonymous.get("/").text
        self.assertIn('data-auth-state="unauthenticated"', login_html)
        self.assertIn('data-form-state="idle"', login_html)

        groups = self.db.get_subscription_groups()
        groups["categories"] = [
            {
                "name": "外币",
                "subscriptions": [
                    {
                        "id": "b" * 32,
                        "name": "测试外币",
                        "category": "外币",
                        "billing_cycle": "month",
                        "payment_date": "2024-01-31",
                        "amount": 10,
                        "currency": "ZZZ",
                        "notify_enabled": True,
                    }
                ],
            }
        ]
        self.db.save_subscription_groups(groups)
        home_html = self.get("/").text
        self.assertIn('data-auth-state="authenticated"', home_html)
        self.assertIn('data-dashboard-state="idle"', home_html)
        self.assertIn('data-sync-state="fresh"', home_html)
        self.assertIn('data-cycle-state="', home_html)
        self.assertIn('data-rate-status="unsupported"', home_html)
        self.assertIn("稍后登录", home_html)

        subs_html = self.get("/?page=subscriptions").text
        self.assertIn('data-form-state="clean"', subs_html)
        self.assertIn("继续编辑", subs_html)

        settings_html = self.get("/?page=settings").text
        self.assertIn('data-form-state="clean"', settings_html)
        self.assertIn("继续编辑", settings_html)

    def test_fragment_etag_304_single_rtt_renewal_and_session_cache(self):
        first = self.get("/", headers={"X-Barque-Fragment": "dashboard"})
        self.assertEqual(first.status_code, 200)
        etag = first.headers.get("ETag")
        self.assertTrue(etag)

        cached = self.get("/", headers={"X-Barque-Fragment": "dashboard", "If-None-Match": etag})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.data, b"")
        self.assertEqual(cached.headers.get("ETag"), etag)
        self.assertEqual(cached.headers["Cache-Control"], "no-store")

        groups = self.db.get_subscription_groups()
        groups["categories"] = [
            {
                "name": "软件",
                "subscriptions": [
                    {
                        "id": "c" * 32,
                        "name": "单次往返测试",
                        "category": "软件",
                        "billing_cycle": "month",
                        "payment_date": "2024-01-31",
                        "amount": 25,
                        "currency": "CNY",
                        "notify_enabled": True,
                    }
                ],
            }
        ]
        self.db.save_subscription_groups(groups)
        updated_frag = self.get(
            "/", headers={"X-Barque-Fragment": "dashboard", "If-None-Match": etag}
        )
        self.assertEqual(updated_frag.status_code, 200)
        etag2 = updated_frag.headers.get("ETag")
        self.assertNotEqual(etag2, etag)

        item = self.scheduler.get_dashboard()["category_groups"][0]["subscription_items"][0]
        toggle = self.client.put(
            "/api/renewal-status",
            json={
                "subscription_id": item["subscription_id"],
                "payment_date": item["payment_date"],
                "renewal_date": item["renewal_date"],
                "renewed": True,
            },
            headers=self.headers,
        )
        self.assertEqual(toggle.status_code, 200)
        payload = toggle.json
        self.assertTrue(payload["renewed"])
        self.assertEqual(payload["cycle_state"], "paid")
        self.assertIn("summary", payload)
        self.assertEqual(payload["summary"]["expiring_subscription_count"], 0)
        self.assertEqual(payload["monthly_due_cny_formatted"], "¥0.00")
        self.assertTrue(payload["dashboard_etag"])
        self.assertEqual(payload["previous_etag"], etag2)
        self.assertNotEqual(payload["dashboard_etag"], etag2)

        # Logout must immediately evict session cache, while /health remains public.
        self.assertEqual(self.get("/api/auth/session").json, {"authenticated": True})
        self.assertEqual(
            self.client.post("/api/auth/logout", json={}, headers=self.headers).status_code, 200
        )
        self.assertEqual(self.get("/api/auth/session").json, {"authenticated": False})
        self.assertEqual(self.get("/api/settings").status_code, 401)
        health = self.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json, {"status": "ok"})

    def test_home_render_and_gzip_cache_by_etag(self):
        with patch.object(
            self.scheduler, "get_dashboard", wraps=self.scheduler.get_dashboard
        ) as build:
            page_identity = self.get("/", headers={"Accept-Encoding": "identity"})
            page_gzip = self.get("/", headers={"Accept-Encoding": "gzip"})
            page_head = self.client.head("/")
            self.assertEqual(page_identity.status_code, 200)
            self.assertEqual(page_gzip.status_code, 200)
            self.assertEqual(page_head.status_code, 200)
            self.assertEqual(page_gzip.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(page_gzip.data), page_identity.data)
            self.assertEqual(build.call_count, 1)

            frag_gzip = self.get(
                "/", headers={"X-Barque-Fragment": "dashboard", "Accept-Encoding": "gzip"}
            )
            frag_identity = self.get(
                "/", headers={"X-Barque-Fragment": "dashboard", "Accept-Encoding": "identity"}
            )
            self.assertEqual(frag_gzip.status_code, 200)
            self.assertEqual(frag_identity.status_code, 200)
            self.assertEqual(gzip.decompress(frag_gzip.data), frag_identity.data)
            self.assertEqual(build.call_count, 2)

            groups = self.db.get_subscription_groups()
            groups["categories"] = [
                {
                    "name": "缓存",
                    "subscriptions": [
                        {
                            "id": "d" * 32,
                            "name": "新订阅",
                            "category": "缓存",
                            "billing_cycle": "month",
                            "payment_date": "2024-01-31",
                            "amount": 10,
                            "currency": "CNY",
                            "notify_enabled": True,
                        }
                    ],
                }
            ]
            self.db.save_subscription_groups(groups)
            updated = self.get("/", headers={"Accept-Encoding": "identity"})
            self.assertIn("新订阅", updated.get_data(as_text=True))
            self.assertEqual(build.call_count, 3)

    def test_multi_interval_card_rendering_and_validation(self):
        self.db.write_state(
            "exchange_rates",
            {
                "date": "2026-01-01",
                "updated_at": "2026-01-01T09:00:00",
                "rates": {"CNY": 1.0, "USD": 0.2},
            },
        )
        groups = self.db.get_subscription_groups()
        groups["categories"] = [
            {
                "name": "多年与自定义",
                "subscriptions": [
                    {
                        "id": "a" * 32,
                        "name": "三年会员",
                        "category": "多年与自定义",
                        "billing_cycle": "year",
                        "billing_interval": 3,
                        "payment_date": "2024-01-01",
                        "amount": 300,
                        "currency": "CNY",
                        "notify_enabled": True,
                    },
                    {
                        "id": "b" * 32,
                        "name": "半年外币",
                        "category": "多年与自定义",
                        "billing_cycle": "month",
                        "billing_interval": 6,
                        "payment_date": "2024-01-01",
                        "amount": 60,
                        "currency": "USD",
                        "notify_enabled": True,
                    },
                    {
                        "id": "c" * 32,
                        "name": "单年订阅",
                        "category": "多年与自定义",
                        "billing_cycle": "year",
                        "billing_interval": 1,
                        "payment_date": "2024-01-01",
                        "amount": 120,
                        "currency": "CNY",
                        "notify_enabled": True,
                    },
                    {
                        "id": "d" * 32,
                        "name": "单年外币",
                        "category": "多年与自定义",
                        "billing_cycle": "year",
                        "billing_interval": 1,
                        "payment_date": "2024-01-01",
                        "amount": 20,
                        "currency": "USD",
                        "notify_enabled": True,
                    },
                    {
                        "id": "e" * 32,
                        "name": "三年外币",
                        "category": "多年与自定义",
                        "billing_cycle": "year",
                        "billing_interval": 3,
                        "payment_date": "2024-01-01",
                        "amount": 60,
                        "currency": "USD",
                        "notify_enabled": True,
                    },
                    {
                        "id": "f" * 32,
                        "name": "十二月本币",
                        "category": "多年与自定义",
                        "billing_cycle": "month",
                        "billing_interval": 12,
                        "payment_date": "2024-01-01",
                        "amount": 240,
                        "currency": "CNY",
                        "notify_enabled": True,
                    },
                ],
            }
        ]
        saved = self.client.put("/api/subscription-groups", json=groups, headers=self.headers)
        self.assertEqual(saved.status_code, 200)

        html = self.get("/").text
        self.assertIn("/ 3 年", html)
        self.assertIn("年均 ¥100.00", html)
        self.assertIn("/ 6 个月", html)
        self.assertIn("约 ¥300.00 / 6 个月</span>", html)
        self.assertNotIn("年均 ¥600.00", html)
        self.assertIn("约 ¥100.00 / 年</span>", html)
        self.assertIn("约 ¥300.00 / 3 年 · 年均 ¥100.00</span>", html)
        self.assertIn("/ 年", html)
        self.assertNotIn("年均 ¥120.00", html)
        self.assertNotIn("年均 ¥240.00", html)

        subs_html = self.get("/?page=subscriptions").text
        self.assertIn('name="billing_interval"', subs_html)
        self.assertIn('aria-label="周期数"', subs_html)
        self.assertIn(">月</option>", subs_html)
        self.assertNotIn(">个月</option>", subs_html)

        settings_html = self.get("/?page=settings").text
        self.assertIn("提前提醒天数", settings_html)
        self.assertNotIn("到期前多少天开始提醒", settings_html)

        for bad in (0, 101, "2"):
            bad_groups = self.db.get_subscription_groups()
            bad_groups["categories"][0]["subscriptions"][0]["billing_interval"] = bad
            resp = self.client.put(
                "/api/subscription-groups", json=bad_groups, headers=self.headers
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json["code"], "validation_error")


if __name__ == "__main__":
    unittest.main()
