---
id: "learned_guardrails"
title: "自学习规则护栏"
slot: "learned_guardrails"
required: true
enabled: true
description: "限制自学习路由规则的长度边界、个人隐私/个案表达拦截词及安全/故障阻断词"
min_pattern_len: 2
max_pattern_len: 18
max_regex_len: 120
personal_case_patterns:
  - "(?:学号|卡号|借书证|借阅证|一卡通|手机号|帮我查|查一下我|我的书|我借的|我昨天|我今天|我刚才|已还|扣了我|退费|免罚)"
hard_safety_block_patterns:
  - "(?:救命|快来人|110|119|120|报警|着火|起火|失火|火灾|冒烟|浓烟|爆管|漏水|漏电|触电|晕倒|昏倒|昏迷|休克|抽搐|出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|被锁|反锁|被困|出不去|出不来)"
incident_or_error_block_patterns:
  - "(?:报错|失败|不行|不了|打不开|扫不了|连不上|登不上|进不去|投诉|举报|占座|占位|扣费|扣钱|罚款|罚钱|丢失|遗失|坏了|故障|退钱)"
---

用于控制反馈增强自学习模块的准入与安全护栏；不可停用或删除。
