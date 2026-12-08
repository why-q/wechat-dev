---
id: "closing_ack"
title: "读者短致谢自动结案"
category: "closing_ack"
reason: "reader_closing_ack"
priority: 25
enabled: true
case_insensitive: true
max_length: 24
reject_question_mark: true
patterns:
  - "^(?:(?:好的?|好滴|好哒|嗯嗯?|哦哦?|ok|okay|收到|明白(?:了)?|懂了|知道了|了解(?:了)?|没问题(?:了)?|可以了|解决(?:了|啦)|不用了|谢谢(?:您|你|老师|馆员|啦|呀)?|多谢(?:啦)?|感谢(?:您|你|老师)?|非常感谢|太感谢(?:您|你|了)?|thanks|thank\\s*you|thx)[，,。.！!~～\\s]*){1,3}$"
---

识别不含追问的简短致谢/确认消息，用于静音过滤与人工回复后自动结案。
