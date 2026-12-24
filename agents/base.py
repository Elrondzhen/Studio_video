"""Agent 基类: 统一 system prompt + JSON 输出约定 + mock 数据通道"""
from __future__ import annotations

import json


class BaseAgent:
    name = "base"
    system = "你是影视制作助手。"

    def __init__(self, client):
        self.client = client

    def ask_json(self, payload, *, mock=None):
        """payload 为 str 或可 JSON 序列化对象; 返回解析后的 JSON"""
        user = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        messages = [
            {"role": "system", "content": self.system},
            {"role": "user", "content": user},
        ]
        return self.client.chat_json(messages, agent=self.name, mock_response=mock)

    def ask_text(self, payload: str, *, mock=None) -> str:
        messages = [
            {"role": "system", "content": self.system},
            {"role": "user", "content": payload},
        ]
        return self.client.chat(messages, agent=self.name, mock_response=mock)