"""CAS self-check uses no workbench credentials or database in the diagnostic process."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from support_backend import cas
from support_backend.cas_diagnostic import create_app


_ORIGIN = "https://dashboard.example"
_PATH = "/dashboard/admin/sso-check"


class CasDiagnosticTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(_ORIGIN)), base_url=_ORIGIN)
        self.addAsyncCleanup(self.client.aclose)

    async def start(self):
        start = await self.client.get(_PATH + "/start")
        self.assertEqual(start.status_code, 303)
        location = urlsplit(start.headers["location"])
        self.assertEqual((location.scheme, location.netloc, location.path), ("https", "sso.stu.edu.cn", "/login"))
        service, = parse_qs(location.query)["service"]
        self.assertTrue(service.startswith(_ORIGIN + _PATH + "/callback?state="))
        nonce = start.cookies["__Host-stu_cas_check"]
        self.assertNotIn(nonce, service)
        for flag in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"):
            self.assertIn(flag, start.headers["set-cookie"])
        return service, {"x-diagnostic-nonce": nonce}

    async def test_only_original_browser_gets_escaped_result_once_without_ticket_url(self):
        service, headers = await self.start()
        _, other = await self.start()
        callback = service + "&ticket=ST-private"
        fields = [("cas:user", "staff.example"), ("<type>", "<script>bad()</script>")]
        with patch.object(cas, "diagnose_ticket", return_value=fields) as validate:
            for invalid, client in ((callback, {}), (callback, other), (callback + "&state=bad", headers)):
                rejected = await self.client.get(invalid, headers=client)
                self.assertEqual(rejected.headers["location"], _PATH + "?error=expired")
            validate.assert_not_called()
            response = await self.client.get(callback, headers=headers)
            self.assertEqual(response.headers["location"], _PATH + "/result")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            replay = await self.client.get(callback, headers=headers)
            self.assertEqual(replay.headers["location"], _PATH + "?error=expired")
            validate.assert_called_once_with(service, "ST-private")
        target = response.headers["location"]
        self.assertEqual((await self.client.get(target, headers=other)).status_code, 303)
        result = await self.client.get(target, headers=headers)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertIn("frame-ancestors 'none'", result.headers["content-security-policy"])
        self.assertIn("staff.example", result.text)
        self.assertIn("&lt;type&gt;", result.text)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", result.text)
        self.assertNotIn("ST-private", result.text)
        self.assertNotIn("library_dashboard_session", result.headers["set-cookie"])
        self.assertEqual((await self.client.get(target, headers=headers)).status_code, 303)

    async def test_missing_duplicate_invalid_and_unavailable_ticket_never_publish_result(self):
        for query, error in (("", "invalid"), ("&ticket=a&ticket=b", "invalid"),
                             ("&ticket=bad", "invalid"), ("&ticket=offline", "unavailable")):
            service, headers = await self.start()
            with patch.object(cas, "diagnose_ticket", return_value=None) as validate:
                if error == "unavailable":
                    validate.side_effect = cas.CasError("private response")
                response = await self.client.get(service + query, headers=headers)
                if query.count("ticket=") != 1:
                    validate.assert_not_called()
            self.assertEqual(response.headers["location"], _PATH + "?error=" + error)
            page = await self.client.get(response.headers["location"])
            self.assertIn('role="alert"', page.text)
            self.assertNotIn("private response", page.text)
            self.assertEqual((await self.client.get(_PATH + "/result", headers=headers)).status_code, 303)

    async def test_only_username_is_reported_without_inventing_attributes(self):
        service, headers = await self.start()
        with patch.object(cas, "diagnose_ticket", return_value=[("cas:user", "staff.example")]):
            result = await self.client.get(service + "&ticket=ST-ok", headers=headers, follow_redirects=True)
        self.assertIn("只有账号可展示", result.text)
        self.assertIn("cas:user", result.text)
        self.assertNotIn("所属单位", result.text)
