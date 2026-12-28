"""Authentication, password hashing, session tokens, and RBAC permission helpers."""

from __future__ import annotations

import base64
import binascii
import csv
from dataclasses import dataclass, field
import hashlib
import hmac
from io import StringIO
import re
import secrets
from typing import Iterable
from unicodedata import category

PERM_VIEW_WORKBENCH = "view_workbench"
PERM_REPLY_READER = "reply_reader"
PERM_CLOSE_CASE = "close_case"
PERM_DRAFT_PRESET = "draft_preset"
PERM_REVIEW_PRESET = "review_preset"

ALL_LIBRARIAN_PERMISSIONS: tuple[str, ...] = (
    PERM_VIEW_WORKBENCH,
    PERM_REPLY_READER,
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REVIEW_PRESET,
)

DEFAULT_LIBRARIAN_PERMISSIONS: tuple[str, ...] = (
    PERM_VIEW_WORKBENCH,
    PERM_REPLY_READER,
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
)

PERMISSION_LABELS: dict[str, str] = {
    PERM_VIEW_WORKBENCH: "查看工作台",
    PERM_REPLY_READER: "回复读者",
    PERM_CLOSE_CASE: "工单结案",
    PERM_DRAFT_PRESET: "生成模板草稿",
    PERM_REVIEW_PRESET: "审核发布模板",
}

VALID_ROLES: tuple[str, ...] = ("admin", "librarian")
RESERVED_BOOTSTRAP_USERNAMES = frozenset({"admin", "librarian"})

DEPARTMENT_LABELS: dict[str, str] = {
    "acquisitions": "采编部",
    "circulation": "流通部",
    "subject": "学科部",
    "special_collections": "特藏部",
    "technology": "技术部",
    "office": "办公室",
    "other": "其他",
}

_PBKDF2_SCHEME = "pbkdf2_sha256"
_DEFAULT_PBKDF2_ITERATIONS = 200_000
_MIN_PBKDF2_ITERATIONS = 10_000
_MAX_PBKDF2_ITERATIONS = 2_000_000
_MIN_PASSWORD_LENGTH = 6
_MAX_PASSWORD_BYTES = 256
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{1,31}$")
_SSO_USERNAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_STAFF_EMAIL_RE = re.compile(r"[a-z0-9_.-]{1,64}@stu\.edu\.cn", re.ASCII | re.IGNORECASE)
_DEPARTMENT_KEYS_BY_LABEL = {label: key for key, label in DEPARTMENT_LABELS.items()}
DUMMY_PASSWORD_HASH = (
    "pbkdf2_sha256$200000$cHfS83PRpGIeCAYJXwztjw==$jt9CEyZ4M/SZ9DG3RC6KiUV+cTkPSqBi1lBvaTqZZ2I="
)


@dataclass(frozen=True, slots=True)
class DashboardPrincipal:
    """Authenticated dashboard operator identity and permission set."""

    username: str
    display_name: str
    role: str
    permissions: frozenset[str]
    source: str
    department: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def has_permission(self, perm: str) -> bool:
        if self.is_admin:
            return True
        return perm in self.permissions


@dataclass(frozen=True, slots=True)
class VerifiedDashboardCredentials:
    """A verified principal and the DB credential snapshot needed to issue a session."""

    principal: DashboardPrincipal
    password_hash: str | None = field(default=None, repr=False)


def valid_password(password: str, *, min_length: int = _MIN_PASSWORD_LENGTH) -> bool:
    """Return True iff password is a non-blank string within length and UTF-8 byte bounds."""
    if not isinstance(password, str) or len(password) < min_length or not password.strip():
        return False
    return len(password.encode("utf-8")) <= _MAX_PASSWORD_BYTES


def hash_password(password: str, *, iterations: int = _DEFAULT_PBKDF2_ITERATIONS) -> str:
    """Hash a plaintext password using salted PBKDF2-HMAC-SHA256."""
    if not isinstance(password, str) or not password or not password.strip():
        raise ValueError("password must be a non-empty string")
    encoded = password.encode("utf-8")
    if len(encoded) > _MAX_PASSWORD_BYTES:
        raise ValueError(f"password must not exceed {_MAX_PASSWORD_BYTES} UTF-8 bytes")
    if (
        isinstance(iterations, bool)
        or not isinstance(iterations, int)
        or not (_MIN_PBKDF2_ITERATIONS <= iterations <= _MAX_PBKDF2_ITERATIONS)
    ):
        raise ValueError(
            f"iterations must be an integer between {_MIN_PBKDF2_ITERATIONS} and {_MAX_PBKDF2_ITERATIONS}"
        )
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", encoded, salt, iterations)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"{_PBKDF2_SCHEME}${iterations}${salt_b64}${digest_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash in constant time."""
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    encoded = password.encode("utf-8")
    if len(encoded) > _MAX_PASSWORD_BYTES:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4:
        return False
    scheme, iter_raw, salt_b64, digest_b64 = parts
    if scheme != _PBKDF2_SCHEME:
        return False
    try:
        iterations = int(iter_raw)
    except ValueError:
        return False
    if iterations < 1 or iterations > _MAX_PBKDF2_ITERATIONS:
        return False
    try:
        salt = base64.b64decode(salt_b64.encode("ascii"), validate=True)
        expected = base64.b64decode(digest_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError):
        return False
    if not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", encoded, salt, iterations)
    return hmac.compare_digest(actual, expected)


def generate_session_token() -> str:
    """Generate a high-entropy URL-safe session token."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """Compute the SHA-256 hex digest of a session token for database storage."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_permissions(raw: Iterable[str]) -> tuple[str, ...]:
    """Filter, deduplicate, and canonically order librarian permission keys."""
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            seen.add(item.strip())
    return tuple(perm for perm in ALL_LIBRARIAN_PERMISSIONS if perm in seen)


def valid_username(value: str) -> bool:
    """Return True iff value is a valid dashboard username."""
    return isinstance(value, str) and ".." not in value and _USERNAME_RE.fullmatch(value) is not None


class SSOUsernameError(ValueError):
    """A campus username is invalid or already bound to another account."""


def normalize_sso_username(value: str | None) -> str | None:
    """Return a bare lowercase campus username, or None for an empty binding."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise SSOUsernameError("invalid SSO username")
    clean = value.strip()
    if not clean:
        return None
    if not _SSO_USERNAME_RE.fullmatch(clean):
        raise SSOUsernameError("invalid SSO username")
    return clean.lower()


class StaffRosterError(ValueError):
    """The pasted staff roster is invalid."""


def _invalid_staff_char(char: str) -> bool:
    return char == "\ufffd" or category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}


def normalize_staff_email(value: str | None) -> str | None:
    """Return a lowercase school email, or None if the address is missing or invalid."""
    if not isinstance(value, str) or any(_invalid_staff_char(char) for char in value):
        return None
    clean = value.strip()
    if clean.startswith(".") or ".@" in clean or ".." in clean or not _STAFF_EMAIL_RE.fullmatch(clean):
        return None
    return clean.lower()


def parse_staff_roster(text: str) -> list[tuple[str, str, str | None]]:
    """Parse name/email CSV or legacy email/name/department TSV in input order."""
    roster: list[tuple[str, str, str | None]] = []
    seen: dict[str, int] = {}
    tsv = None
    first_data_line = 1
    for line_number, line in enumerate(StringIO(text), 1):
        if line.endswith("\n"):
            line = line.removesuffix("\n").removesuffix("\r")
        if line_number == 1:
            line = line.removeprefix("\ufeff")
        location = f"第 {line_number} 行"
        if any(char != "\t" and _invalid_staff_char(char) for char in line):
            raise StaffRosterError(f"{location}含控制字符或无法解码的字符；请清理单元格后重新复制。")
        stripped = line.strip()
        if not stripped:
            continue
        first_row = tsv is None
        if first_row:
            # The legacy first cell is an unquoted email or header, never a comma.
            tab = line.find("\t")
            tsv = tab >= 0 and line.find(",", 0, tab) == -1 and not stripped.startswith('"')
        if tsv:
            fields = line.split("\t", 3)
            if len(fields) != 3:
                raise StaffRosterError(f"{location}不是三列；请按邮箱、姓名、部门三列复制，空部门也要保留该列。")
            email_cell, name, department = (field.strip() for field in fields)
            is_header = first_row and (email_cell, name, department) == ("邮箱", "姓名", "部门")
        else:
            if "\t" in line:
                raise StaffRosterError(f"{location}含制表符；请清理单元格，按姓名、邮箱两列另存为 CSV。")
            try:
                fields = next(csv.reader((line,), skipinitialspace=True, strict=True))
            except csv.Error:
                raise StaffRosterError(f"{location}的 CSV 格式无效；请检查引号，或从表格另存为 CSV。") from None
            if len(fields) != 2:
                raise StaffRosterError(f"{location}不是两列；请按姓名、邮箱两列填写，并用逗号分隔。")
            name, email_cell = (field.strip() for field in fields)
            department = ""
            is_header = first_row and (name.lower(), email_cell.lower()) in (("name", "email"), ("姓名", "邮箱"))
        if is_header:
            first_data_line = line_number + 1
            continue
        email = normalize_staff_email(email_cell)
        if email is None:
            raise StaffRosterError(f"{location}邮箱无效；请填写完整且有效的 @stu.edu.cn 邮箱。")
        if not 1 <= len(name) <= 64:
            raise StaffRosterError(f"{location}姓名须有 1 至 64 个字符；请填写或缩短姓名。")
        key = department if department in DEPARTMENT_LABELS else _DEPARTMENT_KEYS_BY_LABEL.get(department)
        if key is None and department not in ("", "未分配"):
            raise StaffRosterError(f"{location}部门未知；请填写现有部门的名称或代码，未分配可留空。")
        if email in seen:
            raise StaffRosterError(f"第 {seen[email]} 行和{location}的邮箱重复；请只保留一行。")
        if len(roster) == 1000:
            raise StaffRosterError(f"{location}超出 1000 人上限；请缩减名单至 1000 人以内。")
        seen[email] = line_number
        roster.append((email, name, key))
    if not roster:
        raise StaffRosterError(f"第 {first_data_line} 行起没有员工数据；请至少粘贴一行员工信息。")
    return roster
