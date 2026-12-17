"""Browser regression against a disposable database: python -m tests.browser."""

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app.database import Database
from app.scheduler import Scheduler
from app.web import create_app
from tests.fixtures import configuration

PASSWORD = "browser-test-password"
HEADERS = {"X-Barque-Request": "1"}


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="barque-browser-")
        database = Database(Path(cls.directory.name))
        cls.app = create_app(database, Scheduler(database), initial_password=PASSWORD)
        cls.database = database
        cls.scheduler = Scheduler(database)
        cls.server = make_server("127.0.0.1", 0, cls.app, threaded=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.playwright = sync_playwright().start()
        options = {"headless": True}
        if os.environ.get("BARQUE_TEST_CHROMIUM"):
            options["executable_path"] = os.environ["BARQUE_TEST_CHROMIUM"]
        cls.browser = cls.playwright.chromium.launch(**options)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.database.close()
        cls.directory.cleanup()

    def setUp(self):
        self.context = self.browser.new_context(base_url=self.url, accept_downloads=True)
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        self.api = self.context.request
        self.assertTrue(
            self.api.post("/api/auth/login", headers=HEADERS, data={"password": PASSWORD}).ok
        )
        self.assertTrue(
            self.api.put("/api/configuration", headers=HEADERS, data=configuration()).ok
        )
        for group in self.scheduler.get_dashboard(self.database.get_config())["category_groups"]:
            for item in group["subscription_items"]:
                if item["cycle_state"] == "paid":
                    self.assertTrue(
                        self.api.put(
                            "/api/renewal-status",
                            headers=HEADERS,
                            data={
                                "subscription_id": item["subscription_id"],
                                "payment_date": item["payment_date"],
                                "renewal_date": item["renewal_date"],
                                "renewed": False,
                            },
                        ).ok
                    )
        self.page.goto("/")

    def navigate(self, name):
        self.page.get_by_role("link", name=name, exact=True).click()
        expect(self.page.get_by_role("heading", name=name, exact=True)).to_be_visible()

    def save(self):
        self.page.get_by_role("button", name="保存", exact=True).click()
        expect(self.page.get_by_text("未保存", exact=True)).to_be_hidden()

    def test_login_without_scripts_keeps_password_out_of_url(self):
        context = self.browser.new_context(base_url=self.url, java_script_enabled=False)
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto("/")
        expect(page).to_have_title("登录 · Barque")
        for selector in ("#login-form", "#reauth-form"):
            expect(page.locator(selector)).to_have_attribute("method", "post")
            expect(page.locator(selector)).to_have_attribute("action", "/api/auth/login")
        page.get_by_label("密码", exact=True).fill(PASSWORD)
        with page.expect_navigation() as navigation:
            page.get_by_role("button", name="登录", exact=True).click()
        self.assertEqual(navigation.value.status, 403)
        self.assertEqual(page.url, self.url + "/api/auth/login")
        self.assertNotIn(PASSWORD, page.content())
        expect(page.locator("#login-form .error")).to_be_visible()
        self.assertFalse(context.request.get("/api/auth/session").json()["authenticated"])
        page.get_by_role("link", name="返回登录", exact=True).click()
        expect(page).to_have_url(self.url + "/")
        expect(page.get_by_label("密码", exact=True)).to_have_value("")

    def test_editor_keyboard_focus_after_reordering_and_deleting(self):
        self.navigate("订阅")
        page = self.page
        group = page.get_by_role("region", name="分类1", exact=True)
        down = group.get_by_role("button", name="分类1 分类 下移", exact=True)
        down.focus()
        page.keyboard.press("Enter")
        expect(down).to_be_focused()
        up = group.get_by_role("button", name="分类1 分类 上移", exact=True)
        up.focus()
        page.keyboard.press("Enter")
        expect(group.get_by_label("分类", exact=True)).to_be_focused()
        group.get_by_role("button", name="添加订阅", exact=False).click()
        row = group.get_by_role("group", name="订阅1", exact=True)
        down = row.get_by_role("button", name="订阅1 下移", exact=True)
        down.focus()
        page.keyboard.press("Enter")
        expect(row.get_by_label("名称", exact=True)).to_be_focused()
        row.get_by_role("button", name="订阅1 删除", exact=True).focus()
        page.keyboard.press("Enter")
        expect(group.get_by_label("名称", exact=True)).to_be_focused()
        group.get_by_role("button", name="新订阅 删除", exact=True).focus()
        page.keyboard.press("Enter")
        expect(group.get_by_role("button", name="添加订阅", exact=False)).to_be_focused()
        group.get_by_role("button", name="分类1 分类 删除", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.get_by_label("分类", exact=True).first).to_be_focused()
        while page.locator("#groups > .editor-group").count():
            page.locator("#groups > .editor-group > .row [data-action=delete]").first.focus()
            page.keyboard.press("Enter")
        expect(page.get_by_role("button", name="添加分类", exact=False)).to_be_focused()

    def test_save_announces_success_and_restores_focus_without_stealing_it(self):
        for name, field, value in (("设置", "时区", "UTC"), ("订阅", "分类", "新分类名")):
            self.navigate(name)
            expect(self.page).to_have_title(f"{name} · Barque")
            self.page.get_by_label(field, exact=True).first.fill(value)
            self.page.get_by_role("button", name="保存", exact=True).focus()
            self.page.keyboard.press("Enter")
            expect(self.page.get_by_role("status")).to_have_text("已保存")
            expect(self.page.get_by_label(field, exact=True).first).to_be_focused()
        self.navigate("设置")
        routes = []
        self.page.route("**/api/settings", lambda route: routes.append(route))
        self.page.get_by_label("时区", exact=True).fill("Asia/Shanghai")
        self.page.get_by_role("button", name="保存", exact=True).click()
        link = self.page.get_by_role("link", name="概览", exact=True)
        link.focus()
        routes[0].fulfill(response=routes[0].fetch())
        expect(self.page.get_by_role("status")).to_have_text("已保存")
        expect(link).to_be_focused()

    def test_home_categories_and_renewal(self):
        page = self.page
        expect(page.locator("#search, #category, .filters")).to_have_count(0)
        expect(page.locator(".category")).to_have_count(7)
        renew = page.get_by_role("button", name="订阅2：标记已付", exact=True)
        renew.click()
        paid = page.get_by_role("button", name="订阅2：已付，点击撤销", exact=True)
        expect(paid).to_have_attribute("aria-pressed", "true")
        paid.click()
        expect(renew).to_have_attribute("aria-pressed", "false")
        groups = self.scheduler.get_dashboard(self.database.get_config())
        total = groups["summary"]["yearly_estimated_cny"]
        for group, section in zip(groups["category_groups"], page.locator(".category").all()):
            expect(section.locator(".category-title .muted")).to_have_text(
                str(group["subscription_count"])
            )
            expect(section.locator(".category-stats")).to_contain_text(
                f"{group['yearly_estimated_cny'] / total * 100:.1f}%"
            )

    def test_summary_cards_layout_and_amounts(self):
        config = configuration()
        for item in config["subscriptions"]:
            item["amount"] = 999999999.99
            item["currency"] = "CNY"
        self.assertTrue(self.api.put("/api/configuration", headers=HEADERS, data=config).ok)
        for width in (1440, 390):
            for theme in ("light", "dark"):
                with self.subTest(width=width, theme=theme):
                    self.page.set_viewport_size({"width": width, "height": 1000})
                    self.page.emulate_media(color_scheme=theme)
                    self.page.goto("/")
                    cards = self.page.locator(".summary > .card")
                    expect(cards).to_have_count(4)
                    boxes = [card.bounding_box() for card in cards.all()]
                    self.assertEqual(
                        boxes[0]["y"], boxes[2]["y"]
                    ) if width > 639 else self.assertGreater(boxes[2]["y"], boxes[0]["y"])
                    self.assertTrue(
                        self.page.locator(".summary").evaluate(
                            "el => !el.classList.contains('card')"
                        )
                    )
                    self.assertTrue(
                        cards.evaluate_all(
                            "els => els.every(el => el.scrollWidth <= el.clientWidth)"
                        )
                    )
                    for amount in self.page.locator(".summary [data-money]").all():
                        self.assertEqual(
                            amount.get_attribute("title"), amount.get_attribute("aria-label")
                        )
                        self.assertIn("¥", amount.inner_text())
        for item in config["subscriptions"]:
            item["amount"] = 0
        self.assertTrue(self.api.put("/api/configuration", headers=HEADERS, data=config).ok)
        self.page.reload()
        for stats in self.page.locator(".category-stats").all():
            expect(stats).to_contain_text("占比 0%")
        config["subscriptions"] = []
        self.assertTrue(self.api.put("/api/configuration", headers=HEADERS, data=config).ok)
        self.page.reload()
        expect(self.page.locator(".summary strong")).to_have_text(["0", "0", "¥0.00", "¥0.00"])
        expect(self.page.get_by_role("heading", name="暂无订阅", exact=True)).to_be_visible()

    def test_category_stats_missing_rates_and_long_names(self):
        config = configuration()
        names = ["Category" * 12, "超长分类名称" * 16, "空分类"]
        config["categories"] = names
        config["subscriptions"] = config["subscriptions"][:3]
        for index, item in enumerate(config["subscriptions"]):
            item["category"] = names[0 if index < 2 else 1]
            item["amount"] = 999999999.99
        config["subscriptions"][1]["currency"] = "ZZZ"
        self.assertTrue(self.api.put("/api/configuration", headers=HEADERS, data=config).ok)
        for width in (320, 375, 390, 1440):
            for theme in ("light", "dark"):
                with self.subTest(width=width, theme=theme):
                    self.page.set_viewport_size({"width": width, "height": 1000})
                    self.page.emulate_media(color_scheme=theme)
                    self.page.goto("/")
                    expect(self.page.locator(".category")).to_have_count(2)
                    expect(self.page.locator(".category-title .muted")).to_have_text(["2", "1"])
                    for stats in self.page.locator(".category-stats").all():
                        expect(stats).to_contain_text("占比 50.0%")
                    expect(
                        self.page.get_by_text(
                            "部分汇率暂不可用，金额及占比仅统计已换算的订阅", exact=False
                        )
                    ).to_have_count(1)
                    expect(self.page.get_by_text("汇率待更新", exact=True)).to_be_visible()
                    self.assertTrue(
                        self.page.locator(".section-heading").evaluate_all(
                            "els => els.every(el => el.scrollWidth <= el.clientWidth)"
                        )
                    )
                    self.assertTrue(
                        self.page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    )
        self.navigate("订阅")
        expect(self.page.get_by_role("region", name="空分类", exact=True)).to_be_visible()

    def test_native_fields_guard_and_unknown_currency(self):
        self.navigate("订阅")
        group = self.page.get_by_role("group", name="订阅1", exact=True)
        group.get_by_label("计费周期", exact=True).select_option("quarter")
        group.get_by_label("付款日期", exact=True).fill("2024-01-30")
        group.get_by_role("switch", name="提醒").uncheck()
        group.get_by_label("币种", exact=True).fill("zzz")
        self.page.get_by_role("link", name="设置", exact=True).click()
        dialog = self.page.get_by_role("alertdialog")
        expect(dialog.locator("article")).to_be_visible()
        expect(dialog.get_by_role("button", name="继续编辑")).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(dialog).not_to_have_attribute("open", "")
        self.save()
        item = self.api.get("/api/configuration").json()["subscriptions"][0]
        self.assertEqual(
            (item["billing_cycle"], item["payment_date"], item["currency"], item["notify_enabled"]),
            ("quarter", "2024-01-30", "ZZZ", False),
        )
        self.page.reload()
        expect(self.page.get_by_label("付款日期", exact=True).first).to_have_value("2024-01-30")

    def test_background_refresh_recovers_and_preserves_focus(self):
        page = self.page
        button = page.get_by_role("button", name="订阅2：标记已付", exact=True)
        button.focus()
        requests = []

        def refresh(route):
            requests.append(route.request.url)
            if len(requests) == 1:
                route.fulfill(status=503, body="offline")
            else:
                route.continue_()

        page.route("**/", refresh)
        page.evaluate("dispatchEvent(new Event('focus'));dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(250)
        expect(page.get_by_role("heading", name="订阅2", exact=True)).to_be_visible()
        page.evaluate("dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(250)
        expect(button).to_be_focused()
        expect(page.locator(".category")).to_have_count(7)
        self.assertEqual(len(requests), 2)

    def test_batch_add_order_delete_empty_category(self):
        self.navigate("订阅")
        page = self.page
        page.get_by_role("button", name="添加分类", exact=False).click()
        group = page.get_by_role("region", name="新分类", exact=True)
        group.get_by_label("分类", exact=True).fill("新增分类")
        group = page.get_by_role("region", name="新增分类", exact=True)
        add = group.get_by_role("button", name="添加订阅", exact=False)
        self.assertLess(add.bounding_box()["width"], group.bounding_box()["width"] * 0.8)
        add.click()
        row = group.get_by_role("group", name="新订阅", exact=True)
        row.get_by_label("名称", exact=True).fill("新增订阅")
        row = group.get_by_role("group", name="新增订阅", exact=True)
        row.get_by_label("币种", exact=True).fill("USD")
        row.get_by_label("金额", exact=True).fill("12.34")
        self.save()
        result = self.api.get("/api/subscription-groups").json()
        self.assertEqual(result["categories"][-1]["subscriptions"][0]["amount"], 12.34)
        group.get_by_role("button", name="新增分类 分类 上移", exact=True).click()
        row.get_by_role("button", name="新增订阅 删除", exact=True).click()
        self.save()
        result = self.api.get("/api/subscription-groups").json()
        self.assertEqual(result["categories"][-2], {"name": "新增分类", "subscriptions": []})
        page.reload()
        expect(page.get_by_role("region", name="新增分类", exact=True)).to_be_visible()

    def test_bark_unsaved_success_failure_and_settings_save(self):
        self.navigate("设置")
        page = self.page
        expect(page.get_by_label("检查间隔", exact=True)).to_have_count(0)
        expect(page.get_by_label("Bark 地址", exact=True)).to_have_attribute("type", "url")
        expect(page.get_by_label("Bark 地址", exact=True)).to_have_attribute("autocomplete", "off")
        expect(page.locator("#reveal")).to_have_count(0)
        page.get_by_label("Bark 地址", exact=True).fill(
            "https://example.com/unsaved-key?level=critical&call=1"
        )

        def notification(route):
            self.assertEqual(
                route.request.post_data_json,
                {"notify_url": "https://example.com/unsaved-key?level=critical&call=1"},
            )
            route.fulfill(json={"message": "测试通知已发送"})

        page.route("**/api/test-notification", notification)
        page.get_by_role("button", name="测试通知", exact=True).click()
        expect(page.get_by_text("已发送", exact=True)).to_be_visible()
        page.unroute("**/api/test-notification")
        page.route(
            "**/api/test-notification",
            lambda route: route.fulfill(
                status=502, json={"error": "发送失败，请检查 Bark 地址和网络连接"}
            ),
        )
        page.get_by_role("button", name="测试通知", exact=True).click()
        expect(page.get_by_text("发送失败，请检查 Bark 地址和网络连接", exact=True)).to_be_visible()
        self.assertEqual(self.api.get("/api/settings").json()["notify_url"], "")
        page.get_by_label("时区", exact=True).fill("UTC")
        page.get_by_label("提醒时间", exact=True).fill("23:59")
        self.save()
        self.assertEqual(self.api.get("/api/settings").json()["reminder_time"], "23:59")

    def test_backup_restore_and_clear_save_error(self):
        self.navigate("设置")
        page = self.page
        with page.expect_download() as download:
            page.get_by_role("button", name="导出", exact=True).click()
        backup = json.loads(Path(download.value.path()).read_text())
        self.assertEqual(backup["version"], 1)
        page.get_by_label("时区", exact=True).fill("UTC")
        page.route(
            "**/api/settings",
            lambda route: route.fulfill(status=400, json={"error": "设置保存失败"}),
        )
        page.get_by_role("button", name="保存", exact=True).click()
        expect(page.get_by_text("设置保存失败", exact=True)).to_be_visible()
        page.get_by_label("时区", exact=True).fill("Asia/Shanghai")
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="导入", exact=True).click()
        chooser.value.set_files(
            {
                "name": "config.json",
                "mimeType": "application/json",
                "buffer": json.dumps(backup).encode(),
            }
        )
        page.get_by_role("button", name="确认导入", exact=True).click()
        expect(page.get_by_text("配置已导入并生效", exact=True)).to_be_visible()
        expect(page.get_by_text("设置保存失败", exact=True)).to_be_hidden()
        self.assertEqual(self.api.get("/api/configuration").json(), backup)

    def test_conflict_preserves_draft_and_reload_requires_confirmation(self):
        self.navigate("订阅")
        page = self.page
        page.get_by_label("名称", exact=True).first.fill("本地草稿")
        groups = self.api.get("/api/subscription-groups").json()
        groups["categories"][0]["subscriptions"][0]["name"] = "其他窗口"
        self.assertTrue(self.api.put("/api/subscription-groups", headers=HEADERS, data=groups).ok)
        page.get_by_role("button", name="保存", exact=True).click()
        expect(page.locator("#management")).to_have_attribute("data-form-state", "conflict")
        reload = page.get_by_role("button", name="重新加载", exact=True)
        expect(reload).to_be_visible()
        expect(reload).to_have_class("btn reload")
        expect(reload).to_have_attribute("data-variant", "outline")
        expect(page.get_by_label("名称", exact=True).first).to_have_value("本地草稿")
        page.get_by_role("button", name="重新加载", exact=True).click()
        page.get_by_role("button", name="放弃更改", exact=True).click()
        expect(page.get_by_label("名称", exact=True).first).to_have_value("其他窗口")

    def test_navigation_history_refresh_and_legacy_urls(self):
        self.navigate("订阅")
        self.navigate("设置")
        self.page.go_back()
        expect(self.page.get_by_role("heading", name="订阅", exact=True)).to_be_visible()
        self.page.go_forward()
        expect(self.page.get_by_role("heading", name="设置", exact=True)).to_be_visible()
        self.page.reload()
        expect(self.page.get_by_role("heading", name="设置", exact=True)).to_be_visible()
        self.assertEqual(self.page.evaluate("scrollY"), 0)
        self.page.goto("/?page=subscriptions")
        expect(self.page.get_by_role("heading", name="订阅", exact=True)).to_be_visible()
        self.page.goto("/admin/")
        expect(self.page.get_by_role("heading", name="订阅", exact=True)).to_be_visible()

    def test_refresh_and_history_protect_unsaved_form(self):
        self.navigate("设置")
        self.page.get_by_label("时区", exact=True).fill("UTC")
        with self.page.expect_event("dialog") as event:
            self.page.evaluate("setTimeout(() => location.reload(), 0)")
        self.assertEqual(event.value.type, "beforeunload")
        event.value.dismiss()
        expect(self.page.get_by_label("时区", exact=True)).to_have_value("UTC")
        with self.page.expect_event("dialog") as event:
            self.page.evaluate("history.back()")
        self.assertEqual(event.value.type, "beforeunload")
        event.value.dismiss()
        expect(self.page.get_by_label("时区", exact=True)).to_have_value("UTC")

    def test_initial_login_does_not_prompt_beforeunload(self):
        self.context.clear_cookies()
        self.page.goto("/")
        dialogs = []

        def accept_dialog(dialog):
            dialogs.append(dialog.type)
            dialog.accept()

        self.page.on("dialog", accept_dialog)
        self.page.get_by_label("密码", exact=True).fill(PASSWORD)
        self.page.get_by_role("button", name="登录", exact=True).click()
        expect(self.page.get_by_role("heading", name="概览", exact=True)).to_be_visible()
        self.assertEqual(dialogs, [])
        self.page.remove_listener("dialog", accept_dialog)
        self.navigate("订阅")
        self.page.get_by_label("名称", exact=True).first.fill("未保存的订阅")
        with self.page.expect_event("dialog") as event:
            self.page.evaluate("setTimeout(() => location.reload(), 0)")
        self.assertEqual(event.value.type, "beforeunload")
        event.value.dismiss()
        expect(self.page.get_by_label("名称", exact=True).first).to_have_value("未保存的订阅")

    def test_login_logout_and_expired_session(self):
        self.page.get_by_role("button", name="退出登录", exact=True).click()
        expect(self.page.get_by_label("密码", exact=True)).to_be_visible()
        self.page.get_by_label("密码", exact=True).fill("wrong")
        self.page.get_by_role("button", name="登录", exact=True).click()
        expect(self.page.get_by_text("密码不正确", exact=True)).to_be_visible()
        self.page.get_by_label("密码", exact=True).fill(PASSWORD)
        self.page.get_by_role("button", name="登录", exact=True).click()
        expect(self.page.get_by_role("heading", name="概览", exact=True)).to_be_visible()
        self.context.clear_cookies()
        self.page.get_by_role("button", name="订阅1：标记已付", exact=True).click()
        expect(self.page.locator("#reauth article")).to_be_visible()

    def test_expired_session_preserves_draft_until_manual_save(self):
        self.navigate("设置")
        self.page.get_by_label("时区", exact=True).fill("UTC")
        self.context.clear_cookies()
        self.page.get_by_role("button", name="保存", exact=True).click()
        dialog = self.page.locator("#reauth")
        expect(dialog.locator("article")).to_be_visible()
        expect(self.page.get_by_label("时区", exact=True)).to_have_value("UTC")
        dialog.get_by_label("重新登录密码", exact=True).fill("wrong")
        dialog.get_by_role("button", name="登录", exact=True).click()
        expect(dialog.get_by_text("密码不正确", exact=True)).to_be_visible()
        dialog.get_by_label("重新登录密码", exact=True).fill(PASSWORD)
        dialog.get_by_role("button", name="登录", exact=True).click()
        expect(dialog).not_to_have_attribute("open", "")
        self.assertEqual(self.api.get("/api/settings").json()["timezone"], "Asia/Shanghai")
        self.save()
        self.assertEqual(self.api.get("/api/settings").json()["timezone"], "UTC")

    def test_subscription_draft_survives_reauthentication(self):
        self.navigate("订阅")
        self.page.get_by_label("名称", exact=True).first.fill("保留的订阅草稿")
        self.context.clear_cookies()
        self.page.get_by_role("button", name="保存", exact=True).click()
        dialog = self.page.locator("#reauth")
        expect(dialog.locator("article")).to_be_visible()
        dialog.get_by_role("button", name="继续编辑", exact=True).click()
        expect(self.page.get_by_label("名称", exact=True).first).to_have_value("保留的订阅草稿")
        self.page.get_by_role("button", name="重新登录", exact=True).click()
        dialog.get_by_label("重新登录密码", exact=True).fill(PASSWORD)
        dialog.get_by_role("button", name="登录", exact=True).click()
        expect(dialog).not_to_have_attribute("open", "")
        self.assertEqual(
            self.api.get("/api/configuration").json()["subscriptions"][0]["name"], "订阅1"
        )
        self.assertEqual(self.page.evaluate("localStorage.length"), 0)
        self.save()
        self.assertEqual(
            self.api.get("/api/configuration").json()["subscriptions"][0]["name"], "保留的订阅草稿"
        )

    def test_renewal_waits_for_inflight_background_refresh(self):
        pending = []

        def fragment(route):
            if not pending:
                pending.append(route)
            else:
                route.continue_()

        self.page.route("**/", fragment)
        self.page.evaluate("dispatchEvent(new Event('focus'))")
        self.page.wait_for_timeout(200)
        self.assertEqual(len(pending), 1)
        self.page.get_by_role("button", name="订阅1：标记已付", exact=True).click()
        self.assertNotEqual(
            self.scheduler.get_dashboard(self.database.get_config())["category_groups"][0][
                "subscription_items"
            ][0]["cycle_state"],
            "paid",
        )
        pending[0].fulfill(response=pending[0].fetch())
        expect(
            self.page.get_by_role("button", name="订阅1：已付，点击撤销", exact=True)
        ).to_be_visible()

    def test_concurrent_unauthorized_requests_share_dialog(self):
        self.navigate("设置")
        pending = []
        self.page.route("**/api/configuration", lambda route: pending.append(route))
        self.page.evaluate("""() => {
            window.modalCalls = 0;
            const original = HTMLDialogElement.prototype.showModal;
            HTMLDialogElement.prototype.showModal = function() {
                window.modalCalls++;
                return original.call(this);
            };
            document.querySelector('#export').click();
            document.querySelector('#export').click();
        }""")
        self.page.wait_for_timeout(100)
        self.assertEqual(len(pending), 2)
        self.page.get_by_label("时区", exact=True).fill("UTC")
        for route in pending:
            route.fulfill(status=401, json={"error": "请登录"})
        expect(self.page.locator("#reauth article")).to_be_visible()
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate("window.modalCalls"), 1)
        self.page.keyboard.press("Escape")
        expect(self.page.get_by_label("时区", exact=True)).to_have_value("UTC")

    def test_refresh_rejects_stale_renewal_state(self):
        pending = []
        writes = []
        self.page.route("**/", lambda route: pending.append(route))
        self.page.route("**/api/renewal-status", lambda route: writes.append(route))
        self.page.evaluate("dispatchEvent(new Event('focus'))")
        self.page.wait_for_timeout(200)
        self.assertEqual(len(pending), 1)
        button = self.page.get_by_role("button", name="订阅1：标记已付", exact=True)
        state = button.evaluate(
            "el => ({subscription_id:el.dataset.id, payment_date:el.dataset.payment, renewal_date:el.dataset.renewal, renewed:true})"
        )
        self.assertTrue(self.api.put("/api/renewal-status", headers=HEADERS, data=state).ok)
        button.click()
        pending[0].fulfill(response=pending[0].fetch())
        expect(self.page.get_by_text("订阅状态已更新，请重新操作", exact=True)).to_be_visible()
        expect(
            self.page.get_by_role("button", name="订阅1：已付，点击撤销", exact=True)
        ).to_be_enabled()
        self.assertEqual(writes, [])

    def test_successful_renewal_survives_failed_refresh(self):
        page = self.page
        writes, refreshes = [], []

        def write(route):
            writes.append(route.request.post_data_json)
            route.continue_()

        def refresh(route):
            refreshes.append(route.request.url)
            if len(refreshes) == 1:
                route.fulfill(status=503, body="offline")
            else:
                route.continue_()

        page.route("**/api/renewal-status", write)
        page.route("**/", refresh)
        button = page.get_by_role("button", name="订阅1：标记已付", exact=True)
        button.click()
        paid = page.get_by_role("button", name="订阅1：已付，点击撤销", exact=True)
        expect(paid).to_be_enabled()
        expect(paid).to_be_focused()
        expect(page.locator("#feedback")).to_be_hidden()
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(refreshes), 0)
        self.assertTrue(writes[0]["renewed"])
        self.assertEqual(
            self.scheduler.get_dashboard(self.database.get_config())["category_groups"][0][
                "subscription_items"
            ][0]["cycle_state"],
            "paid",
        )
        page.evaluate("dispatchEvent(new Event('focus'))")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "stale")
        expect(paid).to_be_visible()
        expect(paid).to_be_focused()
        expect(page.locator("#feedback")).to_be_hidden()
        page.evaluate("dispatchEvent(new Event('focus'))")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "fresh")
        expect(paid).to_be_visible()
        expect(paid).to_be_focused()
        self.assertEqual(len(writes), 1)

    def test_background_refresh_focus_matches_billing_period(self):
        for attribute in (None, "data-payment", "data-renewal"):
            with self.subTest(attribute=attribute):
                self.page.goto("/")
                button = self.page.get_by_role("button", name="订阅1：标记已付", exact=True)
                original = button.get_attribute(attribute) if attribute else None

                def refresh(route):
                    response = route.fetch()
                    markup = response.text()
                    if attribute:
                        markup = markup.replace(
                            f'{attribute}="{original}"', f'{attribute}="2099-01-01"'
                        )
                    route.fulfill(response=response, body=markup)

                self.page.route("**/", refresh)
                button.focus()
                self.page.evaluate("dispatchEvent(new Event('focus'))")
                if attribute:
                    expect(button).to_have_attribute(attribute, "2099-01-01")
                    expect(button).not_to_be_focused()
                else:
                    # A replacement, rather than an unchanged DOM, must retain focus.
                    self.page.wait_for_timeout(250)
                    expect(button).to_be_focused()
                self.page.unroute("**/", refresh)

    def test_failed_logout_preserves_unsaved_protection(self):
        self.navigate("设置")
        self.page.get_by_label("时区", exact=True).fill("UTC")
        self.page.route(
            "**/api/auth/logout",
            lambda route: route.fulfill(status=502, json={"error": "退出失败"}),
        )
        self.page.get_by_role("button", name="退出登录", exact=True).click()
        self.page.get_by_role("button", name="放弃更改", exact=True).click()
        expect(self.page.get_by_text("退出失败", exact=True)).to_be_visible()
        expect(self.page.get_by_label("时区", exact=True)).to_have_value("UTC")
        self.page.get_by_role("link", name="概览", exact=True).click()
        expect(self.page.get_by_role("alertdialog").locator("article")).to_be_visible()

    def test_duplicate_renewal_and_save_do_not_submit_twice(self):
        routes = []
        self.page.route("**/api/renewal-status", lambda route: routes.append(route))
        self.page.get_by_role("button", name="订阅1：标记已付", exact=True).click()
        self.page.evaluate(
            "document.querySelector('.renew').dispatchEvent(new MouseEvent('click',{bubbles:true}))"
        )
        self.assertEqual(len(routes), 1)
        routes[0].fulfill(response=routes[0].fetch())
        expect(
            self.page.get_by_role("button", name="订阅1：已付，点击撤销", exact=True)
        ).to_be_visible()
        self.navigate("设置")
        self.page.get_by_label("时区", exact=True).fill("UTC")
        routes.clear()
        self.page.route("**/api/settings", lambda route: routes.append(route))
        self.page.get_by_role("button", name="保存", exact=True).click()
        self.page.locator("#settings-form").evaluate(
            "form => form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}))"
        )
        self.assertEqual(len(routes), 1)
        routes[0].fulfill(response=routes[0].fetch())
        expect(self.page.get_by_text("未保存", exact=True)).to_be_hidden()

    def test_mobile_dark_keyboard_validation_and_xss(self):
        self.page.set_viewport_size({"width": 375, "height": 812})
        self.page.emulate_media(color_scheme="dark")
        self.navigate("订阅")
        row = self.page.get_by_role("group", name="订阅1", exact=True)
        row.get_by_label("名称", exact=True).fill('<img src=x onerror="window.xss=1">')
        self.save()
        self.navigate("概览")
        expect(
            self.page.get_by_role("heading", name='<img src=x onerror="window.xss=1">', exact=True)
        ).to_be_visible()
        self.assertIsNone(self.page.evaluate("window.xss"))
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.navigate("设置")
        self.page.get_by_label("提前提醒天数", exact=True).fill("366")
        self.assertFalse(
            self.page.locator("#settings-form").evaluate("form => form.checkValidity()")
        )
        self.page.get_by_role("link", name="概览", exact=True).click()
        dialog = self.page.get_by_role("alertdialog")
        expect(dialog.get_by_role("button", name="继续编辑", exact=True)).to_be_focused()
        self.page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="放弃更改", exact=True)).to_be_focused()
        self.page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="继续编辑", exact=True)).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(dialog).not_to_have_attribute("open", "")

    def test_observable_state_machines_across_pages(self):
        page = self.page
        expect(page.locator("body")).to_have_attribute("data-auth-state", "authenticated")
        expect(page.locator("#dashboard")).to_have_attribute("data-dashboard-state", "idle")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "fresh")

        # 1-RTT renewal update + background 503 stale -> 304 fresh recovery.
        statuses = []

        def stale_then_304(route):
            if len(statuses) == 0:
                statuses.append(503)
                route.fulfill(status=503, body="offline")
            else:
                resp = route.fetch()
                statuses.append(resp.status)
                route.fulfill(response=resp)

        page.route("**/", stale_then_304)
        page.get_by_role("button", name="订阅1：标记已付", exact=True).click()
        expect(page.locator("article.subscription").first).to_have_attribute(
            "data-cycle-state", "paid"
        )
        expect(page.locator("#dashboard")).to_have_attribute("data-dashboard-state", "idle")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "fresh")
        page.evaluate("dispatchEvent(new Event('focus'))")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "stale")
        page.evaluate("dispatchEvent(new Event('focus'))")
        expect(page.locator("#dashboard")).to_have_attribute("data-sync-state", "fresh")
        self.assertEqual(statuses, [503, 304])
        page.unroute("**/", stale_then_304)

        # Subscriptions validation error stays in error state (no reload button) and clears on edit.
        self.navigate("订阅")
        form = page.locator("#management")
        expect(form).to_have_attribute("data-form-state", "clean")
        page.get_by_label("名称", exact=True).first.fill("本地草稿")
        expect(form).to_have_attribute("data-form-state", "dirty")
        page.route(
            "**/api/subscription-groups",
            lambda route: route.fulfill(
                status=400, json={"error": "校验失败", "code": "validation_error"}
            ),
        )
        page.get_by_role("button", name="保存", exact=True).click()
        expect(form).to_have_attribute("data-form-state", "error")
        expect(page.get_by_text("校验失败", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="重新加载", exact=True)).to_be_hidden()
        page.unroute("**/api/subscription-groups")
        page.get_by_label("名称", exact=True).first.fill("订阅1")
        expect(form).to_have_attribute("data-form-state", "clean")
        expect(page.get_by_text("校验失败", exact=True)).to_be_hidden()

        # Expired session error clears after reauthentication on form page.
        self.navigate("设置")
        settings_form = page.locator("#settings-form")
        expect(settings_form).to_have_attribute("data-form-state", "clean")
        page.get_by_label("时区", exact=True).fill("UTC")
        expect(settings_form).to_have_attribute("data-form-state", "dirty")
        expect(page.locator("#import")).to_be_disabled()
        expect(page.locator("#import")).to_have_attribute("title", "请先保存或放弃当前未保存的更改")
        self.context.clear_cookies()
        page.get_by_role("button", name="保存", exact=True).click()
        expect(page.locator("body")).to_have_attribute("data-auth-state", "prompting")
        expect(settings_form).to_have_attribute("data-form-state", "error")
        dialog = page.locator("#reauth")
        dialog.get_by_label("重新登录密码", exact=True).fill(PASSWORD)
        dialog.get_by_role("button", name="登录", exact=True).click()
        expect(page.locator("body")).to_have_attribute("data-auth-state", "authenticated")
        expect(settings_form).to_have_attribute("data-form-state", "dirty")
        expect(page.get_by_text("请重新登录后保存", exact=True)).to_be_hidden()
        self.save()
        expect(settings_form).to_have_attribute("data-form-state", "clean")
        expect(page.locator("#import")).to_have_attribute("title", "")

    def test_multi_tab_renewal_detects_concurrent_edit_and_syncs(self):
        page = self.page
        initial_etag = page.locator("#dashboard").get_attribute("data-etag")
        self.assertTrue(initial_etag)

        # Simulate another tab adding a subscription before this tab refreshes.
        groups = self.api.get("/api/subscription-groups").json()
        groups["categories"][0]["subscriptions"].append(
            {
                "id": "e" * 32,
                "name": "并发新增",
                "category": groups["categories"][0]["name"],
                "billing_cycle": "month",
                "payment_date": groups["categories"][0]["subscriptions"][0]["payment_date"],
                "amount": 19,
                "currency": "CNY",
                "notify_enabled": True,
            }
        )
        self.assertTrue(self.api.put("/api/subscription-groups", headers=HEADERS, data=groups).ok)

        page.get_by_role("button", name="订阅1：标记已付", exact=True).click()
        expect(page.get_by_role("heading", name="并发新增", exact=True)).to_be_visible()
        expect(page.locator("article.subscription").first).to_have_attribute(
            "data-cycle-state", "paid"
        )
        self.assertNotEqual(page.locator("#dashboard").get_attribute("data-etag"), initial_etag)

    def test_multi_interval_subscription_edit_and_dashboard_layout(self):
        self.navigate("订阅")
        row = self.page.get_by_role("group", name="订阅1", exact=True)
        row.get_by_label("周期数", exact=True).fill("3")
        row.get_by_label("计费周期", exact=True).select_option("year")
        row.get_by_label("金额", exact=True).fill("300")
        self.save()
        self.page.reload()
        reloaded = self.page.get_by_role("group", name="订阅1", exact=True)
        expect(reloaded.get_by_label("周期数", exact=True)).to_have_value("3")
        expect(reloaded.get_by_label("计费周期", exact=True)).to_have_value("year")

        self.navigate("概览")
        first_card = self.page.locator("article.subscription").first
        expect(first_card).to_contain_text("/ 3 年")
        expect(first_card).to_contain_text("年均")
        for width in (320, 375, 1440):
            for theme in ("light", "dark"):
                with self.subTest(width=width, theme=theme):
                    self.page.set_viewport_size({"width": width, "height": 900})
                    self.page.emulate_media(color_scheme=theme)
                    self.assertTrue(
                        self.page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    )

    def test_tabs_share_logo_title_and_content_alignment(self):
        for width, height in ((1440, 900), (375, 812)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                metrics = {}
                for tab, path in (
                    ("home", "/"),
                    ("subscriptions", "/?page=subscriptions"),
                    ("settings", "/?page=settings"),
                ):
                    self.page.goto(path)
                    self.assertTrue(
                        self.page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    )
                    metrics[tab] = {
                        selector: self.page.locator(selector).bounding_box()
                        for selector in (".brand", "h1", "main")
                    }
                baseline = metrics["home"]
                for tab in ("subscriptions", "settings"):
                    for selector, keys in (
                        (".brand", ("x", "y")),
                        ("h1", ("x", "y")),
                        ("main", ("x", "width")),
                    ):
                        for key in keys:
                            self.assertAlmostEqual(
                                metrics[tab][selector][key],
                                baseline[selector][key],
                                places=1,
                                msg=f"{tab} {selector}.{key} differs from home",
                            )


if __name__ == "__main__":
    import logging

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main()
