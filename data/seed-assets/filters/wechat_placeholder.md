---
id: "wechat_placeholder"
title: "微信不支持消息占位符"
category: "wechat_placeholder"
reason: "wechat_unsupported_placeholder"
priority: 5
enabled: true
case_insensitive: true
patterns:
  - "^[\\[【]\\s*收到不支持的消息类型[，,\\s]*暂无法显示[。.!]?\\s*[\\]】]$"
  - "^[\\[【]\\s*暂不支持的消息类型[，,\\s]*暂无法显示[。.!]?\\s*[\\]】]$"
  - "^[\\[【]\\s*unsupported\\s+message(?:\\s+type)?\\.?\\s*[\\]】]$"
  - "^[\\[【]\\s*received\\s+an?\\s+unsupported\\s+message(?:\\s+type)?\\.?\\s*[\\]】]$"
---

匹配微信服务端下发的贴纸/富媒体不支持占位符文本，在剥离表情前优先归类为 `invalid`（`reason="wechat_unsupported_placeholder"`）。
