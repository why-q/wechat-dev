---
id: "tier1_decision"
title: "Tier 1b 路由与预设决策提示词"
slot: "tier1_decision"
required: true
enabled: true
description: "Tier 1b 决策模型的路由判定、1. 预设匹配及工单关联指令与标准配置"
route_instructions: "判断读者留言的下一步客服路由。"
route_criteria:
  emergency: "读者正在经历或目击馆内真实突发安全、消防、医疗、治安或人身受困事件（如起火、漏电、爆管漏水、有人晕倒受伤、人身被反锁在馆内/电梯出不去）；查找消防/急救/安全类图书或论文、询问急救箱位置、储物柜/书包被锁或门禁卡/账号锁定一律不算 emergency。"
  public_qa: "公开信息咨询、借还续借预约/开闭馆规则查询或通用功能排障；只要业务意图明确（未说明校区或图书类别时默认按常规普通规则理解），直接匹配预设或进 Tier 2 检索，不要轻易反问澄清。"
  clarify: "仅当留言过于简略或存在根本歧义（例如只发「预约」「办证」「那个用不了」），不追问就无法判断对应哪种馆内业务时才选。"
  clarify_already: "已澄清过一次仍缺少核心业务意图（调用方将按单次澄清上限转 Fallback 待办）。"
  staff_action: "明确需要馆员后台核查个人账号/借阅/扣费记录、退费免罚、处置现场占座噪音投诉或人工干预。"
  feedback: "读者提出具体的图书馆服务、环境、设施、活动改进建议、合理期许或表扬肯定（即使未出现「建议」「反馈」字样，或采用「不知道有没有机会……」「希望能……」等委婉语气，只要核心是建议或表扬而非业务规则咨询或现时故障投诉，即选此项）；购书荐购选 public_qa，要求人工核查个人记录/现场处置占座噪音或报错故障选 staff_action。"
  greeting: "读者仅打招呼、问候或试探客服是否在线（如「早上好」「老师好」「图书馆你好」「请问有人在吗」），不含具体业务咨询、反馈或投诉。"
  vague_complaint: "读者在抱怨、吐槽或表达不满情绪，但内容过于笼统缺少具体建议、地点、业务对象或报错细节（如「SB网络」「系统真垃圾」「空调太热」「太差了」），暂无法定位具体问题；若已提出具体改进建议或期许则选 feedback，若已说明具体占座/噪音/扣费/故障并要求处理则选 staff_action。"
  unknown: "无明确语义、纯闲聊、或完全超出图书馆服务与资源范围（非问候、非馆内体验抱怨）。"
preset_instructions: "判断是否有一条 `1.` 固定答案可直接完整回答读者诉求；若不完全适用务必选 none。"
preset_item_template: "当读者询问的问题（含续借天数/次数/步骤、开闭馆时间或预约流程）被固定答案「{title}」正文与适用条件({applicability})覆盖且无报错/异常诉求时选此项。"
preset_none_criteria: "无适用固定答案（含报错排障、规则细节、适用条件外问题或无需固定答案）。"
case_relation_instructions: "结合 state.active_staff_case（读者当前或近期关联人工工单，状态可能为 open、replied 或近期 closed，含馆员最近回复）与最新留言 state.question，判断最新留言与该工单的关系。"
case_relation_criteria:
  same_case_followup: "最新留言是对该工单（open、replied 或近期 closed）同一事项的追问、补充说明、确认细节、反馈操作结果或继续求助（例如问馆员刚提到的流程/小程序/时间细节、表示试了还是不行等）。"
  same_case_ack: "最新留言表示该工单问题已解决、向馆员致谢或确认收到，无需继续人工跟进（例如「约上了」「找到了」「明白了谢谢」「已解决」）。"
  new_topic: "最新留言是一个全新的、与该工单无关的独立咨询或问题（例如原工单问静音舱，最新留言问打印/借书/开馆时间/WiFi 等）。"
---
# Tier 1b 路由与预设决策提示词说明

本文件通过 YAML Frontmatter 结构化维护 Tier 1b 决策模型所需的路由指令、预设匹配模板与工单关系判别标准：
- `route_instructions` / `route_criteria`：定义 8 类输出路由及二次澄清（`clarify_already`）判定标准。
- `preset_instructions` / `preset_item_template` / `preset_none_criteria`：定义 `1.` 固定答案直答匹配规则（含 `{title}` 与 `{applicability}` 占位符）。
- `case_relation_instructions` / `case_relation_criteria`：定义存在 `active_staff_case` 时的工单续聊、致谢与新话题判别标准。
