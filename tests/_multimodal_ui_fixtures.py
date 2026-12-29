from __future__ import annotations

from html.parser import HTMLParser

RAW_WECHAT_PLACEHOLDER = "[收到不支持的消息类型，暂无法显示]"

FRIENDLY_PLACEHOLDER = "表情包或微信暂不支持的消息"

FORBIDDEN_LIBRARIAN_JARGON = (
    "字节",
    "UTF-8",
    "OpenID",
    "Markdown",
    "CSV",
    "影子",
    "灰度",
    "热重载",
    "热卸载",
    "环境变量",
    "SUPPORT_DASHBOARD_",
    "1. 标准模板",
    "preset_id",
    "登录会话",
)

class _VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth == 0:
            for key, val in attrs:
                if key.lower() in ("title", "placeholder", "aria-label", "label", "alt") and val:
                    self.parts.append(val)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.parts.append(data)

class _ButtonNestingChecker(HTMLParser):
    """Ensure interactive <a> or <button> elements are never nested inside <button>."""

    def __init__(self) -> None:
        super().__init__()
        self._button_depth = 0
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("button", "a") and self._button_depth > 0:
            self.violations.append(f"nested <{t}> inside <button>")
        if t == "button":
            self._button_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "button" and self._button_depth > 0:
            self._button_depth -= 1
