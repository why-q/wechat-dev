"""Shantou University CAS 2.0 login and service ticket validation."""

from collections.abc import Iterator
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


def validate_ticket(service: str, ticket: str) -> tuple[str, str | None] | None:
    """Return the CAS user and optional email from the same validated response."""
    success = _validated_success(service, ticket)
    if success is None:
        return None
    user, result = success
    email = None
    for container, field, name in _attribute_fields(result, all_containers=True):
        if name != "email":
            if field.attrib and _local_name(field.tag) == "attribute" and any(
                _local_name(key) == "name" and value.strip() == "email"
                for key, value in field.attrib.items()
            ):
                raise CasError("Ambiguous CAS email")
            continue
        if (
            email is not None
            or (container is not None and container.tag not in ("attributes", _CAS + "attributes"))
            or field.tag not in ("email", _CAS + "email", "attribute", _CAS + "attribute")
            or any(key not in ("name", "value") and _local_name(key) in ("name", "value") for key in field.attrib)
            or ((len(field) or "value" in field.attrib) and (field.text or "").strip())
            or (len(field) and (
                len(field) != 1
                or "value" in field.attrib
                or field[0].tag not in ("value", _CAS + "value")
                or field[0].attrib
                or len(field[0])
                or (field[0].tail or "").strip()
            ))
        ):
            raise CasError("Ambiguous CAS email")
        email = next(_attribute_values(field))
    return user, email


def diagnose_ticket(service: str, ticket: str) -> list[tuple[str, str]] | None:
    """Return the verified account and non-credential attributes in response order."""
    success = _validated_success(service, ticket)
    if success is None:
        return None
    user, result = success
    rows = [("cas:user", user)]
    for _, field, name in _attribute_fields(result):
        key = normalize("NFKC", name).casefold()
        compact = "".join(c for c in key if c.isalnum())
        sensitive = any(part in compact for part in _SENSITIVE_FIELDS if part != "key")
        sensitive |= compact == "key" or compact.startswith("key") or compact.endswith("key")
        if not compact or sensitive:
            continue
        rows.extend((name, value) for value in _attribute_values(field))
    return rows


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attribute_fields(
    result: Element, *, all_containers: bool = False,
) -> Iterator[tuple[Element | None, Element, str]]:
    for node in result:
        if node.tag == _CAS + "user":
            continue
        # Include look-alike containers for login so it can reject forged email fields.
        container = node if (
            node.tag == _CAS + "attributes" or (all_containers and _local_name(node.tag) == "attributes")
        ) else None
        for field in node if container is not None else (node,):
            name = _local_name(field.tag)
            if name == "attribute":
                name = field.get("name", "").strip()
            yield container, field, name


def _attribute_values(field: Element) -> Iterator[str]:
    if len(field):
        for child in field:
            if not len(child) and _local_name(child.tag) == "value":
                yield (child.text or "").strip()
    else:
        yield field.get("value", field.text or "").strip()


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
