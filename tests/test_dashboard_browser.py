"""Real Chromium against the disposable loopback demo, not the deployed dashboard."""

import importlib.util
import multiprocessing
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "docs" / "dashboard-demo"


def _serve_demo(listener, db_path):
    # Keep the demo's irreversible network audit hook and clean environment in its own process.
    os.environ.clear()
    sys.path.insert(0, str(DEMO))
    import serve

    sys.addaudithook(serve._offline)
    import uvicorn
    from support_backend import SupportStore

    serve.ORIGIN = f"http://127.0.0.1:{listener.getsockname()[1]}"
    with SupportStore(db_path) as store:
        config = uvicorn.Config(
            serve._create_app(store), loop="asyncio", ws="none", proxy_headers=False, log_level="warning",
        )
        uvicorn.Server(config).run(sockets=[listener])


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright 和 Chromium，运行说明见 README")
class DashboardBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        driver = cls.enterClassContext(sync_playwright())
        # Chromium's headless shell denies Notification.permission even after a browser grant.
        cls.browser = driver.chromium.launch(
            channel="chromium", args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.db_path = Path(self.enterContext(TemporaryDirectory())) / "demo.sqlite"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = multiprocessing.get_context("spawn").Process(target=_serve_demo, args=(listener, self.db_path))
            server.start()
            self.addCleanup(self.stop_server, server)

    @staticmethod
    def stop_server(server):
        server.terminate()
        server.join(5)
        if server.is_alive():
            server.kill()
            server.join()
        server.close()

    def test_desktop_dashboard(self):
        self.exercise_dashboard(1440, 900, mobile=False)

    def test_mobile_dashboard(self):
        self.exercise_dashboard(390, 844, mobile=True)

    def assert_layout(self, *controls):
        page = self.page
        self.assertEqual(page.evaluate("[innerWidth, innerHeight]"), self.viewport)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), self.viewport[0])
        for control in controls:
            control.wait_for(state="visible")
            page.wait_for_function("""el => {
                const r = el.getBoundingClientRect();
                const center = document.elementFromPoint(r.x + r.width/2, r.y + r.height/2);
                return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight
                    && r.width > 0 && r.height > 0 && el.contains(center);
            }""", arg=control.element_handle())

    def exercise_dashboard(self, width, height, *, mobile):
        from playwright.sync_api import expect

        self.viewport = [width, height]
        context = self.browser.new_context(
            viewport={"width": width, "height": height}, is_mobile=mobile, has_touch=mobile,
            color_scheme="light", service_workers="block",
        )
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(self.origin + "/")
                      else route.abort())
        context.grant_permissions(["notifications"], origin=self.origin)
        page = self.page = context.new_page()
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(self.origin + "/dashboard/login")
        user = page.locator('input[name="username"]')
        password = page.locator('input[name="password"]')
        login = page.get_by_role("button", name="登录工作台")
        self.assert_layout(user, password, login)
        user.fill("desk")
        password.fill("demo1234")
        login.click()
        page.wait_for_url("**/dashboard/librarian*")
        announcement = page.locator("#dashboard-ann-dialog")
        expect(announcement.get_by_text("期末延长开放期间的值班交接")).to_be_visible()
        dismiss = announcement.get_by_role("button", name="我知道了")
        self.assert_layout(dismiss)
        dismiss.click()
        expect(announcement).to_be_hidden()

        cases = page.locator('.view-tabs a[href*="view=cases"]')
        self.assert_layout(cases)
        menu = page.locator(".sidebar-open-btn")
        home = page.get_by_role("link", name="馆员工作台")
        if mobile:
            self.assert_layout(menu)
            menu.tap()
        dark = page.get_by_title("切换到黑夜模式")
        self.assert_layout(home, dark)
        background = "getComputedStyle(document.body).backgroundColor"
        light_color = page.evaluate(background)
        dark.click()
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        page.wait_for_function("before => getComputedStyle(document.body).backgroundColor !== before", arg=light_color)
        self.assertEqual(page.evaluate("Notification.permission"), "granted")
        toggle = page.locator("#dashboard-notif-toggle")
        expect(toggle).to_contain_text("通知已开启")
        page.locator("#dashboard-notif-test").click()
        toast = page.locator(".notif-toast").filter(has_text="测试已发送")
        expect(toast).to_be_visible()
        toast.get_by_role("button", name="关闭提醒").click()
        expect(toast).to_be_hidden()
        toggle.click()
        expect(toggle).to_contain_text("通知已暂停")
        if mobile:
            page.locator(".sidebar-collapse-btn").tap()
            expect(page.locator("#sidebar-toggle")).not_to_be_checked()
        # Sidebar interactions may leave the workbench vertically scrolled.
        cases.scroll_into_view_if_needed()
        self.assert_layout(cases)
        cases.click()
        case = page.locator(".queue-row").filter(has_text="扫描仪卡纸")
        case.locator("[data-history-reply]").click()
        self.reply_during_update()
        self.assertEqual(errors, [])

    def reply_during_update(self):
        from playwright.sync_api import expect
        from support_backend import SupportStore
        from support_backend.filters import FilterDecision

        page = self.page
        dialog = page.locator("#inbox-history-dialog")
        editor = dialog.get_by_role("textbox", name="回复读者消息")
        attach = dialog.locator(".reply-media-pick")
        send = dialog.get_by_role("button", name="发送微信回复")
        quota = dialog.locator(".inbox-history-reply-meta .badge")
        expect(quota).to_contain_text("0/5")
        self.assert_layout(editor, attach, send)
        draft = "请先停用扫描仪，参考附图。"
        editor.fill(draft)
        image = ROOT / "support_backend" / "assets" / "stu-logo-color.png"
        with page.expect_file_chooser() as chooser:
            attach.click()
        chooser.value.set_files(image)
        preview = dialog.get_by_text(image.name, exact=True)
        expect(preview).to_be_visible()
        expect(dialog.get_by_text("本次将消耗 2 条额度")).to_be_visible()
        editor.focus()
        followup = "扫描仪现在还亮着红灯。"
        with SupportStore(self.db_path) as store:
            event = store.ingest_event(
                {"to_user": "library-demo", "from_user": "demo-reader-scanner", "msg_id": "scanner-update",
                 "msg_type": "text", "content": followup, "create_time": str(int(store.now()))},
                FilterDecision(category="question", reason="dashboard_demo", normalized_text=followup),
            )
        # Only the page's own two-second poll may update the open conversation.
        new_message = dialog.locator(".inbox-history-item--reader").get_by_text(followup, exact=True)
        expect(new_message).to_be_visible()
        expect(new_message).to_be_in_viewport()
        expect(dialog.get_by_text("收到 1 条新消息")).to_be_visible()
        expect(dialog.locator('[name="reader_event_snapshot"]')).to_have_value(str(event.seq))
        expect(editor).to_have_value(draft)
        expect(editor).to_be_focused()
        self.assert_layout(editor, preview, attach, send)
        with page.expect_response("**/dashboard/media/*") as media:
            with page.expect_response("**/dashboard/librarian/cases/*/reply") as reply:
                send.click()
            self.assertTrue(reply.value.json()["ok"])
            page.locator(".feedback-dialog--success .feedback-dialog-ok").click()
            expect(dialog.locator(".inbox-history-item--staff").get_by_text(draft, exact=True)).to_be_visible()
            expect(quota).to_contain_text("2/5")
            dialog.get_by_role("button", name="查看大图").click()
        self.assertEqual(media.value.body(), image.read_bytes())
        full = page.locator("#media-lightbox-dialog img")
        full.evaluate("img => img.decode()")
        self.assert_layout(full)
        page.locator(".media-lightbox-close").click()
        expect(full).to_be_hidden()
