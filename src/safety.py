"""
敏感信息脱敏 — 在工具结果返回 LLM 之前遮盖敏感内容。

适用于 Slack bot 多用户共享场景，防止 API Key / Token 等敏感信息
被 LLM 记入上下文后通过 HISTORY.md 等持久化存储意外泄漏。
"""

import re


class SensitiveMask:
    """
    敏感信息脱敏

    在工具结果文本中查找并替换常见的敏感信息模式。
    处理时机：工具执行结果返回 LLM 之前（在 _truncate_tool_results 中顺带执行）。
    """

    # (pattern, replacement) 列表，按顺序匹配
    PATTERNS: list[tuple[str, str]] = [
        # Anthropic API Key
        (r'sk-ant-[a-zA-Z0-9-]{20,}', 'sk-ant-****'),
        # OpenAI / 通用 API Key（含 sk-proj- 等带连字符格式）
        (r'sk-[a-zA-Z0-9-]{20,}', 'sk-****'),
        # Slack Bot Token
        (r'xoxb-[a-zA-Z0-9-]{10,}', 'xoxb-****'),
        # Slack App Token
        (r'xapp-[a-zA-Z0-9-]{10,}', 'xapp-****'),
        # Slack User Token
        (r'xoxp-[a-zA-Z0-9-]{10,}', 'xoxp-****'),
        # GitHub Personal Access Token
        (r'ghp_[a-zA-Z0-9]{36}', 'ghp_****'),
        # GitHub OAuth Access Token
        (r'gho_[a-zA-Z0-9]{36}', 'gho_****'),
        # GitHub App Token
        (r'ghu_[a-zA-Z0-9]{36}', 'ghu_****'),
        # AWS Access Key ID
        (r'AKIA[0-9A-Z]{16}', 'AKIA****'),
        # JWT / Bearer Token (base64 encoded with dots)
        (r'eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}', 'eyJ****.****.****'),
        # password/secret 等关键字的键值对
        (r'(?i)(password|passwd|pwd|secret|api_key|apikey)[=:]\s*\S+', r'\1=****'),
    ]

    @classmethod
    def apply(cls, text: str) -> str:
        """对文本执行脱敏，返回脱敏后的文本"""
        if not text:
            return text
        result = text
        for pattern, replacement in cls.PATTERNS:
            result = re.sub(pattern, replacement, result)
        return result

    @classmethod
    def apply_to_tool_results(cls, tool_results: list) -> list:
        """对工具结果列表中的文本内容执行脱敏"""
        for tr in tool_results:
            content = tr.get("content", [])
            if isinstance(content, list):
                for c in content:
                    if c.get("type") == "text":
                        c["text"] = cls.apply(c.get("text", ""))
        return tool_results
