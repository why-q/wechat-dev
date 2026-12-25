"""Boundary tests for pasted staff rosters and school email normalization."""

import unittest

from support_backend.auth import StaffRosterError, normalize_staff_email, parse_staff_roster


class StaffEmailTests(unittest.TestCase):
    def test_normalizes_complete_ascii_addresses(self):
        for value, expected in (
            ("  Roster-01_Test.Example@STU.EDU.CN  ", "roster-01_test.example@stu.edu.cn"),
            ("_@stu.edu.cn", "_@stu.edu.cn"),
            ("A" * 64 + "@stu.edu.cn", "a" * 64 + "@stu.edu.cn"),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_staff_email(value), expected)

    def test_rejects_incomplete_or_unsafe_addresses(self):
        for value in (
            None,
            "",
            "  ",
            "roster-01",
            "@stu.edu.cn",
            "a" * 65 + "@stu.edu.cn",
            ".a@stu.edu.cn",
            "a.@stu.edu.cn",
            "a..b@stu.edu.cn",
            "a+b@stu.edu.cn",
            "a b@stu.edu.cn",
            "a@@stu.edu.cn",
            "a@other.example",
            "a@sub.stu.edu.cn",
            "a@stu.edu.cn.example",
            "a@stu.edu.cn.",
            "K@stu.edu.cn",
            "ſ@stu.edu.cn",
            "ａ@stu.edu.cn",
            "a@ＳＴＵ.EDU.CN",
            "a@stu.edu.cn\t",
            "a@stu.edu.cn\n",
            "a@stu.edu.cn\x00",
            "a@stu.edu.cn\u0085",
            "a@stu.edu.cn\ufeff",
            "a\ufffd@stu.edu.cn",
        ):
            with self.subTest(value=value):
                self.assertIsNone(normalize_staff_email(value))


class StaffRosterTests(unittest.TestCase):
    def test_excel_paste_removes_bom_and_header_and_canonicalizes_departments(self):
        self.assertEqual(
            parse_staff_roster(
                "\ufeff\r\n  \r\n 邮箱\t姓名\t部门 \r\n"
                " Roster-01@STU.EDU.CN \t 测试甲 \t 流通部 \r\n"
                "\t \r\n"
                "roster-02@stu.edu.cn\t测试乙\ttechnology\r\n"
                "roster-03@stu.edu.cn\t测试丙\t未分配\r\n"
                "roster-04@stu.edu.cn\t测试丁\t"
            ),
            [
                ("roster-01@stu.edu.cn", "测试甲", "circulation"),
                ("roster-02@stu.edu.cn", "测试乙", "technology"),
                ("roster-03@stu.edu.cn", "测试丙", None),
                ("roster-04@stu.edu.cn", "测试丁", None),
            ],
        )

    def test_without_header_accepts_64_character_name(self):
        name = "测" * 64
        self.assertEqual(
            parse_staff_roster(f"roster-01@stu.edu.cn\t{name}\t\n"),
            [("roster-01@stu.edu.cn", name, None)],
        )

    def test_reports_safe_line_errors_and_suggests_a_fix(self):
        for line, suggestion in (
            ("roster-01@stu.edu.cn\t测试甲", "三列"),
            ("roster-01@stu.edu.cn\t测试甲\t\t", "三列"),
            ("roster-01@other.example\t测试甲\t", "填写完整"),
            ("roster-01@stu.edu.cn\t \t", "填写或缩短"),
            (f"roster-01@stu.edu.cn\t{'测' * 65}\t", "填写或缩短"),
            ("roster-01@stu.edu.cn\t测试甲\t测试部门", "现有部门"),
            ("roster-01@stu.edu.cn\t测试甲\x00\t", "重新复制"),
            ("roster-01@stu.edu.cn\t测试甲\ufffd\t", "重新复制"),
            ("roster-01@stu.edu.cn\t测试甲\u202e\t", "重新复制"),
            ("roster-01@stu.edu.cn\t测试甲\u0085\t", "重新复制"),
            ("roster-01@stu.edu.cn\t测试甲\u2028\t", "重新复制"),
            ("roster-01@stu.edu.cn\t测试甲\t\r", "重新复制"),
            ("\v", "重新复制"),
        ):
            with self.subTest(line=line):
                with self.assertRaises(StaffRosterError) as caught:
                    parse_staff_roster(f"邮箱\t姓名\t部门\r\n\r\n{line}")
                message = str(caught.exception)
                self.assertIn("第 3 行", message)
                self.assertIn(suggestion, message)
                for private_value in ("roster-01", "测试甲", "测试部门"):
                    self.assertNotIn(private_value, message)

    def test_duplicate_email_reports_both_original_lines(self):
        with self.assertRaises(StaffRosterError) as caught:
            parse_staff_roster(
                "邮箱\t姓名\t部门\n"
                "Roster-01@STU.EDU.CN\t测试甲\t\n\n"
                " roster-01@stu.edu.cn \t测试乙\t"
            )
        message = str(caught.exception)
        self.assertIn("第 2 行", message)
        self.assertIn("第 4 行", message)
        self.assertIn("只保留一行", message)
        self.assertNotIn("roster-01", message.lower())
        self.assertNotIn("测试甲", message)
        self.assertNotIn("测试乙", message)

    def test_empty_rosters_are_rejected(self):
        for text, data_line in (("", 1), ("\ufeff\r\n \t\r\n", 1), ("\n邮箱\t姓名\t部门\n", 3)):
            with self.subTest(text=text):
                with self.assertRaisesRegex(StaffRosterError, f"第 {data_line} 行.*至少粘贴一行"):
                    parse_staff_roster(text)

    def test_roster_limit_reports_first_extra_row(self):
        text = "邮箱\t姓名\t部门\n\n" + "\n".join(
            f"roster-{index}@stu.edu.cn\t测试员工\t" for index in range(1000)
        )
        roster = parse_staff_roster(text)
        self.assertEqual(len(roster), 1000)
        self.assertEqual(roster[-1], ("roster-999@stu.edu.cn", "测试员工", None))
        with self.assertRaisesRegex(StaffRosterError, "第 1003 行.*请缩减名单"):
            parse_staff_roster(text + "\nroster-1000@stu.edu.cn\t测试员工\t")
