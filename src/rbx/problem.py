from __future__ import annotations

import re


class Problem(Exception):
    """An expected failure with a stable code and a next action for humans and agents."""

    def __init__(self, code: str, message: str, *, action: str = "", details=None):
        super().__init__(message)
        self.code, self.message, self.action, self.details = code, message, action, details

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "action": self.action,
            "details": self.details,
        }


def redact(text: str) -> str:
    text = re.sub(
        r"(?i)(authorization|cookie|token|secret|password)[=: ]+[^\s,;]+", r"\1=[redacted]", text
    )
    return re.sub(r"https?://[^\s\"']+", "[remote URL]", text)
