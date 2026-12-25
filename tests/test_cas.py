"""Offline tests for the Shantou University CAS client."""

import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from support_backend import cas


_NS = "http://www.yale.edu/tp/cas"


def _response(result: str) -> bytes:
    return f'<cas:serviceResponse xmlns:cas="{_NS}">{result}</cas:serviceResponse>'.encode()


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
        self.length = len(body)

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        body, self.body = self.body[:size], self.body[size:]
        self.length -= len(body)
        return body


class FakeConnection:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, target: str) -> None:
        self.requests.append((method, target))

    def getresponse(self) -> FakeResponse:
        return self.response

    def close(self) -> None:
        pass


class CasTests(unittest.TestCase):
    def _validate(self, body: bytes, status: int = 200) -> tuple[str | None, FakeConnection]:
        connection = FakeConnection(FakeResponse(status, body))
        with patch.object(cas, "HTTPSConnection", return_value=connection) as connect:
            result = cas.validate_ticket("https://client.test/callback?a=1&b=2", "ST-1&x")
        connect.assert_called_once_with("sso.stu.edu.cn", timeout=5)
        return result, connection

    def _diagnose(self, body: bytes, status: int = 200) -> tuple[list[tuple[str, str]] | None, FakeConnection]:
        connection = FakeConnection(FakeResponse(status, body))
        with patch.object(cas, "HTTPSConnection", return_value=connection) as connect:
            result = cas.diagnose_ticket("https://client.test/callback", "ST-1")
        connect.assert_called_once_with("sso.stu.edu.cn", timeout=5)
        return result, connection

    def test_diagnose_returns_only_trimmed_account_without_attributes(self) -> None:
        body = _response(
            "<cas:authenticationSuccess><cas:user>  Stu:User  </cas:user>"
            "</cas:authenticationSuccess>"
        )
        result, connection = self._diagnose(body)
        self.assertEqual(result, [("cas:user", "Stu:User")])
        self.assertEqual(len(connection.requests), 1)

    def test_diagnose_preserves_attribute_values_and_order(self) -> None:
        body = _response(
            "<cas:authenticationSuccess><cas:user>stu</cas:user>"
            "<cas:attributes><cas:role>学生</cas:role><cas:role>助教</cas:role>"
            '<cas:attribute name="院系" value="计算机系"/>'
            '<cas:attribute name="班级"><cas:value>甲班</cas:value>'
            "<cas:value>乙班</cas:value></cas:attribute></cas:attributes>"
            "<cas:campus>汕头大学</cas:campus></cas:authenticationSuccess>"
        )
        result, _ = self._diagnose(body)
        self.assertEqual(
            result,
            [
                ("cas:user", "stu"),
                ("role", "学生"),
                ("role", "助教"),
                ("院系", "计算机系"),
                ("班级", "甲班"),
                ("班级", "乙班"),
                ("campus", "汕头大学"),
            ],
        )

    def test_diagnose_omits_sensitive_attribute_values(self) -> None:
        body = _response(
            "<cas:authenticationSuccess><cas:user>stu</cas:user><cas:attributes>"
            "<cas:role>教师</cas:role><cas:password>pw-secret</cas:password>"
            "<cas:sessionId>session-secret</cas:sessionId>"
            "<cas:proxyGrantingTicket>pgt-secret</cas:proxyGrantingTicket>"
            '<cas:attribute name="api_key" value="key-secret"/>'
            "</cas:attributes></cas:authenticationSuccess>"
        )
        result, _ = self._diagnose(body)
        self.assertEqual(result, [("cas:user", "stu"), ("role", "教师")])
        self.assertNotIn("pw-secret", repr(result))
        self.assertNotIn("session-secret", repr(result))
        self.assertNotIn("pgt-secret", repr(result))
        self.assertNotIn("key-secret", repr(result))

    def test_diagnose_failure_returns_no_attributes(self) -> None:
        body = _response(
            '<cas:authenticationFailure code="INVALID_TICKET">Rejected</cas:authenticationFailure>'
        )
        self.assertIsNone(self._diagnose(body)[0])

    def test_diagnose_rejects_deep_xml(self) -> None:
        nested = "<cas:deep>" * 34 + "value" + "</cas:deep>" * 34
        body = _response(
            "<cas:authenticationSuccess><cas:user>stu</cas:user>"
            f"{nested}</cas:authenticationSuccess>"
        )
        with self.assertRaises(cas.CasError):
            self._diagnose(body)

    def test_login_url_encodes_service_query(self) -> None:
        url = cas.login_url("https://client.test/callback?a=1&b=2")
        self.assertEqual(urlsplit(url).scheme, "https")
        self.assertEqual(urlsplit(url).netloc, "sso.stu.edu.cn")
        self.assertEqual(urlsplit(url).path, "/login")
        self.assertEqual(parse_qs(urlsplit(url).query), {"service": ["https://client.test/callback?a=1&b=2"]})

    def test_success_returns_trimmed_user_and_encodes_request(self) -> None:
        body = _response(
            "<cas:authenticationSuccess><cas:user>  Stu:User  </cas:user>"
            "</cas:authenticationSuccess>"
        )
        user, connection = self._validate(body)
        self.assertEqual(user, "Stu:User")
        self.assertEqual(len(connection.requests), 1)
        method, target = connection.requests[0]
        self.assertEqual(method, "GET")
        self.assertTrue(target.startswith("/serviceValidate?"))
        query = parse_qs(urlsplit(target).query)
        self.assertEqual(query["service"], ["https://client.test/callback?a=1&b=2"])
        self.assertEqual(query["ticket"], ["ST-1&x"])

    def test_explicit_authentication_failure_returns_none(self) -> None:
        body = _response(
            '<cas:authenticationFailure code="INVALID_TICKET">'
            "Invalid ticket</cas:authenticationFailure>"
        )
        self.assertIsNone(self._validate(body)[0])

    def test_rejects_duplicate_user(self) -> None:
        body = _response(
            "<cas:authenticationSuccess><cas:user>one</cas:user>"
            "<cas:user>two</cas:user></cas:authenticationSuccess>"
        )
        with self.assertRaises(cas.CasError):
            self._validate(body)

    def test_rejects_mismatched_cas_namespace(self) -> None:
        body = (
            b'<cas:serviceResponse xmlns:cas="urn:other">'
            b"<cas:authenticationSuccess><cas:user>one</cas:user>"
            b"</cas:authenticationSuccess></cas:serviceResponse>"
        )
        with self.assertRaises(cas.CasError):
            self._validate(body)

    def test_rejects_unsafe_xml_without_leaking_payload(self) -> None:
        ticket = "ST-secret-ticket"
        body = (
            f'<!DOCTYPE cas:serviceResponse [<!ENTITY x "{ticket}">]>'
            f'<cas:serviceResponse xmlns:cas="{_NS}">'
            "<cas:authenticationSuccess><cas:user>&x;</cas:user>"
            "</cas:authenticationSuccess></cas:serviceResponse>"
        ).encode()
        with self.assertRaises(cas.CasError) as error:
            self._validate(body)
        self.assertNotIn(ticket, str(error.exception))
        self.assertNotIn("serviceValidate", str(error.exception))

    def test_invalid_xml_and_unknown_encoding_fail_closed(self) -> None:
        for body in (b"<unfinished>", b'<?xml version="1.0" encoding="unknown-codec"?><data/>'):
            with self.subTest(body=body), self.assertRaises(cas.CasError):
                self._validate(body)

    def test_rejects_oversized_response(self) -> None:
        with self.assertRaisesRegex(cas.CasError, "response size"):
            self._validate(b" " * (cas._MAX_RESPONSE_BYTES + 1))

    def test_non_200_status_does_not_follow_redirect(self) -> None:
        connection = FakeConnection(FakeResponse(302, b"redirect response"))
        with patch.object(cas, "HTTPSConnection", return_value=connection):
            with self.assertRaises(cas.CasError) as error:
                cas.validate_ticket("https://client.test/callback", "ST-secret")
        self.assertEqual(len(connection.requests), 1)
        self.assertNotIn("ST-secret", str(error.exception))
        self.assertNotIn("redirect response", str(error.exception))

    def test_timeout_is_redacted(self) -> None:
        connection = FakeConnection(FakeResponse(200, b""))
        connection.getresponse = Mock(side_effect=TimeoutError("ST-secret https://private.test"))
        with patch.object(cas, "HTTPSConnection", return_value=connection) as connect:
            with self.assertRaises(cas.CasError) as error:
                cas.validate_ticket("https://private.test/callback", "ST-secret")
        connect.assert_called_once_with("sso.stu.edu.cn", timeout=5)
        self.assertEqual(str(error.exception), "CAS request failed")


if __name__ == "__main__":
    unittest.main()
