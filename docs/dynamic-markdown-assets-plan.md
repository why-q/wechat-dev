# 动态 Markdown 知识与规则迁移方案（Approved）

> 状态：已定稿并启动实施 · 批准日期：2026-12-08  
> 迁移前全量备份：`/root/backups/wechat-relay-pre-migration-20261208-151016`（13.2 MB，`185` 项 SHA256 校验、SQLite `PRAGMA integrity_check=ok`、Git bundle 与 `restore.sh --dry-run` 全部通过）

## 1. 目标与范围

### 构建目标（Building）
将系统中所有硬编码或半只读的业务资产迁移为可在线编辑、修改、增删、批量导入导出并支持原子热重载的运行时 Markdown 文件，统一托管于 `/var/lib/private/wechat-relay/`：

1. **`0.` 向量检索语料与 `9.` 背景资料**（`corpus/`）：从 `rag-poc/corpus/` 首次幂等迁入可写目录，消除静态只读不可删/不可编辑限制；补齐在线编辑、直接创建/上传、单篇/批量删除及 `0.*` 变更自动触发索引重建。
2. **`1.` 固定答案卡片**（`presets/`）：按 `preset_id` 去重首次幂等迁入可写目录（线上实盘中动态 `1. 图书借阅期限与续借规则.md` 以不同文件名覆盖静态 `1. 图书续借.md`，必须按 `preset_id` 而非文件名去重）；补齐任意卡片删除、新建与规范 `1.*.md` 经确定性护栏校验后直接热发布生效，同时保留暂存区「AI 生成草稿 → 双审」入口。
3. **10 个系统固定回复模板 + 自定义模板**（`templates/`）：将原散落于 `filters.py`、`responder.py` 和 SQLite `builtin_template_overrides` 的 10 个固定模板（`greeting`、`vague_complaint`、`unknown`、`emergency`、`feedback`、`fallback`、`reopened_case_followup`、`default_clarify`、`gray_enroll_added`、`gray_enroll_already`）迁为独立 `.md` 文件，迁移时优先继承 SQLite 已有线上覆写；系统必需槽位可编辑、上传替换与一键恢复默认但禁止彻底删空（磁盘文件异常时自动回退保底文案并向健康监控告警），自定义模板可自由增删。
4. **前置过滤与续接兜底规则**（`filters/`）：将 `filters.py` 的问候词集、噪音词集与微信占位符正则、读者短致谢自动结案正则、安全/医疗紧急规则（含借书排除与现场覆盖）、人身被困规则（含物品/储物柜排除）、意见反馈规则（含荐购/提问排除）及工单续接兜底规则全量迁为按组拆分的 `.md` 文件，支持增删改、启停切换、ReDoS 校验、实时单句试测与紧急/反馈/致谢确定性回归门控。

### 非本次范围（Not building）
- LLM 系统提示词（Tier 1b 决策、Tier 2 RAG、模板草稿生成与 AI 终审、评测裁判）
- `learned_rules.py` 隐私/个案准入安全护栏正则
- 微信云托管 `app.py` 断网维护静态兜底文案（独立隔离容器，不读自建盘）
- `/etc/wechat-relay.env` 中的灰度入组口令与模型/微信凭据
- 管理后台页面品牌名称与静态 Logo

## 2. 已确认的 4 项关键决策

1. **统一后台入口**：所有 Markdown 资产统一并入 `/dashboard/admin/rag`（升级为「知识与规则」资产库），顶栏 7 个分类页签：`全部 | 0. 向量检索 | 1. 标准卡片 | 固定模板 | 过滤规则 | 9. 背景资料 | 暂存文档`。`/dashboard/presets` 专注草稿双审与自学习词库，内置模板卡片读写同步切换至 `TemplateCatalog` 并提供直达 Markdown 编辑器链接。
2. **系统模板保护**：10 个系统必需模板槽位不可彻底删除，仅支持编辑、上传替换与恢复默认；新增自定义模板可自由增删。
3. **范围聚焦**：仅迁移上述 4 类核心资产，不改动 LLM 提示词与云托管 `app.py`。
4. **`1.*.md` 直接导入**：管理员直接上传规范 `1.*.md` 经确定性护栏校验（YAML 结构、ID 唯一、别名无冲突、正文 ≤ 1800 UTF-8 字节、无隐私/个案信息）通过后直接热发布生效；原有暂存区「AI 生成草稿 → 双审」流程完整保留。

## 3. 架构方案与线上实盘基线

采用**单一可写运行时根目录 + 首次幂等 Seed 迁移**（弃选「双目录叠加 + 墓碑文件」与「单大文件」）：

```text
/var/lib/private/wechat-relay/          # systemd StateDirectory (65534:65534, 0700)
├── corpus/                             # 20 篇已有动态 0.* + 5 篇种子 0.* + 3 篇种子 9.* = 28 篇
├── presets/                            # 5 篇已有动态 1.* + 1 篇种子 1. 图书预约.md = 6 篇（按 preset_id 去重）
├── templates/                          # 10 份系统模板 .md（继承 SQLite builtin_template_overrides）+ 自定义模板
├── filters/                            # 7 份默认过滤规则 .md + 自定义规则
├── .seed-state.json                    # 按类别记录幂等完成状态，已删文件绝不复活
├── articles/                           # 保持不变：暂存上传与 manifest.json
└── index_v2/                           # 保持不变：运行时 Tier 2 向量索引
```

环境变量增量保持最小：沿用现有 `SUPPORT_DYNAMIC_CORPUS_DIR`、`SUPPORT_DYNAMIC_PRESETS_DIR`，仅新增可选 `SUPPORT_TEMPLATES_DIR`、`SUPPORT_FILTERS_DIR`、`SUPPORT_SEED_ASSETS_DIR`（均自动提供安全默认值）。

## 4. 四阶段独立交付计划

- **阶段 1（`0.`/`9.`/`1.` 统一托管与 CRUD）**：新增 `support_backend/assets_migration.py` 实现四类资产幂等 Seed 与 `.seed-state.json`；改造 `presets.py`、`knowledge.py`、`rag_pipeline.py`、`eval_*` 支持单一可写目录；补齐 `0.`/`9.` 在线编辑/新建/删除与 `1.` 删除/直接导入。
- **阶段 2（10 个系统固定模板 Markdown 化）**：新增 `support_backend/templates.py` 与 `data/seed-assets/templates/*.md`（10 份）；接入 `responder.py`、`pipeline.py`、`learned_rules.py`、`monitor.py` 与后台固定模板 CRUD/重置/导入导出。
- **阶段 3（过滤规则引擎 Markdown 化）**：新增 `support_backend/filter_rules.py` 与 `data/seed-assets/filters/*.md`（7 份）；改造 `filters.py`、`pipeline.py`、`db.py`、`learned_rules.py`、`eval_schema.py` 与 `monitor.py`；上线 ReDoS 校验、单句实时试测（`POST /dashboard/admin/rag/filters/test`）与保存前确定性回归门控。
- **阶段 4（批量导入导出、备份联动与收口）**：支持多 `.md`/`.zip` 资产批量导入导出、历史备份/恢复新增 `include_assets`/`restore_assets`、新增 `migrate-assets` / `export-assets` CLI、更新 `wechat-relay.service`、`BACKGROUND.md`、`docs/*.md`、`PROGRESS.jsonl` 并重建 Noto Serif SC 字体子集。

## 5. 验证与回滚基准

- 自动化测试：`rag-poc/.venv/bin/pytest -q`（全量原有 770+ 测试 + 新增迁移/模板/过滤/路由/集成测试全部通过）。
- 确定性评测：`rag-poc/.venv/bin/python -m support_backend eval --layer deterministic`（零回归）。
- 实盘上线：先 `--dry-run` 核对无覆盖冲突 → 正式执行 `migrate-assets` → 重载 `wechat-relay.service` → 校验 `/healthz`、7 页签资产数与全功能端到端测试。
## 6. 二期扩展：LLM 提示词与业务策略规则迁移（2026-12-08 补充）

在第一阶段 4 类资产（`corpus/`、`presets/`、`templates/`、`filters/`）上线后，进一步将剩余硬编码 LLM Prompt 与业务策略护栏迁移至统一可写根目录：

1. **`prompts/`（`SUPPORT_PROMPTS_DIR`，8 份系统必需 + 自定义）**：`tier1_decision.md`、`tier1_decision_chat_wrapper.md`、`tier2_rag_synthesis.md`、`clarify_question.md`、`preset_draft_generate.md`、`preset_auto_scan.md`、`preset_dual_audit.md`、`eval_semantic_judge.md`。采用单趟占位符替换（保留 JSON 字面 `{}`），强制校验必需占位符与结构化决策键，必需槽位禁删并支持一键恢复默认。
2. **`policies/`（`SUPPORT_POLICIES_DIR`，4 份系统必需 + 自定义）**：`learned_guardrails.md`、`preset_and_redaction_guardrails.md`、`article_cleaning_rules.md`、`site_branding.md`。正则字段复用 ReDoS 安全校验，站点品牌（名称/单位/页脚/登录标题/长文出处格式）热生效至页面与 RAG 引用。
3. **后台统一**：`/dashboard/admin/rag` 扩展为 9 页签（新增「LLM 提示词」与「策略规则」），同步接入导入导出、`history/{backup,restore}` 与 `ServiceMonitor`。微信云托管 `app.py` 断网兜底文案支持 `WECHAT_MAINTENANCE_FALLBACK_REPLY` 环境变量覆盖。
