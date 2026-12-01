# 2026-12-01 全仓审计修复计划

针对 2026-12-01 全仓代码审计报告中的 20 项问题（12 项 Must fix + 6 项 Should fix + 2 项 Nice to have），按文件零冲突分波次并行修复、增量提交。

## 分波次与文件所有权

- **Wave 0（公共基础）**：`support_backend/shared.py`、`tests/test_shared.py`
  - 修复 `extract_json_object`、`env_float`、`safe_token`、`truncate_utf8`。
  - 统一提供 `validate_http_base_url`、`normalized_url_origin`、`atomic_write_text`。
- **Worker A（DB / Auth / Model / LLM）**：`schema.py`、`db.py`、`auth.py`、`model_config.py`、`llm_client.py`、`decision_client.py` 及对应单测。
  - 修复 #1（DB 关联与 `staff_case_reply`）、#2（`upsert_provider` 跨域名密钥保护 + SSRF/禁用重定向）、#3（`verify_dashboard_user` 锁外 PBKDF2 + 哑哈希 + `auth.py` 加固）、#6（`include_triage_content` 修复失败单测 + 每日计数表防 7 天清理失真）、#8（`decision_errors_24h`）、#11（`preset_drafts` 乐观锁 + 通知游标截断）、#13（客户端复用/关闭、400/422 精准降级、`NaN`/空回复）、#14（缺失索引、有界已结案查询、去 `last_seen_epoch` 每请求写入）、#17（DB/LLM 死代码）。
- **Worker B（Pipeline / Filters / Responder / Presets / RAG Core）**：`filters.py`、`pipeline.py`、`responder.py`、`knowledge.py`、`presets.py`、`preset_workflow.py`、`rag_pipeline.py` 及对应单测。
  - 修复 #5（`clarify_generator` 移出事件循环、抢占代次保护、调度器异常/死循环/吞消息保护）、#7（`build_tier2_index` / `reload_from_dir` 接入 `model_router` + 校验热重载返回值）、#9（紧急求助误报/漏报 + 续聊匹配修正）、#10（`rag_pipeline` 单文件容错与原子写）、#18（模板防同名覆盖、`should_create_draft` 严格布尔、PII 手机号/官方邮箱）。
- **Worker C1（Articles / Obsidian / RAG & Models UI）**：`articles.py`、`obsidian_cleaner.py`、`dashboard_rag.py`、`dashboard_models.py` 及对应单测。
  - 修复 #10（`manifest.json` 墓碑/保护标记 + 锁保护 + 损坏不清空、`font-size: 0` 正文保护、坏文件不崩 RAG 页）、#13（`dashboard_models` `NaN` 防护）、#17（死 CSS）、#20（`obsidian_cleaner` 括号规则与正文保留）。
- **Worker C2（Monitor & Eval Stack）**：`monitor.py`、`dashboard_monitor.py`、`eval_schema.py`、`eval_workspace.py`、`eval_runner.py`、`eval_export.py`、`dashboard_eval.py` 及对应单测。
  - 修复 #2（监控禁重定向 + SSRF + 关闭 `HTTPError` + 2 MiB `/models` 上限）、#7（`models.json` 禁用时不回退 `.env`）、#8（动态 `index_dir`/`dynamic_corpus_dir`、SystemOne 深度探活 schema、`run_sandbox_probe` 复用 `_seed_case_fixture` 并关闭 `SupportStore`）、#11（CSV 公式注入 + 带杠手机号脱敏）、#12（原子写报告 + 坏 JSON 容错 + 报告 ID 防冲突）、#14（独立监控线程池 + 轻量标题扫描替代全语料 NLTK 分块）、#15（`judge_verdict`/`occurrence_count`/`q` 预填）、#17（删除约 665 行独立 demo 死代码）。
- **Worker D（Ingress / Relay / CLI / Deploy）**：`app.py`、`relay_receiver.py`、`support_backend/__main__.py`、`rag-poc/rag_poc/cli.py`、`deploy/*`、`wechat-*.service`、`Dockerfile`、`restart-wechat-dev-test.sh`、`README.md` 及对应单测。
  - 修复 #3（Nginx `X-Forwarded-For` + `/relay/*` 强制 HTTPS + `location /` + 90s 超时）、#4（非 ASCII `compare_digest`、`RELAY_INGEST_TOKEN`/`RELAY_ADMIN_TOKEN` 拆分、云托管鉴权加固、`WECHAT_FORWARD_FAIL_OPEN` 默认 `false`）、#6（`relay-events.jsonl` 7 天清理 + `to_thread` 非阻塞）、#12（字体挂载 + `wechat-dev-test.service` 路径修复）、#15（`case_id` 边界 + `strip_model_links` 中文截断）、#16/#17（删死代码 + 修正 `README` 测试命令 + 补单测）、#18（客服消息字节上限 + token `40001/40014/42001` 刷新）、#19/#20（`Dockerfile` 非 root、`.env.example` 安全默认、CLI/NLTK/重启脚本修复）。
- **Worker E（Dashboard Web & Notifications）**：`dashboard.py`、`dashboard_pages.py`、`dashboard_inbox.py`、`dashboard_librarian.py`、`notifications.py` 及对应路由/页面单测。
  - 修复 #1（`trigger_kind="staff_case_reply"`）、#3（认证 `to_thread` + 登录限流）、#7（6 处草稿生成接入 `model_router`）、#8（`_monitor_from_request` 崩溃 + `_eval_workspace_from_request` 实时索引/语料 + `include_triage_content=True`）、#11（草稿发布先验 intent 与乐观锁 + 通知游标修正）、#12（`next` URL 编码 `&`）、#14（`get_staff_case_with_messages`、`tab=="cases"` 才跑语料校验）、#15（`maxlength="600"`/`max_bytes=8192`、4 处大整型校验、保留 `admin` 账户防循环、`reviewer_only` 首页、inbox `fromisoformat`）、#16（补缺失路由单测）、#17（删 `_overview_panels` 与 220 行重复默认图表）、#19（缓存 `_minify_css`）。

## 跨模块接口约定（锁定）

1. `SupportStore.dashboard_admin_analytics(*, now_epoch=None, include_triage_content=False)`：默认 `False` 不含读者正文/回复预览；`dashboard.py` 仅在管理页分诊明细视图显式传 `include_triage_content=True`。
2. `SupportStore.get_staff_case_with_messages(case_id: int) -> dict[str, Any] | None`：定向查单工单及消息。
3. `SupportStore.update_preset_draft(..., expected_updated_at_epoch: float | None = None)` / `mark_preset_draft_published(..., expected_updated_at_epoch: float | None = None)` / `reject_preset_draft(..., expected_updated_at_epoch: float | None = None)`：均校验 `status = 'draft'`，不匹配返回 `None`。
4. `SupportStore.poll_manual_reply_notifications(...)` 返回包含 `"has_more": bool`，截断时 `latest_id` 为本批最后一条 `notification_id`。
5. `SupportPipeline.deliver_staff_reply(..., trigger_kind="staff_case_reply")` 用于工单回复，`"staff_dashboard_reply"` 用于收件箱直接回复。
6. `EvalWorkspace(..., dynamic_corpus_dir: Path | None = None)`；`validate_eval_cases(..., dynamic_corpus_dir: Path | None = None)`。

## 完成状态（2026-12-01）

- 全部 6 个并行 `git worktree` 分支已完成单测并无冲突合入 `master`，临时 worktree 均已清理。
- 回归验证：`rag-poc/.venv/bin/python -m unittest discover -s tests` **351/351 OK**，`PYTHONPATH=rag-poc rag-poc/.venv/bin/python -m unittest discover -s rag-poc/tests` **31/31 OK**，`rag-poc/.venv/bin/python -m support_backend eval --layer deterministic` **60/60 Filter, 54/54 Alias, 0 Validation Errors**。

## 次轮剩余 20 项清理完成状态（2026-12-01）

- 已完成 `support_backend/__init__.py` PEP 562 懒加载及共享 HTML/提示工具统一，并在 4 条并行 `git worktree` 中完成剩余全部 20 项修复且无冲突合入 `master`，临时 worktree 全部移除。
- 最终全量验证：`rag-poc/.venv/bin/python -m unittest discover -s tests` **379/379 OK**，`PYTHONPATH=rag-poc rag-poc/.venv/bin/python -m unittest discover -s rag-poc/tests` **33/33 OK**，`rag-poc/.venv/bin/python -m support_backend eval --layer deterministic` **60/60 Filter, 54/54 Alias, 0 Validation Errors**，`nginx -t` 通过。

## Review 回归修复与两项路由升级完成状态（2026-12-01）

- 已完成 `ponytail-review` 检出的全部 24 项问题修复，并落地两项讨论定稿的产品升级：
  1. 紧急求助改为“极简无歧义离线硬正则 + Decision Model `route="emergency"` 语义路由”。
  2. 已结案工单续聊/重开窗口由 2 小时扩至 72 小时（`SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS=259200`）并接入 Decision Model `case_relation`。
- 最终全量验证：`rag-poc/.venv/bin/python -m unittest discover -s tests` **405/405 OK**，`PYTHONPATH=rag-poc rag-poc/.venv/bin/python -m unittest discover -s rag-poc/tests` **35/35 OK**，`eval --layer deterministic` **60/60 Filter, 54/54 Alias, 0 Validation Errors**，`render_snapshots.py` 7/7 通过，`nginx -t` 与 `node --check`（7/7 脚本）通过。
