from __future__ import annotations

from datetime import (
    timedelta,
    timezone,
)

UTC_PLUS_8 = timezone(timedelta(hours=8))
PROBE_ACTION_PATH = "/dashboard/admin/monitor/probe"
_STATUS_LABELS: dict[str, str] = {
    "ok": "正常",
    "degraded": "降级",
    "down": "异常",
    "unconfigured": "未配置",
    "unknown": "待检测",
}
_STATUS_BADGE_CLASSES: dict[str, str] = {
    "ok": "badge good",
    "degraded": "badge ochre",
    "down": "badge urgent",
    "unconfigured": "badge muted",
    "unknown": "badge muted",
}
_OVERALL_HEADINGS: dict[str, str] = {
    "ok": "全部核心服务运行正常",
    "down": "存在异常依赖，请尽快排查",
    "degraded": "部分服务响应降级",
    "unconfigured": "暂无已配置服务",
    "unknown": "等待首次检测数据",
}
_MODE_LABELS: dict[str, str] = {
    "light": "轻量",
    "deep": "深度",
}
_GROUP_META: tuple[tuple[str, str, str], ...] = (
    ("external_api", "外部 API 与网络服务", "微信接口、AI 推理与外部转发链路"),
    ("local_runtime", "本地核心组件与运行态", "本地存储、向量索引与消息调度管道"),
)
