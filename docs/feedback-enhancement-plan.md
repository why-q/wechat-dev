# 决策分流反馈增强（自学习关键词/正则库）设计方案

> 状态：已定稿（Approved） · 拟定日期：2026-12-03

### 已确认决策
1. **晋升策略**：置信度较低（达到候选门槛但未达自动门槛，或仅单次命中）进入后台候选池由馆员批准；**≥2 位独立读者高置信度命中即自动生效**。
2. **覆盖范围**：覆盖所有无工单固定分流目标——`preset`（固定模板）、`greeting`（问候）、`vague_complaint`（模糊抱怨）、`unknown`（超范围）与 `invalid`（纯噪音/致谢）。（`emergency` 与 `staff_action` 仍受硬正则与决策模型保护，不自动沉淀。）
3. **落盘方式**：运行时通过 SQLite 持久化并内存热加载（便于命中统计与误判一键熔断）；同时提供独立 CLI 回写工具 `python -m support_backend export-learned-rules`，按需将已生效的 `preset` 精确词回写至 `1.*.md` 的 `aliases`，其余规则导出为可审查/入库的词库 JSON。

## 1. 背景与目标

当前消息处理链路为：

`Filter (filters.py)` → `Tier 1a 精确别名 (presets.py)` → `Tier 1b 决策模型 (responder.py)` → `Tier 2 RAG (knowledge.py)`

其中：
- `filters.py` 的 `_GREETING_EXACT_TOKENS` 仅硬编码 13 个问候词；
- `presets.py` 仅匹配静态/动态 `1.*.md` 中手工维护的 `aliases`（整句对称归一化匹配）。

**目标**：建立「Tier 1b 高置信度分流 → 安全准入 → 词库沉淀 → 前置确定性直返 → 误判自动熔断」闭环。对于高频重复的问候和固定模板问法，逐步从 Tier 1b 模型推理下沉至本地零延迟匹配，降低响应耗时与模型 Token 成本。

---

## 2. 核心设计原则与风险边界

直接把决策模型结果写入正则库存在三大风险，方案必须前置约束：

1. **防子串误杀（整句精确 vs 泛化正则分层）**
   - **整句精确词（`exact`）**：经 `NFKC`、去表情、去首尾标点、空白折叠、小写化后的整句完全匹配。零子串误杀风险，例如 `"早上好"` 不会拦截 `"早上好，我校园卡丢了"`。**允许高门槛自动晋升**。
   - **泛化正则（`regex`）**：如 `^(?:早上|中午|晚上)好[呀啊吗]?$`，覆盖面大但误杀风险高（容易劫持报错、投诉、复合诉求）。**禁止纯自动生效**，必须人工确认并通过评测集回归拦截。
2. **防隐私泄露（确定性护栏）**
   - 读者原文可能包含学号、姓名、手机号、具体书名或日期。任何疑似含个人/个案信息的文本一律拒绝入库，严格守住项目隐私红线。
3. **防模型误判自我固化**
   - 仅信任带校准概率的 `/v1/systemone`（`openai_chat` 兜底不参与全自动晋升，`confidence is None` 不参与自动晋升）；
   - 引入**多读者独立命中阈值**（`>= 2` 个不同读者）与**负反馈自动熔断**（审计标一次误判即立刻停用并拉黑）。

---

## 3. 前置代码修复（现状排查发现）

阅读 [responder.py](../support_backend/responder.py#L756-L778) 发现：
- `decision_route == "greeting"` 分支目前将 `decision_confidence`（实际为 `preset_ans.confidence`）写入 `TriagePlan.decision_confidence`，而非 `route_ans.confidence`。
- **修复**：在 `TriagePlan` 中显式保留 `route_confidence`（或在 `greeting`/`vague_complaint`/`unknown` 分支写入 `route_confidence`），确保问候置信度门控读取的是正确的 `route` 置信度。

---

## 4. 端到端闭环架构

```mermaid
flowchart TD
    A[Tier 1b 决策完成<br/>decision_preset / decision_greeting] --> B{前置条件检查<br/>单条消息 / 非澄清轮 / 无活跃工单 / systemone}
    B -->|不满足| X1([跳过捕获])
    B -->|满足| C{高置信度门槛<br/>greeting >= 0.92<br/>preset: route>=0.90 且 preset>=0.92}
    C -->|未达标| X1
    C -->|达标| D{确定性安全护栏<br/>长度2~18 / 无PII数字URL / 无报错投诉紧急词 / 无冲突}
    D -->|拦截| X1
    D -->|通过| E[写入 learned_routing_rules<br/>status=candidate<br/>记录去重 reader_hash]

    E --> F{晋升通道}
    F -->|通道A 自动晋升<br/>仅 exact + >=2 独立读者 + 0 误判| G[status=active<br/>source=auto_promoted]
    F -->|通道B 人工审核<br/>单次 exact 或聚合 regex| H[后台候选池<br/>馆员一键批准 + 60题 eval 回归]
    H -->|批准通过| I[status=active<br/>source=human_approved]
    H -->|驳回| J[status=denylisted<br/>永不再提议]

    G --> K[内存热重载<br/>Filter 问候词 / Tier 1a 词库]
    I --> K
    K --> L[后续读者消息零延迟命中<br/>stage_path=learned_exact / learned_regex]
    L --> M{分诊审计 triage_feedback}
    M -->|标为误判| N[自动熔断 status=revoked + denylist<br/>立即热重载移除]
```

---

## 5. 五大核心模块设计

### 5.1 信号捕获（Capture）
在 `responder.py` 完成 `TriagePlan` 落库后异步/轻量触发（绝不阻塞回发）：
- **仅捕获场景**：
  - `stage_path == "decision_greeting"`（目标：`target_kind="greeting"`, `target_id="greeting"`）
  - `stage_path == "decision_preset"`（目标：`target_kind="preset"`, `target_id=plan.preset_id`）
- **硬性上下文门槛**：
  - `batch.message_count == 1`（排除多条拼接消息）
  - `plan.clarified_already is False`（排除澄清追问轮）
  - `active_case is None`（排除工单续聊上下文）
  - 决策来源为 `systemone`（`openai_chat` 兜底仅允许进入人工候选池，不允许自动晋升）
- **置信度门槛**（均支持环境变量覆盖）：
  - `SUPPORT_LEARN_GREETING_MIN_CONFIDENCE = 0.92`
  - `SUPPORT_LEARN_PRESET_MIN_ROUTE_CONFIDENCE = 0.90`
  - `SUPPORT_LEARN_PRESET_MIN_CONFIDENCE = 0.92`

### 5.2 确定性安全护栏（Admission Gate）
复用并扩展 [preset_workflow.py](../support_backend/preset_workflow.py) 的检查逻辑，以下任一命中即丢弃：
1. **归一化后长度**：`< 2` 或 `> 18` 个字符（过短易冲突，过长多为个案长句）；
2. **格式限制**：含换行符、URL、书名号 `《》`；
3. **隐私/个案脱敏**：含连续 `>= 5` 位数字（学号/卡号/手机号/日期编号）、邮箱、或个案人称词（如 `我的学号`、`我借的`、`帮我查`）；
4. **负向高危词拦截**：含紧急词、投诉词、报错排障词（如 `报错`、`失败`、`不行`、`不了`、`扣费`、`罚款`、`投诉`、`锁`、`火`、`晕`、`坏了`、`退`）；
5. **冲突与黑名单校验**：
   - 不与 `gray_enroll_keyword`、`_GREETING_EXACT_TOKENS`、`_INVALID_EXACT_TOKENS`、`1.*` 现有 `aliases` 冲突；
   - 不在 `denylisted` / `revoked` 黑名单中；
   - 若同 `normalized_pattern` 已存在但指向**不同** `target_id`（说明语义有歧义），立即标记冲突并拉黑，禁止自动学习。

### 5.3 两级晋升机制（Promotion）
- **通道 A：整句精确词自动晋升（可选开关，默认先观察后开启）**
  - 条件：`match_type == "exact"` + `distinct_readers_count >= 2`（30 天内至少 2 位不同读者触发）+ 关联 `triage_runs` 零负反馈。
  - 动作：状态改为 `active`（`source="auto_promoted"`），触发内存热重载。
- **通道 B：后台候选池人工确认 & 泛化正则提议**
  - 单次命中即入候选池，馆员在后台可一键「批准生效」或「拉黑」。
  - **正则规则（Phase 3）**：仅由馆员手工编写或由 `preset_workflow` 对同类高频候选聚类提议（强制要求 `^...$` 全句锚定、禁止贪婪通配 `.*` 防 ReDoS 与越界匹配）；批准前**强制在服务端跑一遍 `data/eval/eval_cases.v1.jsonl` 确定性回归**，若导致任意已有用例路由改变即阻止上线并展示冲突用例。

### 5.4 运行时匹配与优先级（Runtime Matching）
严格保持现有安全优先级不变：
1. `filters.py`：`classify_message(..., extra_greeting_tokens: frozenset[str] = frozenset())`
   - 仍在 `gray_enroll` 之后、`_GREETING_EXACT_TOKENS` 之后做整句精确匹配；
   - 命中返回 `FilterDecision(category="greeting", reason="learned_greeting")`。
2. `presets.py`：`PresetCatalog` 增加可选 `learned_exact_map` 与 `learned_regex_rules`（只读快照，热重载原子替换）：
   - 优先匹配手工 `1.*.md` `aliases`（`stage_path="exact_alias"`）；
   - 再匹配已生效自动精确词（`stage_path="learned_exact"`）；
   - 最后匹配已审核锚定正则（`stage_path="learned_regex"`）；
   - 若对应 `preset_id` 已被下线/删除，自动忽略该学习规则。
3. **审计追踪**：`triage_runs` 新增 `learned_rule_id`（可空），清晰区分手工规则与自学习规则的命中占比及节省的 Tier 1b 调用耗时。

### 5.5 负反馈自动熔断与清理（Rollback & Decay）
- **一键熔断**：馆员在 `/dashboard/admin` 分诊审计中，只要对某条 `learned_exact` / `learned_regex` 命中记录标记「误判」，后端事务内自动将对应 `rule_id` 置为 `revoked`（写入黑名单防复发）并触发热重载。
- **自然衰减**：超过 90 天零命中的 `auto_promoted` 规则可定期归档/停用，防止词库膨胀。

---

## 6. 数据库表结构草案（`SCHEMA_VERSION = 8`）

新增 `learned_routing_rules` 表（位于 `library-support.db`）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` | `INTEGER PRIMARY KEY` | 规则 ID |
| `target_kind` | `TEXT NOT NULL` | `greeting` \| `preset` |
| `target_id` | `TEXT NOT NULL` | `greeting` 或 `1.*` 的 `preset_id` |
| `match_type` | `TEXT NOT NULL` | `exact` \| `regex` |
| `normalized_pattern` | `TEXT NOT NULL UNIQUE` | 归一化精确词或锚定正则 |
| `raw_example` | `TEXT NOT NULL` | 脱敏通过的代表性原文（最长 32 字） |
| `status` | `TEXT NOT NULL` | `candidate` \| `active` \| `revoked` \| `denylisted` |
| `source` | `TEXT NOT NULL` | `auto_promoted` \| `human_approved` \| `captured` |
| `min_confidence` | `REAL` | 历史命中最低置信度 |
| `max_confidence` | `REAL` | 历史命中最高置信度 |
| `capture_count` | `INTEGER NOT NULL DEFAULT 1` | 决策模型高置信捕获次数 |
| `distinct_readers_count` | `INTEGER NOT NULL DEFAULT 1` | 独立读者数（基于加盐 `reader_hash` 去重） |
| `reader_hashes_json` | `TEXT NOT NULL DEFAULT '[]'` | 仅存截断哈希列表（最多保留 10 个，不存明文 OpenID） |
| `hit_count` | `INTEGER NOT NULL DEFAULT 0` | 生效后前置直返命中次数 |
| `last_hit_at_epoch` | `REAL` | 最近一次前置命中时间 |
| `created_at_epoch` | `REAL NOT NULL` | 创建时间 |
| `promoted_at_epoch` | `REAL` | 生效时间 |
| `updated_by` | `TEXT NOT NULL DEFAULT ''` | 操作馆员用户名或 `system:auto` |
| `revoke_reason` | `TEXT NOT NULL DEFAULT ''` | 熔断/拉黑原因 |

另在 `triage_runs` 增加可空列 `learned_rule_id INTEGER`。

---

## 7. 分阶段落地计划

| 阶段 | 范围 | 预期收益与风险控制 |
|---|---|---|
| **Phase 1（MVP）** | 修复 `greeting` 置信度透传；建表 + 信号捕获 + 安全护栏 + 后台「候选池」人工一键批准/拉黑 + `exact` 热重载 + 误判自动熔断 | **零误杀风险**，快速跑通闭环并积累真实高置信样本分布 |
| **Phase 2（自动晋升）** | 开放 `SUPPORT_AUTO_LEARN_ENABLED`（支持 `shadow` / `on` / `off`），满足 `>=2` 独立读者 + 高置信度自动晋升 `exact` 词库 + 后台节省统计卡片 | 减少人工操作，灰度观察 1 周确认误杀率为 0 后全开 |
| **Phase 3（泛化正则）** | 高频候选聚类 + AI 提议全句锚定正则 + `eval_cases.v1.jsonl` 自动回归门控 | 覆盖「早上好呀/下午好/晚上好」等变体，进一步压降 Tier 1b 调用量 |

---

## 8. 待确认决策点

1. **晋升策略**：一期是否先「全部进候选池、馆员一键批准」，还是直接开启「≥2 独立读者自动晋升」？
2. **覆盖范围**：一期仅覆盖 `preset` + `greeting`，还是同步纳入 `vague_complaint` / `invalid` 噪音词？
3. **落盘方式**：批准的 `preset` 精确词是仅存 SQLite 热加载（便于统计命中与一键熔断），还是同时回写到动态 `1.*.md` 的 `aliases`？
