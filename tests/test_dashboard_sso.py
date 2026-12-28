"""Offline CAS round trips through the dashboard, using a disposable database."""

from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore, cas
from support_backend.dashboard import create_dashboard_router

try:
    from tests.test_announcements_routes import _ASGIClient, _extract_cookie_pairs
    from tests.test_cas import FakeConnection, FakeResponse, _response
except ImportError:
    from test_announcements_routes import _ASGIClient, _extract_cookie_pairs
    from test_cas import FakeConnection, FakeResponse, _response


_ORIGIN = "https://dashboard.example"
_LOGIN = "/dashboard/login"
_SSO = _LOGIN + "/sso"
_USERS = "/dashboard/admin/users"
_SESSION = "library_dashboard_session"
_CHALLENGE = "__Host-library_dashboard_sso"


class DashboardSSOTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SupportStore(Path(tmp.name) / "support.db")
        self.addCleanup(self.store.close)
        self.client = self._client(sso_enabled=True)

    def _client(self, **options):
        app = FastAPI()
        app.state.support_pipeline = SupportPipeline(self.store)
        app.include_router(create_dashboard_router(public_origin=_ORIGIN, admin_password="local-password", **options))
        return _ASGIClient(app)

    def _post(self, path, cookie="", **form):
        return self.client.request(
            "POST", path, body=urlencode(form).encode(),
            headers={"origin": _ORIGIN, "cookie": cookie, "content-type": "application/x-www-form-urlencoded"},
        )

    def _start(self, next_path=""):
        start = self.client.request("GET", _SSO + "?" + urlencode({"next": next_path}))
        self.assertEqual(start.status_code, 303)
        self.assertEqual(start.headers["cache-control"], "no-store")
        self.assertTrue(start.headers["location"].startswith("https://sso.stu.edu.cn/login?service="))
        service, = parse_qs(urlsplit(start.headers["location"]).query)["service"]
        self.assertTrue(service.startswith(_ORIGIN + _SSO + "/callback?state="))
        self.assertEqual(list(parse_qs(urlsplit(service).query)), ["state"])
        secret = _extract_cookie_pairs(start.set_cookies)[_CHALLENGE]
        self.assertNotIn(secret, service)
        for attr in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
            self.assertIn(attr, start.set_cookies[0])
        return service, f"{_CHALLENGE}={secret}"

    def _callback(self, service, cookie, query="ticket=ST-private"):
        separator = "&" if "?" in service else "?"
        return self.client.request("GET", service + separator + query, headers={"cookie": cookie})

    def _admin_cookie(self):
        login = self._post(_LOGIN, username="admin", password="local-password")
        return f"{_SESSION}={_extract_cookie_pairs(login.set_cookies)[_SESSION]}"

    def test_import_is_admin_only_and_bad_rows_do_not_partially_create_accounts(self):
        path = _USERS + "/import"
        admin = self._admin_cookie()
        line = "first@stu.edu.cn\t测试甲\t流通部"
        self.assertEqual(self._post(path, roster=line).status_code, 401)
        request = dict(body=urlencode({"roster": line}).encode(), headers={
            "origin": "https://other.example", "cookie": admin, "content-type": "application/x-www-form-urlencoded",
        })
        self.assertEqual(self.client.request("POST", path, **request).status_code, 403)
        self.assertEqual(self._client().request("POST", path, **request).status_code, 404)
        bad = self._post(path, admin, roster=line + "\nsecond@stu.edu.cn\t</textarea><script>\t未知部门")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("第 2 行", bad.text)
        self.assertIn("&lt;/textarea&gt;&lt;script&gt;", bad.text)
        self.assertEqual(self._post(path, admin, roster=line, role="admin").status_code, 400)
        self.assertEqual(self.store.list_dashboard_users(), [])

    def test_staff_sign_in_without_permissions_then_admin_grants_revokes_and_disables(self):
        admin = self._admin_cookie()
        path = _USERS + "/import"
        roster = "邮箱\t姓名\t部门\r\nFirst@STU.edu.cn\t测试甲\t流通部\r\nsecond@stu.edu.cn\t测试乙\t技术部"
        imported = self._post(path, admin, roster=roster)
        self.assertEqual(imported.status_code, 303)
        users = self.client.request("GET", imported.headers["location"], headers={"cookie": admin})
        self.assertIn("新增 2 人", users.text)
        self.assertIn("待授权", users.text)
        self.assertIn("first@stu.edu.cn", users.text)
        first, second = self.store.list_dashboard_users()
        username = first["username"]
        update = f"{_USERS}/{username}/update"
        self.assertNotIn(f'action="{_USERS}/{username}/password"', users.text)
        self.assertEqual(second["permissions"], [])
        xml = _response(
            '<cas:authenticationSuccess><cas:user>not-mail-prefix</cas:user>'
            '<cas:attributes><cas:email>first@stu.edu.cn</cas:email><cas:role>admin</cas:role>'
            '<cas:department>technology</cas:department></cas:attributes></cas:authenticationSuccess>'
        )
        with patch.object(cas, "HTTPSConnection", return_value=FakeConnection(FakeResponse(200, xml))):
            response = self._callback(*self._start("/dashboard/staff-feedback"))
        pending = "/dashboard/account/access"
        self.assertEqual(response.headers["location"], pending)
        cookies = _extract_cookie_pairs(response.set_cookies)
        self.assertNotIn("library_dashboard_login_announce", cookies)
        session = f"{_SESSION}={cookies[_SESSION]}"

        def get(url):
            return self.client.request("GET", url, headers={"cookie": session})

        page = get(pending)
        self.assertIn("测试甲", page.text)
        self.assertIn("等待分配权限", page.text)
        self.assertNotIn("测试乙", page.text)
        self.assertIn('action="/dashboard/logout"', page.text)
        self.assertEqual(get(_LOGIN + "?next=/dashboard/admin").headers["location"], pending)
        for url in (_USERS, "/dashboard/librarian", "/dashboard/presets", "/dashboard/announcements/feed",
                    "/dashboard/staff-feedback", "/dashboard/account/password", "/dashboard/notifications/poll"):
            with self.subTest(url=url):
                self.assertEqual(get(url).status_code, 403)
        self.assertEqual(self._post(update, session, role="admin").status_code, 403)
        self.assertEqual(self._post(path, session, roster=roster).status_code, 403)
        self.assertEqual(self._post(update, admin, perm="view_workbench").status_code, 303)
        self.assertEqual(get(pending).headers["location"], "/dashboard/librarian")
        workbench = get("/dashboard/librarian")
        self.assertEqual(workbench.status_code, 200)
        self.assertNotIn('href="/dashboard/account/password"', workbench.text)
        self.assertEqual(get(_USERS).status_code, 403)
        self.assertEqual(get("/dashboard/account/password").status_code, 403)
        repeated = self._post(path, admin, roster=roster.replace("流通部", "办公室"))
        self.assertIn("跳过已有邮箱 2 人", self.client.request(
            "GET", repeated.headers["location"], headers={"cookie": admin},
        ).text)
        self.assertEqual(self.store.get_dashboard_user(username)["department"], "circulation")
        self.assertEqual(get("/dashboard/librarian").status_code, 200)
        self.assertEqual(self._post(update, admin, role="librarian").status_code, 303)
        self.assertEqual(get("/dashboard/librarian").status_code, 403)
        self.assertIn("等待分配权限", get(pending).text)
        self._post(update, admin, is_active="0")
        self.assertEqual(get(pending).status_code, 401)
        self._post(path, admin, roster=roster)
        with patch.object(cas, "validate_ticket", return_value=("not-mail-prefix", "first@stu.edu.cn")):
            self.assertEqual(self._callback(*self._start()).headers["location"], _LOGIN + "?err=sso-denied")
        logs = repr(self.store.query_system_logs()["items"])
        self.assertIn("user.roster_imported", logs)
        for private in ("@stu.edu.cn", "测试甲", "测试乙", "not-mail-prefix"):
            self.assertNotIn(private, logs)

    def test_csv_roster_requires_first_login_department_choice_and_other_is_regular_department(self):
        admin = self._admin_cookie()
        import_path = _USERS + "/import"
        imported = self._post(import_path, admin, roster="Name,Email\n示例馆员,choose@stu.edu.cn")
        self.assertEqual(imported.status_code, 303)
        user = self.store.list_dashboard_users()[0]
        self.assertEqual(user["department"], None)
        self.assertEqual(user["display_name"], "示例馆员")
        self.assertEqual(user["sso_email"], "choose@stu.edu.cn")

        with patch.object(cas, "validate_ticket", return_value=("campus.choose", "choose@stu.edu.cn")):
            signed_in = self._callback(*self._start("/dashboard/librarian"))
        self.assertEqual(signed_in.headers["location"], "/dashboard/account/department")
        cookies = _extract_cookie_pairs(signed_in.set_cookies)
        session = f"{_SESSION}={cookies[_SESSION]}"
        department_page = self.client.request("GET", "/dashboard/account/department", headers={"cookie": session})
        self.assertEqual(department_page.status_code, 200)
        self.assertIn('value="other">其他</option>', department_page.text)
        self.assertIn("选择所属部门", department_page.text)
        self.assertNotIn("业务权限", department_page.text)

        invalid = self._post("/dashboard/account/department", session, department="not-a-department")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("请选择所属部门", invalid.text)
        saved = self._post("/dashboard/account/department", session, department="other")
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(saved.headers["location"], "/dashboard/account/access")
        refreshed = _extract_cookie_pairs(saved.set_cookies)
        new_session = f"{_SESSION}={refreshed[_SESSION]}"
        self.assertNotEqual(refreshed[_SESSION], cookies[_SESSION])
        access = self.client.request("GET", "/dashboard/account/access", headers={"cookie": new_session})
        self.assertEqual(access.status_code, 200)
        self.assertIn("已选择部门。请联系管理员分配工作台权限", access.text)

        username = user["username"]
        updated = self._post(f"{_USERS}/{username}/update", admin, perm="view_workbench")
        self.assertEqual(updated.status_code, 303)
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/access", headers={"cookie": new_session}).headers["location"],
            "/dashboard/librarian",
        )
        self.assertEqual(self.store.get_dashboard_user(username)["department"], "other")

    def test_disabling_sso_revokes_roster_access_without_blocking_local_admin(self):
        admin = self._admin_cookie()
        self._post(_USERS + "/import", admin, roster="staff@stu.edu.cn\t员工\t办公室")
        with patch.object(cas, "validate_ticket", return_value=("staff", "staff@stu.edu.cn")):
            signed_in = self._callback(*self._start())
        token = _extract_cookie_pairs(signed_in.set_cookies)[_SESSION]
        disabled = self._client()
        blocked = disabled.request("GET", "/dashboard/account/access", headers={"cookie": f"{_SESSION}={token}"})
        self.assertEqual(blocked.status_code, 401)
        self.assertIsNone(self.store.get_dashboard_session(token))
        self.assertEqual(disabled.request("GET", _USERS, headers={"cookie": admin}).status_code, 200)

    def test_same_school_domain_or_matching_prefix_does_not_authorize_unlisted_people(self):
        self._post(_USERS + "/import", self._admin_cookie(), roster="employee@stu.edu.cn\t测试员\t办公室")
        for email in (None, "other@stu.edu.cn", "employee@external.example"):
            with self.subTest(email=email), patch.object(cas, "validate_ticket", return_value=("employee", email)):
                response = self._callback(*self._start())
                self.assertEqual(response.headers["location"], _LOGIN + "?err=sso-denied")
                self.assertNotIn(_SESSION, _extract_cookie_pairs(response.set_cookies))
        self.assertIsNone(self.store.list_dashboard_users()[0]["sso_username"])

    def test_admin_binding_and_cas_round_trip_share_local_permissions_and_revocation(self):
        destination = "/dashboard/librarian?view=cases&show=all"
        page = self.client.request("GET", _LOGIN + "?" + urlencode({"next": destination}))
        self.assertIn('href="/dashboard/login/sso?next=/dashboard/librarian%3Fview%3Dcases%26show%3Dall"', page.text)
        admin = self._admin_cookie()
        created = self._post(
            _USERS + "/create", admin, username="staff_one", password="local-password", sso_username="Campus.One",
            department="circulation", perm="view_workbench",
        )
        self.assertEqual(created.headers["location"], _USERS + "?result=created")
        accounts = self.client.request("GET", _USERS, headers={"cookie": admin})
        self.assertIn('name="sso_username" value="campus.one"', accounts.text)
        duplicate = self._post(
            _USERS + "/create", admin, username="staff_two", password="local-password", sso_username="campus.one",
        )
        self.assertEqual(duplicate.headers["location"], _USERS + "?result=sso-invalid")
        self.assertIsNone(self.store.get_dashboard_user("staff_two"))
        invalid = self._post(_USERS + "/staff_one/update", admin, sso_username="other@invalid", role="admin")
        self.assertEqual(invalid.headers["location"], _USERS + "?result=sso-invalid")
        self.assertEqual(self.store.get_dashboard_user("staff_one")["role"], "librarian")

        service, cookie = self._start(destination)
        xml = _response("<cas:authenticationSuccess><cas:user>campus.one</cas:user></cas:authenticationSuccess>")
        connection = FakeConnection(FakeResponse(200, xml))
        with patch.object(cas, "HTTPSConnection", return_value=connection):
            result = self._callback(service, cookie, "ticket=ST-private&next=/dashboard/admin")
        self.assertEqual(parse_qs(urlsplit(connection.requests[0][1]).query), {"service": [service], "ticket": ["ST-private"]})
        self.assertEqual(result.headers["location"], destination)
        cookies = _extract_cookie_pairs(result.set_cookies)
        self.assertEqual(cookies["library_dashboard_login_announce"], "1")
        self.assertTrue(any(c.startswith(_CHALLENGE + "=") and "Max-Age=0" in c for c in result.set_cookies))
        session = f"{_SESSION}={cookies[_SESSION]}"
        self.assertEqual(self.store.get_dashboard_session(cookies[_SESSION])["username"], "staff_one")
        self.assertEqual(self.client.request("GET", _USERS, headers={"cookie": session}).status_code, 403)
        self.assertEqual(self._post(_USERS + "/staff_one/update", session, sso_username="other").status_code, 403)
        self.assertEqual(self._post(_USERS + "/staff_one/update", admin, sso_username="", perm="view_workbench").status_code, 303)
        self.assertIsNone(self.store.get_dashboard_session(cookies[_SESSION]))
        with patch.object(cas, "validate_ticket", return_value=("campus.one", None)):
            denied = self._callback(*self._start())
            self.assertEqual(denied.headers["location"], _LOGIN + "?err=sso-denied")
        logs = repr(self.store.query_system_logs()["items"])
        self.assertIn("auth.login_ok", logs)
        self.assertIn("auth.login_failed", logs)
        for private in ("ST-private", "campus.one", "Campus.One", urlsplit(service).query.split("=")[1]):
            self.assertNotIn(private, logs)

    def test_callback_requires_bound_unexpired_single_use_state_and_one_ticket(self):
        with patch.object(cas, "validate_ticket", return_value=None) as validate:
            service, cookie = self._start()
            other_service, other_cookie = self._start()
            for url, browser in ((service, ""), (service, other_cookie), (other_service, cookie),
                                 (service + "&state=second", cookie), (service.split("?")[0], cookie)):
                failed = self._callback(url, browser)
                self.assertEqual(failed.headers["location"], _LOGIN + "?err=sso-expired")
            for query in ("", "ticket=", "ticket=one&ticket=two", "ticket=%0a", "ticket=" + "x" * 1025):
                failed = self._callback(*self._start(), query)
                self.assertEqual(failed.headers["location"], _LOGIN + "?err=sso-expired")
            with patch("support_backend.dashboard.time", wraps=time) as clock:
                clock.monotonic.return_value = time.monotonic() + 301
                expired = self._callback(other_service, other_cookie)
                self.assertEqual(expired.headers["location"], _LOGIN + "?err=sso-expired")
            validate.assert_not_called()
            for _ in range(2):
                failed = self._callback(service, cookie)
                self.assertNotIn(_SESSION, _extract_cookie_pairs(failed.set_cookies))
                self.assertNotIn("ST-private", failed.headers["location"])
            validate.assert_called_once_with(service, "ST-private")

    def test_no_implicit_account_match_and_password_fallback_after_unavailable_cas(self):
        self.store.create_dashboard_user(username="unbound", password="local-password")
        with patch.object(cas, "validate_ticket", return_value=("unbound", "unbound@stu.edu.cn")):
            denied = self._callback(*self._start())
            self.assertEqual(denied.headers["location"], _LOGIN + "?err=sso-denied")
            self.assertNotIn(_SESSION, _extract_cookie_pairs(denied.set_cookies))
        with patch.object(cas, "validate_ticket", side_effect=cas.CasError("ST-private")):
            failed = self._callback(*self._start("/dashboard/presets"))
        self.assertEqual(failed.headers["location"], _LOGIN + "?err=sso-unavailable&next=/dashboard/presets")
        page = self.client.request("GET", failed.headers["location"])
        self.assertIn("使用工作台密码登录", page.text)
        self.assertNotIn("ST-private", repr(self.store.query_system_logs()["items"]))
        self.assertIn("汕头大学单点登录", self._post(_LOGIN, username="unbound", password="wrong").text)
        local = self._post(_LOGIN, username="unbound", password="local-password")
        self.assertIn(_SESSION, _extract_cookie_pairs(local.set_cookies))

    def test_permissions_clamp_next_and_active_session_cannot_be_replaced(self):
        self.store.create_dashboard_user(
            username="reviewer", password="local-password", sso_username="staff", permissions=["review_preset"],
        )
        with patch.object(cas, "validate_ticket", return_value=("staff", None)) as validate:
            for target in ("https://foreign.example/", "/dashboard/admin/users", _SSO, _SSO + "/callback"):
                response = self._callback(*self._start(target))
                self.assertEqual(response.headers["location"], "/dashboard/presets")
            service, cookie = self._start()
            local = self._post(_LOGIN, username="admin", password="local-password")
            admin = f"{_SESSION}={_extract_cookie_pairs(local.set_cookies)[_SESSION]}"
            validate.reset_mock()
            response = self._callback(service, f"{cookie}; {admin}")
            validate.assert_not_called()
            self.assertNotIn(_SESSION, _extract_cookie_pairs(response.set_cookies))

    def test_disabled_insecure_and_wrong_host_do_not_initiate_or_validate(self):
        disabled = self._client()
        self.assertNotIn("汕头大学单点登录", disabled.request("GET", _LOGIN).text)
        with patch.object(cas, "validate_ticket") as validate:
            for path in (_SSO, _SSO + "/callback?ticket=ST-private"):
                self.assertEqual(disabled.request("GET", path).status_code, 404)
                self.assertEqual(self.client.request("GET", path, scheme="http").status_code, 404)
                self.assertEqual(self.client.request("GET", path, headers={"host": "other.example"}).status_code, 404)
            validate.assert_not_called()

    def test_failed_validations_are_limited_separately_from_password_login(self):
        with patch.object(cas, "validate_ticket", return_value=None) as validate:
            for _ in range(10):
                self._callback(*self._start())
            limited = self._callback(*self._start())
            self.assertEqual(limited.headers["location"], _LOGIN + "?err=sso-limited")
            self.assertEqual(validate.call_count, 10)
        self.assertEqual(self._post(_LOGIN, username="admin", password="local-password").status_code, 303)
