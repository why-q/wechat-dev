---
id: "same_case_fallback"
title: "工单续接兜底匹配规则"
category: "same_case_fallback"
reason: "fallback_matcher"
priority: 90
enabled: true
case_insensitive: true
strong_markers:
  - "还是不行"
  - "依然不行"
  - "依旧不行"
  - "试过了"
  - "没用"
  - "解决不了"
  - "还是报错"
  - "还是失败"
  - "还是没收到"
  - "还没收到"
  - "还没好"
  - "刚才"
  - "刚刚"
  - "补充一下"
  - "补充说明"
  - "我的是"
  - "学号"
  - "卡号"
  - "姓名"
  - "手机号"
  - "截图"
  - "还是那样"
  - "现在还是"
  - "那这个"
generic_openers:
  - "还有"
  - "那请问"
  - "请问一下"
  - "另外"
new_topic_patterns:
  - "(?:几点(?:开馆|关门|闭馆|开门)|开馆时间|闭馆时间|饮水机在哪里|WiFi|校园网|怎么借书|图书怎么预约|怎么荐购|推荐购买)"
bigram_stopwords:
  - "图书馆"
  - "东海岸"
  - "桑浦山"
  - "请问"
  - "老师"
  - "一下"
  - "什么"
  - "怎么"
  - "可以"
  - "哪里"
---

当未命中 LLM 判别或离线兜底时，用于判断读者新消息是否延续当前未结人工工单。
