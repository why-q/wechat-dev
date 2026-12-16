"""Workbench queues stay navigable and scoped beyond the old row caps."""

import json
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from tests.test_dashboard import _ASGIClient, _basic_auth


_NOW = 1_796_100_000.0
_PASSWORD = "workbench-test-password"
_WORKBENCH = "/dashboard/librarian"
_FRAGMENT = f"{_WORKBENCH}/lists-fragment"
_POLL = "/dashboard/notifications/poll"


def _case_ids(html):
    return [int(value) for value in re.findall(r'\bid="case-(\d+)"', html)]


class LibrarianQueueLimitsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SupportStore(Path(tmp.name) / "support.sqlite", clock=lambda: _NOW)
        self.addCleanup(self.store.close)
        self.store.create_dashboard_user(username="desk", password=_PASSWORD, department="circulation")
        self.store.create_dashboard_user(
            username="tech", password=_PASSWORD, department="technology",
            permissions=[PERM_VIEW_WORKBENCH],
        )
        app = FastAPI()
        app.state.support_pipeline = SupportPipeline(self.store)
        app.include_router(create_dashboard_router(admin_password=_PASSWORD, public_origin="https://dashboard.example"))
        self.client = _ASGIClient(app)

    def request(self, path, *, method="GET", user="desk", **kwargs):
        return self.client.request(
            method,
            path,
            headers={
                "authorization": _basic_auth(user, _PASSWORD),
                "origin": "https://dashboard.example",
                "content-type": "application/x-www-form-urlencoded",
            },
            **kwargs,
        )

    def create_case(self, name, *, kind="staff_todo", age=3600):
        case = self.store.create_staff_case(
            account_id="library", reader_id=f"reader-{name}", summary=name,
            case_kind=kind, now_epoch=_NOW - age,
        )
        return case.case_id

    def request_json(self, path, *, user="desk"):
        return json.loads(self.request(path, user=user).text)

    def test_open_queue_totals_pages_and_notification_targets(self):
        urgent = [self.create_case(f"urgent-{i}", kind="emergency") for i in range(100)]
        ordinary = [self.create_case(f"ordinary-{i}") for i in range(499)]
        foreign = self.create_case("private-foreign-department", kind="emergency", age=7200)
        self.store.transfer_staff_case(
            foreign, expected_department="circulation", target_department="technology", actor="desk",
        )
        after_id = self.request_json(_POLL)["latest_id"]
        urgent.append(self.create_case("last-urgent", kind="emergency"))
        ordinary.append(self.create_case("wait-is-exactly-thirty", age=1800))
        ordinary.append(self.create_case("last-ordinary", age=1799))

        analytics = self.store.dashboard_librarian_analytics(department="circulation")
        self.assertEqual(analytics["open_counts"], {"total": 602, "emergency": 101, "staff_todo": 501})
        self.assertEqual(analytics["wait_buckets"], {"emergency": 101, "over_60m": 499, "m30_60": 1, "under_30m": 1})
        self.assertEqual(analytics["longest_wait"]["summary"], "urgent-0")

        options = "view=cases&show=all&inbox_filter=hide_replied&page_size=5"
        page1 = self.request_json(f"{_FRAGMENT}?{options}&only=queue")
        self.assertEqual(page1["open_total"], 602)
        self.assertEqual(_case_ids(page1["urgent_html"]), urgent[:5])
        self.assertEqual(_case_ids(page1["queue_html"]), ordinary[:5])
        self.assertIn("第 1 / 21 页（共 101 条）", page1["urgent_html"])
        self.assertIn("第 1 / 101 页（共 501 条）", page1["queue_html"])

        page2 = self.request_json(f"{_FRAGMENT}?{options}&only=queue&emergency_page=2&cases_page=2")
        self.assertEqual(_case_ids(page2["urgent_html"]), urgent[5:10])
        self.assertEqual(_case_ids(page2["queue_html"]), ordinary[5:10])
        last = self.request_json(f"{_FRAGMENT}?{options}&only=queue&emergency_page=999&cases_page=999")
        self.assertEqual(_case_ids(last["urgent_html"]), urgent[-1:])
        self.assertEqual(_case_ids(last["queue_html"]), ordinary[-1:])
        self.assertEqual((last["cases_page"], last["emergency_page"], last["closed_page"]), (101, 21, 1))
        self.assertIn("第 21 / 21 页（共 101 条）", last["urgent_html"])
        self.assertIn("第 101 / 101 页（共 501 条）", last["queue_html"])
        self.assertIn(f'href="{_WORKBENCH}?{options}&cases_page=101&emergency_page=20"', last["urgent_html"])

        poll = self.request_json(f"{_POLL}?after_id={after_id}")
        self.assertEqual(poll["open_count"], 602)
        self.assertEqual(poll["emergency_count"], 101)
        self.assertEqual(poll["todo_count"], 501)
        alerts = {item["case_id"]: item["target_url"] for item in poll["items"]}
        for target, visible in ((urgent[-1], [urgent[-1], *ordinary[:5]]), (ordinary[-1], [*urgent[:5], ordinary[-1]])):
            target_url = urlsplit(alerts[target])
            self.assertEqual(parse_qs(target_url.query)["focus_case"], [str(target)])
            self.assertEqual(target_url.fragment, f"case-{target}")
            focused = self.request(f"{target_url.path}?{target_url.query}&page_size=5#{target_url.fragment}")
            self.assertEqual(focused.status_code, 200)
            self.assertEqual(_case_ids(focused.text), visible)
            self.assertIn('待办工单 <span class="view-tab-count">602</span>', focused.text)
            self.assertNotIn("private-foreign-department", focused.text)

        denied = self.request(alerts[urgent[-1]], user="tech")
        self.assertEqual(_case_ids(denied.text), [foreign])
        self.assertIn('待办工单 <span class="view-tab-count">1</span>', denied.text)
        self.assertNotIn("last-urgent", denied.text)
        self.assertNotIn(f'action="{_WORKBENCH}/cases/{foreign}/close"', denied.text)
        self.assertEqual(self.request_json(_POLL, user="tech")["open_count"], 1)

        # Closing the only item on the last page should preserve the other queue and clamp this one.
        result = self.request(
            f"{_WORKBENCH}/cases/{urgent[-1]}/close", method="POST",
            body=urlencode({
                "view": "cases", "show": "all", "inbox_filter": "hide_replied", "page_size": "5",
                "emergency_page": "21", "cases_page": "101",
                "confirm": "yes",
            }).encode(),
        )
        self.assertEqual(result.status_code, 303)
        redirect = result.headers["location"]
        redirect_params = parse_qs(urlsplit(redirect).query)
        self.assertEqual(redirect_params["result"], ["closed"])
        self.assertEqual(redirect_params["emergency_page"], ["21"])
        after_close = self.request(redirect)
        self.assertIn("第 20 / 20 页（共 100 条）", after_close.text)
        self.assertIn(f'id="case-{ordinary[-1]}"', after_close.text)
        self.assertIn('待办工单 <span class="view-tab-count">601</span>', after_close.text)

    def test_closed_queue_counts_replied_closed_ignored_and_locates_resolved_alert(self):
        replied = [self.create_case(f"replied-{i}") for i in range(201)]
        for cid in replied:
            self.store.mark_staff_case_replied(cid, "already replied")
        ignored = self.create_case("ignored-ticket")
        self.store.ignore_staff_case(ignored)
        closed = [self.create_case(f"closed-{i}") for i in range(300)]
        for cid in closed:
            self.store.close_staff_case(cid)
        options = "view=cases&page_size=100&only=queue"

        default = self.request_json(f"{_FRAGMENT}?{options}")
        self.assertEqual(_case_ids(default["queue_html"]), [])
        first = self.request_json(f"{_FRAGMENT}?{options}&show=all")
        self.assertIn("第 1 / 6 页（共 502 条）", first["queue_html"])
        self.assertEqual(_case_ids(first["queue_html"]), closed[-100:][::-1])
        middle = self.request_json(f"{_FRAGMENT}?{options}&show=all&closed_page=4")
        self.assertEqual(_case_ids(middle["queue_html"]), [ignored, *replied[-99:][::-1]])
        last = self.request_json(f"{_FRAGMENT}?{options}&show=all&closed_page=6")
        self.assertIn("第 6 / 6 页（共 502 条）", last["queue_html"])
        self.assertEqual(_case_ids(last["queue_html"]), replied[:2][::-1])

        target = replied[0]
        focused = self.request(f"{_WORKBENCH}?view=cases&page_size=100&focus_case={target}#case-{target}")
        self.assertEqual(_case_ids(focused.text), replied[:2][::-1])
        self.assertIn("第 6 / 6 页（共 502 条）", focused.text)


if __name__ == "__main__":
    unittest.main()
