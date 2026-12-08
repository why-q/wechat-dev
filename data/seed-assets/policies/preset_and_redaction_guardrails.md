---
id: "preset_and_redaction_guardrails"
title: "预设与脱敏护栏"
slot: "preset_and_redaction_guardrails"
required: true
enabled: true
description: "定义可保留的馆方公开电话、官方邮箱白名单、一次性人工个案措辞及评测导出保留电话模式"
official_phone_patterns:
  - "(?<!\\d)0754[- \\t]*\\d{4}[- \\t]*\\d{4}(?!\\d)"
  - "(?<!\\d)8650[- \\t]?\\d{4}(?!\\d)"
eval_preserve_phone_patterns:
  - "(?<!\\d)(?:0754[-—―\\s]*)?8650[-—―\\s]?\\d{4}(?!\\d)"
official_emails:
  - "o_refslib@stu.edu.cn"
  - "o_lib@stu.edu.cn"
  - "lib@stu.edu.cn"
  - "library@stu.edu.cn"
  - "refslib@stu.edu.cn"
  - "stunic@stu.edu.cn"
official_email_domains:
  - "lib.stu.edu.cn"
official_email_domain_prefixes:
  - "o_@stu.edu.cn"
one_off_phrases:
  - "已帮您"
  - "已为您"
  - "刚为您"
  - "刚才帮您"
  - "您的学号"
  - "您的借阅证号"
  - "已手动为您"
  - "已帮同学"
  - "特例为您"
---

用于控制 AI 预设草稿护栏与评测脱敏导出时的公开馆方信息放行及个案措辞拦截。
