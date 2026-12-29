from __future__ import annotations

import base64
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from fastapi import FastAPI
from support_backend import SupportStore
from support_backend.dashboard import create_dashboard_router

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )

class Step5EndToEndRouteTestsUserAdminRoutes(_Step5EndToEndRouteTestsSupport):
    def test_cookie_login_rbac_user_management_and_immediate_revocation(self):
        # Browser GET without auth redirects to login page
        redir = self.client.request("GET", "/dashboard/librarian", headers={"accept": "text/html"})
        self.assertEqual(redir.status_code, 303)
        self.assertIn("/dashboard/login?next=", redir.headers["location"])

        # Login as env bootstrap admin
        admin_cookie = self._login("admin", "admin-secret-password")

        # Create a read-only librarian
        create_ro = self.client.request(
            "POST",
            "/dashboard/admin/users/create",
            body=urlencode(
                [
                    ("username", "alice_ro"),
                    ("display_name", "爱丽丝"),
                    ("password", "alice-pass-123"),
                    ("role", "librarian"),
                    ("perm", "view_workbench"),
                ]
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(create_ro.status_code, 303)
        self.assertIn("result=created", create_ro.headers["location"])

        # Alice logs in via web form
        alice_cookie = self._login("alice_ro", "alice-pass-123")
        wb = self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie})
        self.assertEqual(wb.status_code, 200)
        self.assertIn("爱丽丝", wb.text)
        # Cannot access admin or presets or reply
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": alice_cookie}).status_code,
            403,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/presets", headers={"cookie": alice_cookie}).status_code,
            403,
        )
        self.assertEqual(
            self.client.request(
                "POST",
                "/dashboard/librarian/cases/1/reply",
                body=urlencode({"reply_text": "hello"}).encode(),
                headers={**self.same_origin, "cookie": alice_cookie},
            ).status_code,
            403,
        )

        # Admin disables Alice -> Alice's active session immediately becomes invalid
        disable = self.client.request(
            "POST",
            "/dashboard/admin/users/alice_ro/update",
            body=urlencode({"display_name": "爱丽丝", "role": "librarian", "is_active": "0"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(disable.status_code, 303)
        after_disable = self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie})
        self.assertEqual(after_disable.status_code, 401)

    def test_delete_user_revokes_access_and_preserves_history(self):
        self.store.create_dashboard_user(username="alice", password="alice-password")
        alice_cookie = self._login("alice", "alice-password")
        admin_cookie = self._login("admin", "admin-secret-password")
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO preset_drafts(created_by, created_at_epoch, created_at_utc, "
                "updated_at_epoch, updated_at_utc) VALUES ('alice', 1, 'then', 1, 'then')"
            )
        target = "/dashboard/admin/users/alice/delete"
        confirmed = urlencode({"confirm": "yes"}).encode()
        denied = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": alice_cookie})
        self.assertEqual(denied.status_code, 403)
        csrf = self.client.request("POST", target, body=confirmed, headers={"cookie": admin_cookie})
        self.assertEqual(csrf.status_code, 403)
        missing = self.client.request("POST", target, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=invalid", missing.headers["location"])
        self.assertIsNotNone(self.store.get_dashboard_user("alice"))

        deleted = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=deleted", deleted.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("alice"))
        self.assertNotIn("alice", [user["username"] for user in self.store.list_dashboard_users()])
        self.assertIsNone(self.store.verify_dashboard_user("alice", "alice-password"))
        self.assertEqual(self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie}).status_code, 401)
        self.assertFalse(self.store.set_dashboard_user_password("alice", "new-password"))
        self.assertIsNone(self.store.update_dashboard_user("alice", is_active=True))
        self.assertEqual(self.store._conn.execute("SELECT created_by FROM preset_drafts").fetchone()[0], "alice")
        tombstone = self.store._conn.execute(
            "SELECT password_hash, deleted_at_utc, deleted_by FROM dashboard_users WHERE username = 'alice'"
        ).fetchone()
        self.assertEqual(tombstone["password_hash"], "")
        self.assertTrue(tombstone["deleted_at_utc"])
        self.assertEqual(tombstone["deleted_by"], "admin")
        repeated = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=not-found", repeated.headers["location"])
        recreated = self.client.request(
            "POST", "/dashboard/admin/users/create",
            body=urlencode({"username": "alice", "password": "new-password", "role": "librarian"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertIn("result=duplicate", recreated.headers["location"])

    def test_delete_self_and_last_admin_are_protected(self):
        self.store.create_dashboard_user(username="sole_admin", password="sole-password", role="admin")
        self.assertEqual(
            self.store.delete_dashboard_user("sole_admin", operator="sole_admin", has_bootstrap_admin=True),
            "self-protected",
        )
        self.assertEqual(
            self.store.delete_dashboard_user("sole_admin", operator="other", has_bootstrap_admin=False),
            "last-admin",
        )
        self.assertTrue(self.store.get_dashboard_user("sole_admin")["is_active"])
        self.store.create_dashboard_user(username="librarian", password="lib-password")
        admin_cookie = self._login("admin", "admin-secret-password")
        protected = self.client.request(
            "POST", "/dashboard/admin/users/librarian/delete",
            body=urlencode({"confirm": "yes"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertIn("result=reserved", protected.headers["location"])
        self.assertIsNotNone(self.store.get_dashboard_user("librarian"))

    def test_concurrent_admin_demotion_and_disable_preserve_last_admin(self):
        first, second = "first_admin", "second_admin"
        cookies = {}
        for username in (first, second):
            self.store.create_dashboard_user(
                username=username, password="test-admin-password", role="admin", display_name=username
            )
            token = self.store.create_dashboard_session(username, "admin", ttl_seconds=600)
            cookies[username] = f"library_dashboard_session={token}"

        barrier = threading.Barrier(2, timeout=5)

        def update(store, operator, target, role, active):
            app = FastAPI()
            app.include_router(create_dashboard_router(
                admin_password="",
                librarian_password="test-librarian-password",
                public_origin="https://dashboard.example",
            ))
            app.state.support_pipeline = SimpleNamespace(store=store)
            update_user = store.update_dashboard_user

            def sync_update(*args, **kwargs):
                # Both requests reach the write boundary before either can change the accounts.
                barrier.wait()
                return update_user(*args, **kwargs)

            with patch.object(store, "update_dashboard_user", side_effect=sync_update):
                response = _CookieASGIClient(app).request(
                    "POST",
                    f"/dashboard/admin/users/{target}/update",
                    body=urlencode({"role": role, "is_active": active, "display_name": "Changed"}).encode(),
                    headers={**self.same_origin, "cookie": cookies[operator]},
                )
                return response

        with SupportStore(self.store.db_path, clock=lambda: self.now[0]) as other:
            with ThreadPoolExecutor(max_workers=2) as executor:
                demote = executor.submit(update, self.store, first, second, "librarian", "1")
                disable = executor.submit(update, other, second, first, "admin", "0")
                responses = {second: demote.result(timeout=10), first: disable.result(timeout=10)}

        for response in responses.values():
            self.assertEqual(response.status_code, 303)
        results = {user: urlsplit(response.headers["location"]).query for user, response in responses.items()}
        self.assertCountEqual(results.values(), ["result=updated", "result=last-admin"])
        for username, result in results.items():
            user = self.store.get_dashboard_user(username)
            session = self.store.get_dashboard_session(cookies[username].split("=", 1)[1])
            if result == "result=last-admin":
                self.assertEqual((user["role"], user["is_active"], user["display_name"]), ("admin", True, username))
                self.assertIsNotNone(session)
            else:
                expected = ("librarian", True) if username == second else ("admin", False)
                self.assertEqual((user["role"], user["is_active"], user["display_name"]), (*expected, "Changed"))
                self.assertIsNone(session)

    def test_environment_admin_remains_available_when_database_admins_are_disabled(self):
        self.store.create_dashboard_user(
            username="admin", password="legacy-password", role="admin", is_active=False
        )
        self.store.create_dashboard_user(username="sole_admin", password="sole-password", role="admin")
        basic = base64.b64encode(b"admin:admin-secret-password").decode("ascii")
        headers = {**self.same_origin, "authorization": f"Basic {basic}"}
        disable = urlencode({"role": "admin", "is_active": "0"}).encode()
        response = self.client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=disable,
            headers=headers,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=updated", response.headers["location"])
        self.assertFalse(self.store.get_dashboard_user("sole_admin")["is_active"])
        cookie = self._login("admin", "admin-secret-password")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin/users", headers={"cookie": cookie}).status_code,
            200,
        )

if __name__ == "__main__":
    unittest.main()
