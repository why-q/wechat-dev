"""Shantou University CAS 2.0 login and service ticket validation."""

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode
from unicodedata import normalize
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException


_HOST = "sso.stu.edu.cn"
_CAS = "{http://www.yale.edu/tp/cas}"
_MAX_RESPONSE_BYTES = 64 * 1024
_SENSITIVE_FIELDS = (
    "ticket", "pgt", "tgt", "proxy", "proxies", "password", "passwd", "pwd", "secret",
    "key", "token", "credential", "session", "cookie", "authorization", "bearer", "assertion",
    "xml", "票据", "密码", "口令", "密钥", "秘钥", "令牌", "代理", "会话", "凭证", "授权",
)


class CasError(Exception):
    """CAS could not be reached or returned an unusable response."""


def login_url(service: str) -> str:
    return f"https://{_HOST}/login?" + urlencode({"service": service})


def validate_ticket(service: str, ticket: str) -> str | None:
    """Return the CAS user, or None only for an explicit authentication failure."""
    success = _validated_success(service, ticket)
    return success[0] if success is not None else None


def diagnose_ticket(service: str, ticket: str) -> list[tuple[str, str]] | None:
    """Return the verified account and non-credential attributes in response order."""
    success = _validated_success(service, ticket)
    if success is None:
        return None
    user, result = success
    rows = [("cas:user", user)]
    for node in result:
        if node.tag == _CAS + "user":
            continue
        # Read only the expected attribute levels; never flatten arbitrary XML subtrees.
        for field in node if node.tag == _CAS + "attributes" else (node,):
            name = field.tag.rsplit("}", 1)[-1]
            if name == "attribute":
                name = field.get("name", "").strip()
            key = normalize("NFKC", name).casefold()
            compact = "".join(c for c in key if c.isalnum())
            sensitive = any(part in compact for part in _SENSITIVE_FIELDS if part != "key")
            sensitive |= compact == "key" or compact.startswith("key") or compact.endswith("key")
            if not compact or sensitive:
                continue
            if len(field):
                for child in field:
                    if not len(child) and child.tag.rsplit("}", 1)[-1] == "value":
                        rows.append((name, (child.text or "").strip()))
            else:
                rows.append((name, field.get("value", field.text or "").strip()))
    return rows


def _validated_success(service: str, ticket: str) -> tuple[str, Element] | None:
    try:
        query = urlencode({"service": service, "ticket": ticket})
        # Send the ticket directly to CAS, without automatic redirects or URL logging.
        with closing(HTTPSConnection(_HOST, timeout=5)) as connection:
            connection.request("GET", "/serviceValidate?" + query)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise CasError("Unexpected CAS status")
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(body) > _MAX_RESPONSE_BYTES or response.length:
                    raise CasError("Invalid CAS response size")
    except (OSError, HTTPException, ValueError):
        raise CasError("CAS request failed") from None

    try:
        root = SafeET.fromstring(body, forbid_dtd=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError):
        raise CasError("Invalid CAS XML") from None

    if (
        root.tag != _CAS + "serviceResponse"
        or root.attrib
        or len(root) != 1
        or (root.text and root.text.strip())
    ):
        raise CasError("Invalid CAS response")
    result = root[0]
    if result.tail and result.tail.strip():
        raise CasError("Invalid CAS response")
    if result.tag == _CAS + "authenticationFailure" and not len(result):
        return None
    if (
        result.tag != _CAS + "authenticationSuccess"
        or result.attrib
        or (result.text and result.text.strip())
    ):
        raise CasError("Invalid CAS result")

    user = None
    pending = [(result, 0)]
    while pending:
        node, depth = pending.pop()
        if depth > 32:
            raise CasError("Excessive CAS XML depth")
        pending.extend((child, depth + 1) for child in node)
        if node is result:
            continue
        if node.tag in (_CAS + "authenticationSuccess", _CAS + "authenticationFailure", _CAS + "serviceResponse"):
            raise CasError("Ambiguous CAS result")
        if node.tag == _CAS + "user":
            if (
                user is not None
                or node not in result
                or node.attrib
                or len(node)
                or (node.tail and node.tail.strip())
            ):
                raise CasError("Ambiguous CAS user")
            user = (node.text or "").strip()
    if not user:
        raise CasError("Missing CAS user")
    return user, result
