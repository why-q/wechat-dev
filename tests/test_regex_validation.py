"""Regression tests for shared regex alternation safety."""

from pathlib import Path
import unittest

from support_backend.filter_rules import FilterRuleCatalog, validate_filter_regex
from support_backend.learned_rules import validate_regex_pattern
from support_backend.policies import PolicyCatalog


class RegexValidationTests(unittest.TestCase):
    def test_rejects_ambiguous_branches_under_repetition(self) -> None:
        for validate in (validate_filter_regex, validate_regex_pattern):
            for pattern in (
                r"^(?:a|aa)+$",
                r"^(?:(a|aa)b){5}$",
                r"^(?:(?:a|aa){3}b){2}$",
                r"^(?x: (?:a|aa) + )$",
            ):
                with self.subTest(validator=validate.__name__, pattern=pattern):
                    self.assertEqual(validate(pattern), (False, "repeated_alternation_forbidden"))

    def test_allows_single_choices_and_small_bounded_repeats(self) -> None:
        for validate in (validate_filter_regex, validate_regex_pattern):
            for pattern in (
                r"^(?:早上|上午)好$",
                r"^(?:a|aa){1,4}$",
                r"^(?:a|b)+$",
                r"^(?:a\|b)+$",
                r"^(?:a[|]b)+$",
                r"^(?:a(?# comment with |)b)+$",
            ):
                with self.subTest(validator=validate.__name__, pattern=pattern):
                    self.assertEqual(validate(pattern), (True, "ok"))

    def test_builtin_regex_rules_load_cleanly(self) -> None:
        seed_dir = Path(__file__).resolve().parents[1] / "data" / "seed-assets"
        self.assertEqual(FilterRuleCatalog.default().load_errors, ())
        self.assertEqual(FilterRuleCatalog.from_dir(seed_dir / "filters").load_errors, ())
        self.assertEqual(PolicyCatalog.from_dir(seed_dir / "policies").load_errors, ())
