"""本地化: 字幕/旁白/营销文案的多语言翻译与本地化"""
from __future__ import annotations

from .base import BaseAgent


class LocalizationAgent(BaseAgent):
    name = "localization_agent"
    system = """你是影视本地化专家。把字幕/文案翻译为目标语言。
要求: 口语自然、符合当地平台习惯; 字幕每条尽量短(≤20词/40字);
保留原文语气与恐怖/悬疑氛围; 专有名词前后一致。
只输出 JSON，格式:
{"translations": [{"id": "输入中的id", "text": "译文"}]}
translations 数量与输入 texts 一致，id 一一对应。"""

    def localize(self, texts: list[dict], target_lang: str, context: str = "",
                 source_lang: str = "zh") -> dict:
        payload = {
            "task": "字幕本地化", "source_lang": source_lang, "target_lang": target_lang,
            "context": context, "texts": texts,
        }
        mock = {"translations": [
            {"id": t["id"], "text": f"[{target_lang}] {t['text']}"} for t in texts]}
        result = self.ask_json(payload, mock=mock)
        if len(result.get("translations", [])) != len(texts):
            # 兜底: 按 id 对齐，缺失的保留原文
            by_id = {t["id"]: t["text"] for t in result.get("translations", [])}
            result["translations"] = [
                {"id": t["id"], "text": by_id.get(t["id"], t["text"])} for t in texts]
        return result