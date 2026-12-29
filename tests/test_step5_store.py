"""Unit tests for Step 5 storage: Schema v5 migration, Auth/RBAC, Reply Quota, and Preset Drafts."""

from __future__ import annotations

import unittest
from support_backend.auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    PERM_REPLY_READER,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    PERMISSION_LABELS,
    DashboardPrincipal,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_permissions,
    valid_password,
    valid_username,
    verify_password,
)

class AuthHelperTests(unittest.TestCase):
    def test_password_hashing_and_verification(self):
        hashed = hash_password("LibSecret123", iterations=10_000)
        self.assertTrue(hashed.startswith("pbkdf2_sha256$10000$"))
        self.assertEqual(len(hashed.split("$")), 4)
        self.assertTrue(verify_password("LibSecret123", hashed))
        self.assertFalse(verify_password("WrongPass", hashed))
        # Different salts produce different hashes.
        hashed2 = hash_password("LibSecret123", iterations=10_000)
        self.assertNotEqual(hashed, hashed2)
        self.assertTrue(verify_password("LibSecret123", hashed2))
        # Malformed inputs fail safely without raising.
        for bad in (
            "",
            "plain",
            "md5$1$a$b",
            "pbkdf2_sha256$0$aa$bb",
            "pbkdf2_sha256$abc$aa$bb",
            "pbkdf2_sha256$10$!!!$@@@",
            "pbkdf2_sha256$2000001$cHfS83PRpGIeCAYJXwztjw==$jt9CEyZ4M/SZ9DG3RC6KiUV+cTkPSqBi1lBvaTqZZ2I=",
        ):
            self.assertFalse(verify_password("LibSecret123", bad))

        # Password byte cap & iteration validation
        self.assertFalse(verify_password("a" * 257, hashed))
        for bad_iter in (True, False, 0, 9_999, 2_000_001):
            with self.assertRaises(ValueError):
                hash_password("LibSecret123", iterations=bad_iter)
        with self.assertRaises(ValueError):
            hash_password("   ")
        with self.assertRaises(ValueError):
            hash_password("a" * 257)

        # valid_password checks
        self.assertTrue(valid_password("secret123"))
        self.assertTrue(valid_password("a" * 256))
        self.assertFalse(valid_password("12345"))
        self.assertFalse(valid_password("      "))
        self.assertFalse(valid_password("a" * 257))
        self.assertFalse(valid_password("密" * 86))  # 258 UTF-8 bytes

    def test_principal_permissions_and_helpers(self):
        self.assertEqual(set(PERMISSION_LABELS.keys()), set(ALL_LIBRARIAN_PERMISSIONS))
        self.assertEqual(
            normalize_permissions([PERM_REVIEW_PRESET, "unknown", PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET]),
            (PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET),
        )
        self.assertTrue(valid_username("lib_01.a-b"))
        self.assertTrue(valid_username("ab"))
        self.assertFalse(valid_username("a"))
        self.assertFalse(valid_username("bad user"))
        self.assertFalse(valid_username("x" * 33))
        for bad_user in ("..", "a..b", ".hidden", "-dash", "_under", "alice\n"):
            self.assertFalse(valid_username(bad_user), f"expected invalid username for {bad_user!r}")

        admin = DashboardPrincipal(
            username="root", display_name="管理员", role="admin", permissions=frozenset(), source="env_admin"
        )
        self.assertTrue(admin.is_admin)
        self.assertTrue(admin.has_permission(PERM_REVIEW_PRESET))

        lib = DashboardPrincipal(
            username="zhang",
            display_name="张馆员",
            role="librarian",
            permissions=frozenset({PERM_VIEW_WORKBENCH, PERM_REPLY_READER}),
            source="db",
        )
        self.assertFalse(lib.is_admin)
        self.assertTrue(lib.has_permission(PERM_REPLY_READER))
        self.assertFalse(lib.has_permission(PERM_REVIEW_PRESET))

        tok = generate_session_token()
        self.assertGreaterEqual(len(tok), 32)
        self.assertEqual(len(hash_session_token(tok)), 64)

if __name__ == "__main__":
    from test_step5_store_accounts_and_sso import Step5StoreTests as _Step5StoreTests
    from test_step5_store_reply_quota_and_cases import Step5StoreTestsReplyQuotaAndCases as _Step5StoreTestsReplyQuotaAndCases
    from test_step5_store_preset_drafts import Step5StoreTestsPresetDrafts as _Step5StoreTestsPresetDrafts
    from test_step5_store_case_lifecycle import Step5StoreTestsCaseLifecycle as _Step5StoreTestsCaseLifecycle
    from test_step5_store_atomic_mutations import Step5StoreTestsAtomicMutations as _Step5StoreTestsAtomicMutations
    unittest.main()
