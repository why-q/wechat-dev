from __future__ import annotations

from html.parser import HTMLParser
import re
import unittest

from support_backend.dashboard_models import (
    MODELS_EXTRA_CSS,
    render_models_config_page,
)
from support_backend.model_config import (
    CANONICAL_SLOTS,
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
    SLOT_EVAL_JUDGE,
    SLOT_PRESET_WORKFLOW,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    SlotConfig,
    mask_api_key,
)


class _SecurityAndStructureParser(HTMLParser):
    """Collects tags, attributes, forms, selects, inputs, and security violations."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.forbidden_tags: list[str] = []
        self.inline_handlers: list[tuple[str, str]] = []
        self.js_uris: list[tuple[str, str, str]] = []
        self.inline_styles: list[str] = []
        self.selects: dict[str, list[tuple[str, bool, str]]] = {}
        self._current_select: str | None = None
        self._current_option_val: str | None = None
        self._current_option_selected: bool = False
        self._current_option_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        self.tags.append((tag_l, attr_map))

        if tag_l in {"script", "iframe", "object", "embed", "style"}:
            self.forbidden_tags.append(tag_l)

        for attr_k, attr_v in attr_map.items():
            if attr_k.startswith("on"):
                self.inline_handlers.append((tag_l, attr_k))
            if attr_k == "style":
                self.inline_styles.append(tag_l)
            if attr_k in {"href", "action", "src", "formaction"} and attr_v:
                if attr_v.strip().lower().startswith("javascript:"):
                    self.js_uris.append((tag_l, attr_k, attr_v))

        if tag_l == "select":
            name = attr_map.get("name") or ""
            self._current_select = name
            self.selects.setdefault(name, [])
        elif tag_l == "option" and self._current_select is not None:
            self._current_option_val = attr_map.get("value") or ""
            self._current_option_selected = "selected" in attr_map
            self._current_option_text = []

    def handle_data(self, data: str) -> None:
        if self._current_select is not None and self._current_option_val is not None:
            self._current_option_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "option" and self._current_select is not None and self._current_option_val is not None:
            self.selects[self._current_select].append(
                (
                    self._current_option_val,
                    self._current_option_selected,
                    "".join(self._current_option_text),
                )
            )
            self._current_option_val = None
            self._current_option_selected = False
            self._current_option_text = []
        elif tag_l == "select":
            self._current_select = None


def _sample_config(*, source: str = "file") -> ModelsConfig:
    p_sys = ProviderConfig(
        id="prov_sysone",
        name="SystemOne 决策网关",
        protocol="systemone",
        base_url="https://sysone.example.edu.cn/v1/systemone",
        api_key="sk-sysone-SECRET-ALPHA-1234",
        default_timeout_seconds=3.5,
        enabled=True,
    )
    p_chat = ProviderConfig(
        id="prov_deepseek",
        name="DeepSeek 官方线路",
        protocol="openai_chat",
        base_url="https://api.deepseek.example.com/v1",
        api_key="sk-deepseek-ULTRASECRET-9876",
        default_timeout_seconds=25.0,
        enabled=True,
    )
    p_emb = ProviderConfig(
        id="prov_embed",
        name="向量专用线路",
        protocol="openai_chat",
        base_url="https://emb.example.com/v1",
        api_key="sk-emb-PRIVATE-KEY-5555",
        default_timeout_seconds=15.0,
        enabled=False,
    )

    m_dec = ModelConfig(
        id="m_sysone_dec",
        name="SystemOne 路由主模型",
        provider_id="prov_sysone",
        model_name="decision-model-preview",
        capabilities=("decision",),
        reasoning_effort="none",
        reasoning_style="none",
        timeout_seconds=3.0,
        temperature=None,
        enabled=True,
    )
    m_chat = ModelConfig(
        id="m_ds_chat",
        name="DeepSeek V3.2 主对话",
        provider_id="prov_deepseek",
        model_name="deepseek-chat",
        capabilities=("chat", "decision"),
        reasoning_effort="medium",
        reasoning_style="deepseek_thinking",
        timeout_seconds=20.0,
        temperature=0.2,
        enabled=True,
    )
    m_chat_fb = ModelConfig(
        id="m_ds_fast",
        name="DeepSeek 快速兜底",
        provider_id="prov_deepseek",
        model_name="deepseek-fast",
        capabilities=("chat",),
        reasoning_effort="low",
        reasoning_style="openai_reasoning_effort",
        timeout_seconds=None,
        temperature=0.0,
        enabled=False,
    )
    m_emb = ModelConfig(
        id="m_bge_emb",
        name="BGE M3 向量模型",
        provider_id="prov_embed",
        model_name="BAAI/bge-m3",
        capabilities=("embedding",),
        reasoning_effort="default",
        reasoning_style="none",
        timeout_seconds=12.0,
        temperature=None,
        enabled=True,
    )

    cfg = ModelsConfig(
        providers=(p_sys, p_chat, p_emb),
        models=(m_dec, m_chat, m_chat_fb, m_emb),
        slots={
            SLOT_TIER1_DECISION: SlotConfig(primary="m_sysone_dec", fallbacks=("m_ds_chat",)),
            SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_ds_chat", fallbacks=("m_ds_fast",)),
            SLOT_PRESET_WORKFLOW: SlotConfig(primary="m_ds_chat"),
            SLOT_EVAL_JUDGE: SlotConfig(primary="m_ds_chat"),
            SLOT_RAG_EMBEDDING: SlotConfig(primary="m_bge_emb"),
        },
        source=source,
    )
    cfg.validate()
    return cfg


class DashboardModelsRenderTests(unittest.TestCase):
    def test_renders_all_three_sections_header_and_five_slots_with_compatibility_filtering(self) -> None:
        cfg = _sample_config(source="file")
        html_out = render_models_config_page(
            cfg,
            config_path="/var/lib/private/wechat-relay/models.json",
            notice="槽位组合已保存并热生效",
            notice_kind="success",
            current_username="chief_admin",
        )

        # Page header & metadata
        self.assertIn("模型与回退配置", html_out)
        self.assertIn("已落盘 models.json", html_out)
        self.assertNotIn("沿用环境变量 · 保存后生成配置文件", html_out)
        self.assertIn("/var/lib/private/wechat-relay/models.json", html_out)
        self.assertIn("chief_admin", html_out)
        self.assertIn('<p class="form-notice" role="status">槽位组合已保存并热生效</p>', html_out)

        # All 3 sections present
        self.assertIn("业务槽位主备组合", html_out)
        self.assertIn("模型池与推理强度", html_out)
        self.assertIn("提供商池（API 端点与密钥）", html_out)

        # Form actions exact match
        self.assertIn('action="/dashboard/admin/models/slots"', html_out)
        self.assertIn('action="/dashboard/admin/models/probe"', html_out)
        self.assertIn('action="/dashboard/admin/models/model/delete"', html_out)
        self.assertIn('action="/dashboard/admin/models/model/save"', html_out)
        self.assertIn('action="/dashboard/admin/models/provider/delete"', html_out)
        self.assertIn('action="/dashboard/admin/models/provider/save"', html_out)
        self.assertIn("保存槽位组合并热生效", html_out)

        # Special slot notes
        self.assertIn("支持主选 SystemOne，回退选普通 OpenAI Chat / Responses 模型实现跨协议 JSON 决策兜底", html_out)
        self.assertIn("更换不同 Embedding 模型名后必须重建", html_out)
        self.assertIn("rag-poc/index_v2", html_out)
        self.assertIn("多线路镜像回退", html_out)

        # Parse selects and check all 5 slots & capability compatibility
        parser = _SecurityAndStructureParser()
        parser.feed(html_out)
        self.assertEqual(parser.forbidden_tags, [])
        self.assertEqual(parser.inline_handlers, [])
        self.assertEqual(parser.js_uris, [])
        self.assertEqual(parser.inline_styles, [])

        for slot_name in CANONICAL_SLOTS:
            for suffix in ("primary", "fallback1", "fallback2"):
                field = f"slot_{slot_name}_{suffix}"
                self.assertIn(field, parser.selects, f"missing select {field}")

        # tier1_decision allows decision + chat (m_sysone_dec, m_ds_chat, m_ds_fast), NOT m_bge_emb
        t1_primary_opts = {val for val, _, _ in parser.selects["slot_tier1_decision_primary"] if val}
        self.assertEqual(t1_primary_opts, {"m_sysone_dec", "m_ds_chat", "m_ds_fast"})
        t1_selected_primary = [val for val, sel, _ in parser.selects["slot_tier1_decision_primary"] if sel]
        self.assertEqual(t1_selected_primary, ["m_sysone_dec"])
        t1_selected_fb1 = [val for val, sel, _ in parser.selects["slot_tier1_decision_fallback1"] if sel]
        self.assertEqual(t1_selected_fb1, ["m_ds_chat"])

        # Option text includes model.name (model.model_name · effort)
        t1_labels = {val: text for val, _, text in parser.selects["slot_tier1_decision_primary"]}
        self.assertIn("DeepSeek V3.2 主对话 (deepseek-chat · medium)", t1_labels["m_ds_chat"])
        self.assertIn("SystemOne 路由主模型 (decision-model-preview · none)", t1_labels["m_sysone_dec"])

        # tier2_rag_chat allows chat ONLY (m_ds_chat, m_ds_fast), NOT decision-only or embedding
        t2_opts = {val for val, _, _ in parser.selects["slot_tier2_rag_chat_primary"] if val}
        self.assertEqual(t2_opts, {"m_ds_chat", "m_ds_fast"})

        # rag_embedding allows embedding ONLY (m_bge_emb)
        emb_opts = {val for val, _, _ in parser.selects["slot_rag_embedding_primary"] if val}
        self.assertEqual(emb_opts, {"m_bge_emb"})

        # Per-model actions & protocol badges
        self.assertIn("连通测试", html_out)
        self.assertIn("确认删除", html_out)
        self.assertIn('href="/dashboard/admin/models?edit_model=m_ds_chat#model-editor"', html_out)
        self.assertIn('href="/dashboard/admin/models?edit_provider=prov_deepseek#provider-editor"', html_out)
        self.assertIn("OpenAI 兼容", html_out)
        self.assertIn("SystemOne", html_out)
        self.assertIn("deepseek_thinking", html_out)
        self.assertIn("openai_reasoning_effort", html_out)
        self.assertIn("继承 25s", html_out)

        # Editors should be collapsed by default when items exist and no edit_*_id is set
        self.assertIn('<details class="models-editor-details" id="model-editor">', html_out)
        self.assertIn('<details class="models-editor-details" id="provider-editor">', html_out)

    def test_strict_api_key_non_leakage_in_list_and_edit_views(self) -> None:
        cfg = _sample_config(source="file")
        secret_substrings = (
            "sk-sysone-SECRET-ALPHA-1234",
            "SECRET-ALPHA",
            "sk-deepseek-ULTRASECRET-9876",
            "ULTRASECRET",
            "sk-emb-PRIVATE-KEY-5555",
            "PRIVATE-KEY",
        )

        for edit_pid in ("", "prov_deepseek", "prov_sysone"):
            html_out = render_models_config_page(
                cfg,
                edit_provider_id=edit_pid,
                edit_model_id="m_ds_chat" if edit_pid == "" else "",
            )
            for secret in secret_substrings:
                self.assertNotIn(secret, html_out, f"plaintext secret leaked for edit_provider_id={edit_pid!r}")
            # Masked forms must appear
            self.assertIn(mask_api_key("sk-sysone-SECRET-ALPHA-1234"), html_out)
            self.assertIn(mask_api_key("sk-deepseek-ULTRASECRET-9876"), html_out)
            self.assertIn(mask_api_key("sk-emb-PRIVATE-KEY-5555"), html_out)

    def test_edit_provider_and_edit_model_prefill_and_open_editors(self) -> None:
        cfg = _sample_config(source="file")
        html_out = render_models_config_page(
            cfg,
            edit_provider_id="prov_sysone",
            edit_model_id="m_ds_chat",
        )

        # Both editors opened
        self.assertIn('<details class="models-editor-details" id="model-editor" open>', html_out)
        self.assertIn('<details class="models-editor-details" id="provider-editor" open>', html_out)

        # Model editor prefills
        self.assertIn('name="id" value="m_ds_chat"', html_out)
        self.assertIn('name="name" value="DeepSeek V3.2 主对话"', html_out)
        self.assertIn('name="model_name" value="deepseek-chat"', html_out)
        self.assertIn('name="cap" value="chat" checked', html_out)
        self.assertIn('name="cap" value="decision" checked', html_out)
        self.assertIn('name="cap" value="embedding">', html_out)
        self.assertIn('<option value="medium" selected>', html_out)
        self.assertIn('<option value="deepseek_thinking" selected>', html_out)
        self.assertIn('name="timeout_seconds" value="20"', html_out)
        self.assertIn('name="temperature" value="0.2"', html_out)
        self.assertIn('name="enabled" value="1" checked', html_out)

        # Provider editor prefills & password field stays empty + not required on edit
        self.assertIn('name="id" value="prov_sysone"', html_out)
        self.assertIn('name="name" value="SystemOne 决策网关"', html_out)
        self.assertIn('<option value="systemone" selected>', html_out)
        self.assertIn('name="base_url" value="https://sysone.example.edu.cn/v1/systemone"', html_out)
        self.assertIn('name="default_timeout_seconds" value="3.5"', html_out)
        self.assertIn('placeholder="留空保留原密钥；修改 Base URL 域名或协议时需重新填写"', html_out)

        parser = _SecurityAndStructureParser()
        parser.feed(html_out)
        api_key_inputs = [
            attrs
            for tag, attrs in parser.tags
            if tag == "input" and attrs.get("name") == "api_key"
        ]
        self.assertEqual(len(api_key_inputs), 1)
        self.assertEqual(api_key_inputs[0].get("type"), "password")
        self.assertNotIn("value", api_key_inputs[0])
        self.assertNotIn("required", api_key_inputs[0])

    def test_probe_result_card_renders_ok_and_error_states(self) -> None:
        cfg = _sample_config()

        # No probe_result -> card omitted
        html_none = render_models_config_page(cfg, probe_result=None)
        self.assertNotIn("models-probe-card", html_none)

        # Success probe
        html_ok = render_models_config_page(
            cfg,
            probe_result={
                "ok": True,
                "model_id": "m_ds_chat",
                "model_name": "deepseek-chat",
                "protocol": "openai_chat",
                "duration_ms": 342,
                "message": "OpenAI Chat 连通正常",
                "preview": "ok",
            },
        )
        self.assertIn("models-probe-card--ok", html_ok)
        self.assertIn('role="status"', html_ok)
        self.assertIn("连通成功", html_ok)
        self.assertIn("m_ds_chat", html_ok)
        self.assertIn("deepseek-chat", html_ok)
        self.assertIn("342 ms", html_ok)
        self.assertIn("OpenAI Chat 连通正常", html_ok)
        self.assertIn("<pre class=\"models-probe-preview\">ok</pre>", html_ok)

        # Failed probe
        html_err = render_models_config_page(
            cfg,
            probe_result={
                "ok": False,
                "model_id": "m_sysone_dec",
                "model_name": "decision-model-preview",
                "protocol": "systemone",
                "duration_ms": 3005,
                "message": "连通测试失败（timeout）",
                "preview": "",
            },
        )
        self.assertIn("models-probe-card--error", html_err)
        self.assertIn('role="alert"', html_err)
        self.assertIn("连通失败", html_err)
        self.assertIn("3005 ms", html_err)
        self.assertIn("连通测试失败（timeout）", html_err)
        self.assertNotIn("models-probe-preview", html_err)

    def test_empty_config_env_fallback_state(self) -> None:
        empty_cfg = ModelsConfig(providers=(), models=(), slots={}, source="env_fallback")
        html_out = render_models_config_page(
            empty_cfg,
            config_path="/var/lib/private/wechat-relay/models.json",
            notice="当前沿用环境变量派生配置",
            notice_kind="warn",
        )
        self.assertIn("沿用环境变量 · 保存后生成配置文件", html_out)
        self.assertNotIn("已落盘 models.json", html_out)
        self.assertIn('class="form-notice form-notice--warn"', html_out)
        self.assertIn("当前尚未配置任何模型", html_out)
        self.assertIn("当前尚未配置任何提供商", html_out)
        # Both editors open automatically when lists are empty
        self.assertIn('<details class="models-editor-details" id="model-editor" open>', html_out)
        self.assertIn('<details class="models-editor-details" id="provider-editor" open>', html_out)

        parser = _SecurityAndStructureParser()
        parser.feed(html_out)
        # api_key is required when creating a new provider
        api_key_inputs = [
            attrs
            for tag, attrs in parser.tags
            if tag == "input" and attrs.get("name") == "api_key"
        ]
        self.assertEqual(len(api_key_inputs), 1)
        self.assertIn("required", api_key_inputs[0])
        # All 5 slots still present
        for slot_name in CANONICAL_SLOTS:
            self.assertIn(f"slot_{slot_name}_primary", parser.selects)

    def test_htmlparser_xss_and_strict_csp_audit(self) -> None:
        xss_prov = ProviderConfig(
            id="prov_xss",
            name='"><script>alert("prov")</script><img src=x onerror=alert(1)>',
            protocol="openai_chat",
            base_url="https://xss.example.com/v1",
            api_key="sk-xss-TOPSECRET-VALUE-7777",
            default_timeout_seconds=10.0,
            enabled=True,
        )
        xss_model = ModelConfig(
            id="m_xss",
            name='<svg onload="alert(2)">Model</svg>',
            provider_id="prov_xss",
            model_name='gpt-"4"<script>x()</script>',
            capabilities=("chat",),
            reasoning_effort="high",
            reasoning_style="openai_reasoning_effort",
            timeout_seconds=10.0,
            temperature=0.5,
            enabled=True,
        )
        cfg = ModelsConfig(
            providers=(xss_prov,),
            models=(xss_model,),
            slots={SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_xss")},
            source="file",
        )
        html_out = render_models_config_page(
            cfg,
            config_path='/tmp/"><script>alert("path")</script>',
            current_username='admin<img src=x onerror="pwn()">',
            notice='Error: <script>alert("notice")</script>',
            notice_kind="error",
            edit_provider_id="prov_xss",
            edit_model_id="m_xss",
            probe_result={
                "ok": False,
                "model_id": 'm_xss"><script>alert(3)</script>',
                "model_name": '<iframe src="javascript:alert(4)">',
                "protocol": 'openai_chat" onclick="evil()',
                "duration_ms": "12<script>",
                "message": '<b>fail</b> <script>alert(5)</script>',
                "preview": '<img src=x onerror=alert(6)>',
            },
        )

        # Strict HTMLParser audit: zero forbidden tags, zero inline event handlers, zero javascript: URIs, zero style=
        parser = _SecurityAndStructureParser()
        parser.feed(html_out)
        self.assertEqual(parser.forbidden_tags, [])
        self.assertEqual(parser.inline_handlers, [])
        self.assertEqual(parser.js_uris, [])
        self.assertEqual(parser.inline_styles, [])

        # Confirm raw unescaped attack strings do not exist while escaped equivalents do
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<svg onload", html_out)
        self.assertNotIn("<iframe ", html_out)
        self.assertNotIn("TOPSECRET-VALUE", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;prov&quot;)&lt;/script&gt;", html_out)
        self.assertIn("&lt;svg onload=&quot;alert(2)&quot;&gt;Model&lt;/svg&gt;", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;notice&quot;)&lt;/script&gt;", html_out)

    def test_extra_css_uses_tokens_and_responsive_breakpoints(self) -> None:
        self.assertIn(".models-page", MODELS_EXTRA_CSS)
        self.assertIn(".models-slots-grid", MODELS_EXTRA_CSS)
        self.assertIn("@media (max-width: 960px)", MODELS_EXTRA_CSS)
        self.assertIn("@media (max-width: 640px)", MODELS_EXTRA_CSS)
        self.assertIn("var(--green)", MODELS_EXTRA_CSS)
        self.assertIn("var(--teal)", MODELS_EXTRA_CSS)
        self.assertIn("var(--ochre)", MODELS_EXTRA_CSS)
        self.assertIn("var(--rust)", MODELS_EXTRA_CSS)
        self.assertIn("var(--surface)", MODELS_EXTRA_CSS)
        self.assertIn("var(--rule)", MODELS_EXTRA_CSS)
        # Zero hardcoded hex or rgb/rgba color literals in CSS
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", MODELS_EXTRA_CSS))
        self.assertIsNone(re.search(r"\brgba?\s*\(", MODELS_EXTRA_CSS))

    def test_nan_and_inf_numeric_fields_render_safely_without_raising(self) -> None:
        prov = ProviderConfig(
            id="prov_nan",
            name="NaN Provider",
            protocol="openai_chat",
            base_url="https://api.example.com/v1",
            api_key="sk-nan-secret-0001",
            default_timeout_seconds=float("nan"),
            enabled=True,
        )
        model_nan = ModelConfig(
            id="m_nan",
            name="NaN Timeout Model",
            provider_id="prov_nan",
            model_name="deepseek-chat",
            capabilities=("chat",),
            reasoning_effort="default",
            reasoning_style="openai_reasoning_effort",
            timeout_seconds=float("nan"),
            temperature=float("inf"),
            enabled=True,
        )
        model_inf = ModelConfig(
            id="m_inf",
            name="Inf Timeout Model",
            provider_id="prov_nan",
            model_name="deepseek-chat",
            capabilities=("chat",),
            reasoning_effort="default",
            reasoning_style="openai_reasoning_effort",
            timeout_seconds=float("inf"),
            temperature=float("-inf"),
            enabled=True,
        )
        cfg = ModelsConfig(
            providers=(prov,),
            models=(model_nan, model_inf),
            slots={SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_nan")},
            source="file",
        )

        for bad_duration in (float("nan"), float("inf"), float("-inf"), "nan", "inf"):
            html_out = render_models_config_page(
                cfg,
                edit_provider_id="prov_nan",
                edit_model_id="m_nan",
                probe_result={
                    "ok": False,
                    "model_id": "m_nan",
                    "model_name": "deepseek-chat",
                    "protocol": "openai_chat",
                    "duration_ms": bad_duration,
                    "message": "timeout probe",
                },
            )
            self.assertIn("NaN Timeout Model", html_out)
            self.assertIn("耗时 —", html_out)
            self.assertNotIn("nans", html_out.lower())
            self.assertNotIn("infs", html_out.lower())
            self.assertNotIn('value="nan"', html_out.lower())
            self.assertNotIn('value="inf"', html_out.lower())
            self.assertNotIn("temp=inf", html_out.lower())
            self.assertNotIn("temp=-inf", html_out.lower())

    def test_custom_provider_first_ordering_open_flags_and_inline_custom_provider(self) -> None:
        cfg = _sample_config(source="file")
        html_default = render_models_config_page(cfg)

        # Provider section appears first, followed by Model pool, then Business slots
        pos_prov = html_default.index("提供商池（API 端点与密钥）")
        pos_model = html_default.index("模型池与推理强度")
        pos_slot = html_default.index("业务槽位主备组合")
        self.assertLess(pos_prov, pos_model)
        self.assertLess(pos_model, pos_slot)

        # Action links open editors via query params (fixing pure-HTML <details> #hash limitation)
        self.assertIn('href="/dashboard/admin/models?new_provider=1#provider-editor"', html_default)
        self.assertIn('href="/dashboard/admin/models?new_model=1#model-editor"', html_default)
        # Model table displays provider base_url and quick link to edit endpoint/key
        self.assertIn("https://api.deepseek.example.com/v1", html_default)
        self.assertIn("编辑端点/Key", html_default)

        # Model editor supports inline custom provider option and fields
        self.assertIn('value="__custom__"', html_default)
        self.assertIn('name="custom_provider_name"', html_default)
        self.assertIn('name="custom_provider_base_url"', html_default)
        self.assertIn('name="custom_provider_api_key"', html_default)

        # open_provider_editor & open_model_editor force editors open even when items exist
        html_open = render_models_config_page(
            cfg,
            open_provider_editor=True,
            open_model_editor=True,
        )
        self.assertIn('<details class="models-editor-details" id="provider-editor" open>', html_open)
        self.assertIn('<details class="models-editor-details" id="model-editor" open>', html_open)

        # env_fallback with existing env providers auto-opens provider editor for immediate customization
        env_cfg = _sample_config(source="env_fallback")
        html_env = render_models_config_page(env_cfg)
        self.assertIn('<details class="models-editor-details" id="provider-editor" open>', html_env)

        # Strict CSP/XSS audit & optional IDs / password-only inline API key
        parser = _SecurityAndStructureParser()
        parser.feed(html_open)
        self.assertEqual(parser.forbidden_tags, [])
        self.assertEqual(parser.inline_handlers, [])
        self.assertEqual(parser.js_uris, [])
        self.assertEqual(parser.inline_styles, [])

        id_inputs = [attrs for tag, attrs in parser.tags if tag == "input" and attrs.get("name") == "id"]
        self.assertEqual(len(id_inputs), 2)
        for attrs in id_inputs:
            self.assertNotIn("required", attrs)

        inline_key_inputs = [
            attrs for tag, attrs in parser.tags if tag == "input" and attrs.get("name") == "custom_provider_api_key"
        ]
        self.assertEqual(len(inline_key_inputs), 1)
        self.assertEqual(inline_key_inputs[0].get("type"), "password")
        self.assertNotIn("value", inline_key_inputs[0])

    def test_openai_responses_protocol_options_badges_and_edit_preselection(self) -> None:
        cfg = ModelsConfig(
            providers=(
                ProviderConfig(
                    id="prov_openai_resp",
                    name="OpenAI Responses 节点",
                    protocol="openai_responses",
                    base_url="https://api.openai.example.com/v1",
                    api_key="sk-resp-SECRET-4321",
                    default_timeout_seconds=20.0,
                ),
            ),
            models=(
                ModelConfig(
                    id="m_gpt5",
                    name="GPT-5 Mini",
                    provider_id="prov_openai_resp",
                    model_name="gpt-5-mini",
                    capabilities=("chat", "decision"),
                    reasoning_effort="low",
                    reasoning_style="openai_reasoning_effort",
                ),
            ),
            slots={SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_gpt5")},
            source="file",
        )
        html_out = render_models_config_page(
            cfg,
            edit_provider_id="prov_openai_resp",
            probe_result={
                "ok": True,
                "model_id": "m_gpt5",
                "model_name": "gpt-5-mini",
                "protocol": "openai_responses",
                "duration_ms": 210,
                "message": "OpenAI Responses 连通正常",
                "preview": "ok",
            },
        )
        self.assertIn("OpenAI Responses", html_out)
        self.assertIn("OpenAI Responses 连通正常", html_out)
        self.assertNotIn("sk-resp-SECRET-4321", html_out)

        parser = _SecurityAndStructureParser()
        parser.feed(html_out)
        prov_proto_opts = {val: sel for val, sel, _ in parser.selects["protocol"]}
        self.assertEqual(
            prov_proto_opts,
            {"openai_chat": False, "openai_responses": True, "systemone": False},
        )
        custom_proto_opts = {val: sel for val, sel, _ in parser.selects["custom_provider_protocol"]}
        self.assertEqual(
            custom_proto_opts,
            {"openai_chat": True, "openai_responses": False, "systemone": False},
        )


if __name__ == "__main__":
    unittest.main()
