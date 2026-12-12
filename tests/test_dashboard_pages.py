from __future__ import annotations

from pathlib import Path
import unittest

from support_backend.auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    PERMISSION_LABELS,
)
from support_backend.dashboard_pages import (
    render_account_password_page,
    render_admin_users_page,
    render_login_page,
    render_presets_review_page,
)
from support_backend.presets import PresetDocument


class LoginPageRenderTests(unittest.TestCase):
    def test_renders_standalone_zero_js_login_page(self) -> None:
        html_out = render_login_page(
            next_path="/dashboard/admin",
            style_tag="<style>body{margin:0}</style>",
            favicon_uri="data:image/svg+xml,test",
        )
        self.assertTrue(html_out.startswith("<!doctype html>"))
        self.assertIn("馆", html_out)
        self.assertIn("图书馆智能客服", html_out)
        self.assertIn('<form class="login-form" method="post" action="/dashboard/login">', html_out)
        self.assertIn('<input type="hidden" name="next" value="/dashboard/admin">', html_out)
        self.assertIn('name="username" required autocomplete="username"', html_out)
        self.assertIn('type="password" name="password" required autocomplete="current-password"', html_out)
        self.assertIn("登录工作台", html_out)
        self.assertIn("请使用馆员或管理员账号登录", html_out)
        self.assertIn('<div class="login-shell">', html_out)
        self.assertIn('class="login-card"', html_out)
        self.assertIn("<style>body{margin:0}</style>", html_out)
        self.assertIn('<link rel="icon" href="data:image/svg+xml,test">', html_out)
        self.assertNotIn("form-notice--error", html_out)
        self.assertNotIn("<script", html_out.lower())

    def test_renders_error_and_escapes_xss_in_next_path_and_error(self) -> None:
        xss_next = '/dashboard/librarian"><script>alert(1)</script>'
        xss_error = '账号或密码错误 <img src=x onerror="alert(2)">'
        html_out = render_login_page(next_path=xss_next, error=xss_error)
        self.assertIn('class="form-notice form-notice--error" role="alert"', html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
        self.assertIn("&quot;&gt;&lt;script&gt;", html_out)
        self.assertIn("&lt;img src=x onerror=&quot;alert(2)&quot;&gt;", html_out)

    def test_renders_info_notice_and_prioritizes_error(self) -> None:
        html_info = render_login_page(notice="密码已修改，请使用新密码重新登录。")
        self.assertIn('<p class="form-notice" role="status">密码已修改，请使用新密码重新登录。</p>', html_info)
        self.assertNotIn("form-notice--error", html_info)

        html_both = render_login_page(error="账号或密码错误", notice="密码已修改")
        self.assertIn('class="form-notice form-notice--error" role="alert"', html_both)
        self.assertNotIn("密码已修改", html_both)


class AccountPasswordPageRenderTests(unittest.TestCase):
    def test_renders_form_for_db_librarian_and_admin_with_xss_escaping(self) -> None:
        html_lib = render_account_password_page(
            username="lib_zhang",
            display_name='张馆员<script>alert(1)</script>',
            role="librarian",
            can_change_password=True,
            notice="当前密码不正确",
            notice_kind="error",
        )
        self.assertIn('action="/dashboard/account/password"', html_lib)
        self.assertIn('name="current_password"', html_lib)
        self.assertIn('name="new_password"', html_lib)
        self.assertIn('name="confirm_password"', html_lib)
        self.assertIn("普通馆员", html_lib)
        self.assertIn("独立账号", html_lib)
        self.assertIn("张馆员&lt;script&gt;alert(1)&lt;/script&gt;", html_lib)
        self.assertNotIn("<script>", html_lib)

        html_admin = render_account_password_page(
            username="chief_admin",
            display_name="馆长",
            role="admin",
            can_change_password=True,
        )
        self.assertIn('action="/dashboard/account/password"', html_admin)
        self.assertIn('<span class="badge ochre">管理员</span>', html_admin)
        self.assertIn("保存新密码并重新登录", html_admin)

    def test_renders_env_managed_notice_without_form_for_bootstrap_accounts(self) -> None:
        html_env_admin = render_account_password_page(
            username="admin",
            display_name="超级管理员",
            role="admin",
            can_change_password=False,
            source="env_admin",
        )
        self.assertNotIn('action="/dashboard/account/password"', html_env_admin)
        self.assertIn("SUPPORT_DASHBOARD_ADMIN_PASSWORD", html_env_admin)
        self.assertIn('href="/dashboard/admin/users"', html_env_admin)

        html_env_lib = render_account_password_page(
            username="librarian",
            display_name="值班馆员",
            role="librarian",
            can_change_password=False,
            source="env_librarian",
        )
        self.assertNotIn('action="/dashboard/account/password"', html_env_lib)
        self.assertIn("系统内置账号", html_env_lib)
        self.assertIn("系统内置的公共馆员账号", html_env_lib)
        self.assertNotIn("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", html_env_lib)
        self.assertNotIn("环境变量", html_env_lib)
        self.assertNotIn('href="/dashboard/admin/users"', html_env_lib)


class AdminUsersPageRenderTests(unittest.TestCase):
    def test_renders_empty_users_with_create_form_and_default_perms(self) -> None:
        html_out = render_admin_users_page(
            [],
            current_username="admin",
            notice="账号创建成功",
            notice_kind="info",
        )
        self.assertIn('<p class="form-notice" role="status">账号创建成功</p>', html_out)
        self.assertIn('action="/dashboard/admin/users/create"', html_out)
        self.assertIn("新建账号", html_out)
        self.assertIn('pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{1,31}"', html_out)
        self.assertIn("创建账号", html_out)
        self.assertIn("当前暂无数据库馆员账号（环境变量超级管理员始终可用）。", html_out)
        self.assertIn('class="perm-grid"', html_out)
        self.assertIn('class="perm-chip"', html_out)
        for perm in ALL_LIBRARIAN_PERMISSIONS:
            self.assertIn(f'value="{perm}"', html_out)
            self.assertIn(PERMISSION_LABELS[perm], html_out)
            if perm in DEFAULT_LIBRARIAN_PERMISSIONS:
                self.assertIn(f'name="perm" value="{perm}" checked>', html_out)
            else:
                self.assertIn(f'name="perm" value="{perm}">', html_out)
        self.assertNotIn("<script", html_out.lower())

    def test_renders_populated_users_escapes_xss_and_omits_password_hash(self) -> None:
        users = [
            {
                "user_id": 1,
                "username": "lib_alice",
                "display_name": 'Alice <b>"XSS"</b>',
                "role": "librarian",
                "permissions": ["view_workbench", "reply_reader"],
                "is_active": True,
                "last_login_utc": "2026-11-28T03:00:00Z",
                "password_hash": "pbkdf2_sha256$200000$SECRET_SALT$SECRET_DIGEST",
            },
            {
                "user_id": 2,
                "username": "chief_bob",
                "display_name": "Bob 馆长",
                "role": "admin",
                "permissions": list(ALL_LIBRARIAN_PERMISSIONS),
                "is_active": False,
                "last_login_utc": None,
                "password_hash": "pbkdf2_sha256$200000$ANOTHER$HASH",
            },
        ]
        html_out = render_admin_users_page(
            users,
            current_username="admin<script>x</script>",
            notice="错误：<script>bad()</script>",
            notice_kind="error",
        )
        # Error notice escaped
        self.assertIn('class="form-notice form-notice--error" role="alert"', html_out)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", html_out)
        self.assertNotIn("<script>", html_out)

        # No password hashes ever appear
        self.assertNotIn("SECRET_SALT", html_out)
        self.assertNotIn("SECRET_DIGEST", html_out)
        self.assertNotIn("pbkdf2_sha256", html_out)

        # User 1 details & forms
        self.assertIn("<code>lib_alice</code>", html_out)
        self.assertIn("Alice &lt;b&gt;&quot;XSS&quot;&lt;/b&gt;", html_out)
        self.assertIn('action="/dashboard/admin/users/lib_alice/update"', html_out)
        self.assertIn('action="/dashboard/admin/users/lib_alice/password"', html_out)
        self.assertIn('action="/dashboard/admin/users/lib_alice/delete"', html_out)
        self.assertIn('name="confirm" value="yes"', html_out)
        self.assertIn("历史记录保留，用户名不可重用", html_out)
        self.assertIn("2026-11-28T03:00:00Z", html_out)
        self.assertIn('<span class="badge good">启用</span>', html_out)

        # User 2 details & inactive/never-logged-in status
        self.assertIn("<code>chief_bob</code>", html_out)
        self.assertIn('<span class="badge ochre">管理员</span>', html_out)
        self.assertIn('<span class="badge muted">已停用</span>', html_out)
        self.assertIn("从未登录", html_out)
        self.assertIn("保存权限与状态", html_out)
        self.assertIn("重置密码", html_out)
        self.assertIn("更新密码并强制重新登录", html_out)


class PresetsReviewPageRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.active_presets = [
            PresetDocument(
                preset_id="preset_hours",
                title="开放时间",
                aliases=("开馆时间", "几点开门"),
                applicability="适用于常规开馆闭馆时间查询",
                body="东海岸馆 8:00-22:00\n旧行内容",
                source_path=Path("/tmp/1. 开放时间.md"),
                is_dynamic=False,
            ),
            {
                "preset_id": "preset_wifi",
                "title": "校园无线网",
                "aliases": ["图书馆WiFi", "无线网怎么连"],
                "applicability": "适用于校内 WiFi 连接指引",
                "body": "连接 STU-WIFI 并使用统一身份认证登录。",
                "is_dynamic": True,
            },
        ]
        self.drafts = [
            {
                "draft_id": 10,
                "source_question": "请问图书馆几点开门？周末呢？",
                "staff_reply": "平时和周末都是 8:00-22:00 开放。",
                "mode": "merge",
                "target_preset_id": "preset_hours",
                "preset_id": "preset_hours",
                "title": "开放时间（含周末）",
                "aliases": ["开馆时间", "周末开放时间"],
                "applicability": "适用于工作日与周末常规开馆时间咨询",
                "body": "东海岸馆 8:00-22:00\n周末照常开放 8:00-22:00",
                "ai_generation_note": "与已有开放时间模板同类，建议合并",
                "ai_review_status": "rejected",
                "ai_review_reasons": ["未注明法定节假日另行通知", "包含 <script>bad</script>"],
                "ai_review_suggestion": "补充节假日安排说明并移除异常字符",
                "status": "draft",
                "created_by": "lib_alice",
                "reviewed_by": "",
                "created_at_utc": "2026-11-28T04:00:00Z",
                "published_at_utc": None,
            },
            {
                "draft_id": 11,
                "source_question": "怎么预约研讨室？",
                "staff_reply": "登录预约系统选择时间段即可。",
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_study_room",
                "title": "研讨室预约",
                "aliases": ["研讨室怎么预约", "预约研讨间"],
                "applicability": "适用于普通读者预约图书馆研讨室",
                "body": "请通过图书馆公众号菜单进入研讨室预约系统。",
                "ai_generation_note": "全新主题，建议新建",
                "ai_review_status": "passed",
                "ai_review_reasons": [],
                "ai_review_suggestion": "已通过双审",
                "status": "published",
                "created_by": "lib_alice",
                "reviewed_by": "admin",
                "created_at_utc": "2026-11-27T08:00:00Z",
                "published_at_utc": "2026-11-27T09:00:00Z",
            },
            {
                "draft_id": 12,
                "source_question": "我的学号 2023123456 借不了书",
                "staff_reply": "已帮您重置借阅权限。",
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_case_12",
                "title": "个案处理",
                "aliases": ["借不了书"],
                "applicability": "个案",
                "body": "已帮您处理学号 2023123456。",
                "ai_generation_note": "",
                "ai_review_status": "rejected",
                "ai_review_reasons": ["包含学号与一次性个案措辞"],
                "ai_review_suggestion": "不应沉淀为标准模板",
                "status": "rejected",
                "created_by": "lib_bob",
                "reviewed_by": "admin",
                "created_at_utc": "2026-11-26T10:00:00Z",
                "published_at_utc": None,
            },
        ]

    def test_draft_tab_renders_merge_diff_audit_box_and_reviewer_buttons(self) -> None:
        html_out = render_presets_review_page(
            self.drafts,
            self.active_presets,
            active_tab="draft",
            can_review=True,
            notice="已保存修改",
        )
        # Tabs & active state
        self.assertIn('href="/dashboard/presets?tab=draft" aria-current="page"', html_out)
        self.assertIn('href="/dashboard/presets?tab=published"', html_out)
        self.assertIn('href="/dashboard/presets?tab=rejected"', html_out)
        self.assertIn('href="/dashboard/presets?tab=active"', html_out)
        self.assertIn("当前生效常用模板", html_out)

        # Only draft #10 rendered in draft tab
        self.assertIn("#10", html_out)
        self.assertNotIn("#11", html_out)
        self.assertNotIn("#12", html_out)

        # Badges & Audit box
        self.assertIn('<span class="badge ochre">并入已有模板</span>', html_out)
        self.assertIn('<span class="badge urgent">AI 驳回</span>', html_out)
        self.assertIn('class="audit-box audit-box--rejected"', html_out)
        self.assertIn("未注明法定节假日另行通知", html_out)
        self.assertIn("补充节假日安排说明并移除异常字符", html_out)
        self.assertNotIn("<script>bad</script>", html_out)
        self.assertIn("&lt;script&gt;bad&lt;/script&gt;", html_out)

        # Merge diff preview against live preset_hours
        self.assertIn('class="diff-box"', html_out)
        self.assertIn('class="diff-line diff-line--same">  东海岸馆 8:00-22:00</div>', html_out)
        self.assertIn('class="diff-line diff-line--del">- 旧行内容</div>', html_out)
        self.assertIn('class="diff-line diff-line--add">+ 周末照常开放 8:00-22:00</div>', html_out)

        # Editable form & reviewer buttons (including immediate pending progress metadata for AI publish)
        self.assertIn('action="/dashboard/presets/drafts/10/save"', html_out)
        self.assertIn('name="intent" value="save">保存修改</button>', html_out)
        self.assertIn('data-pending-immediate="1"', html_out)
        self.assertIn('data-pending-title="正在进行 AI 终审并发布"', html_out)
        self.assertIn('name="intent" value="publish">AI 终审并发布生效</button>', html_out)
        self.assertIn('formnovalidate name="intent" value="reject">驳回草稿</button>', html_out)
        self.assertNotIn("<script", html_out.lower())

    def test_merge_diff_box_does_not_mark_unchanged_paragraphs_red_green(self) -> None:
        active = [
            {
                "preset_id": "preset_opening_hours",
                "title": "开馆时间",
                "aliases": ["开馆时间"],
                "applicability": "常规开闭馆时间咨询",
                "body": (
                    "图书馆日常开馆时间为每天 8:00 ～ 22:00\n"
                    "  \n"
                    "新馆三楼特藏书区开放时间为 8:30 ～ 11:45（周一至周五） \n"
                    "\n"
                    "24 小时开放阅览室：考试周 24 小时开放"
                ),
                "is_dynamic": False,
            }
        ]
        drafts = [
            {
                "draft_id": 21,
                "mode": "merge",
                "target_preset_id": "preset_opening_hours",
                "preset_id": "preset_opening_hours",
                "title": "开馆时间",
                "aliases": ["开馆时间"],
                "applicability": "常规开闭馆时间咨询",
                "body": (
                    "图书馆日常开馆时间为每天 8:00 ～ 22:00\n"
                    "\n"
                    "新馆三楼特藏书区开放时间为 8:30 ～ 11:45（周一至周五）\n"
                    "\n"
                    "24 小时开放阅览室：考试周 24 小时开放\n"
                    "\n"
                    "法定节假日安排请以图书馆公告为准。"
                ),
                "status": "draft",
                "ai_review_status": "pending",
                "ai_review_reasons": [],
                "ai_review_suggestion": "",
                "created_by": "lib_alice",
                "created_at_utc": "2026-12-05T04:00:00Z",
            }
        ]
        html_out = render_presets_review_page(
            drafts,
            active,
            active_tab="draft",
            can_review=True,
        )
        self.assertIn(
            'class="diff-line diff-line--same">  新馆三楼特藏书区开放时间为 8:30 ～ 11:45（周一至周五）</div>',
            html_out,
        )
        self.assertNotIn("diff-line--del", html_out)
        self.assertIn(
            'class="diff-line diff-line--add">+ 法定节假日安排请以图书馆公告为准。</div>',
            html_out,
        )

    def test_draft_tab_hides_publish_and_reject_when_can_review_false(self) -> None:
        html_out = render_presets_review_page(
            self.drafts,
            self.active_presets,
            active_tab="draft",
            can_review=False,
        )
        self.assertIn('name="intent" value="save">保存修改</button>', html_out)
        self.assertNotIn('value="publish"', html_out)
        self.assertNotIn('value="reject"', html_out)

    def test_published_and_rejected_tabs_render_readonly(self) -> None:
        pub_html = render_presets_review_page(
            self.drafts,
            self.active_presets,
            active_tab="published",
            can_review=True,
        )
        self.assertIn('href="/dashboard/presets?tab=published" aria-current="page"', pub_html)
        self.assertIn("#11", pub_html)
        self.assertIn("研讨室预约", pub_html)
        self.assertIn("<code>preset_study_room</code>", pub_html)
        self.assertIn("2026-11-27T09:00:00Z", pub_html)
        self.assertIn("audit-box audit-box--passed", pub_html)
        self.assertNotIn('class="draft-edit-form"', pub_html)

        rej_html = render_presets_review_page(
            self.drafts,
            self.active_presets,
            active_tab="rejected",
            can_review=True,
        )
        self.assertIn('href="/dashboard/presets?tab=rejected" aria-current="page"', rej_html)
        self.assertIn("#12", rej_html)
        self.assertIn("包含学号与一次性个案措辞", rej_html)
        self.assertNotIn('class="draft-edit-form"', rej_html)

    def test_active_tab_handles_dataclass_and_dict_and_escapes_xss(self) -> None:
        xss_presets = [
            *self.active_presets,
            {
                "preset_id": 'preset_"xss"',
                "title": "<script>evil()</script>",
                "aliases": ['<img src=x onerror=1>'],
                "applicability": "适用 <b>all</b>",
                "body": "正文 <script>alert(3)</script>",
                "is_dynamic": True,
            },
        ]
        html_out = render_presets_review_page(
            [],
            xss_presets,
            active_tab="active",
        )
        self.assertIn('href="/dashboard/presets?tab=active" aria-current="page"', html_out)
        self.assertIn('<span class="badge muted">系统预置</span>', html_out)
        self.assertIn('<span class="badge good">在线新增</span>', html_out)
        self.assertIn("开放时间", html_out)
        self.assertIn("校园无线网", html_out)
        self.assertIn('<pre class="preset-body-pre">', html_out)
        self.assertNotIn("<script>evil()</script>", html_out)
        self.assertNotIn("<script>alert(3)</script>", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;script&gt;evil()&lt;/script&gt;", html_out)
        self.assertIn("&lt;img src=x onerror=1&gt;", html_out)

    def test_empty_state_for_draft_tab(self) -> None:
        html_out = render_presets_review_page([], [], active_tab="draft")
        self.assertIn("当前没有待审核的模板草稿。", html_out)

    def test_status_counts_override_preserves_tab_badges_for_status_scoped_drafts(self) -> None:
        draft_only = [d for d in self.drafts if d["status"] == "draft"]
        html_out = render_presets_review_page(
            draft_only,
            self.active_presets,
            active_tab="draft",
            can_review=True,
            status_counts={"draft": 2, "published": 130, "rejected": 15},
        )
        self.assertIn('待审核草稿 <span class="view-tab-count">2</span>', html_out)
        self.assertIn('已发布 <span class="view-tab-count">130</span>', html_out)
        self.assertIn('已驳回 <span class="view-tab-count">15</span>', html_out)
        self.assertIn('当前生效常用模板 <span class="view-tab-count">2</span>', html_out)

    def test_preset_revision_note_rendered_in_draft_and_readonly_tabs_with_xss_escaping(self) -> None:
        drafts_with_notes = [
            {
                **self.drafts[0],
                "revision_note": '新学期开馆时间改为 7:30-22:30 <script>alert("x")</script>',
            },
            {
                **self.drafts[1],
                "revision_note": "同步更新研讨室最长预约时长规则 <b>new</b>",
            },
            {
                **self.drafts[2],
                "revision_note": "",
            },
        ]
        draft_html = render_presets_review_page(
            drafts_with_notes,
            self.active_presets,
            active_tab="draft",
            can_review=True,
        )
        self.assertIn('name="revision_note"', draft_html)
        self.assertIn('maxlength="1000"', draft_html)
        self.assertIn("修改补充说明", draft_html)
        self.assertIn(
            "新学期开馆时间改为 7:30-22:30 &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;",
            draft_html,
        )
        self.assertNotIn('<script>alert("x")</script>', draft_html)

        pub_html = render_presets_review_page(
            drafts_with_notes,
            self.active_presets,
            active_tab="published",
            can_review=True,
        )
        self.assertIn('class="preset-revision-note"', pub_html)
        self.assertIn("同步更新研讨室最长预约时长规则 &lt;b&gt;new&lt;/b&gt;", pub_html)
        self.assertNotIn("<b>new</b>", pub_html)

        rej_html = render_presets_review_page(
            drafts_with_notes,
            self.active_presets,
            active_tab="rejected",
            can_review=True,
        )
        self.assertNotIn('class="preset-revision-note"', rej_html)


if __name__ == "__main__":
    unittest.main()
