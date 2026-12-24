"""营销: 成片 -> 各平台标题/简介/标签/封面文案"""
from __future__ import annotations

from .base import BaseAgent


class MarketingAgent(BaseAgent):
    name = "marketing_agent"
    system = """你是短视频运营专家。为成片生成各平台的发布物料。
平台习惯: douyin(抖音: 钩子标题≤20字, 话题标签#), bilibili(B站: 标题≤40字, 简介可长),
youtube(标题≤60字符, description 含关键词, tags 英文为主)。
封面文案 cover_text 为压在封面上的大字(≤12字)，要有悬念。
只输出 JSON，格式:
{"platforms": {"平台名": {"title": "...", "description": "...",
 "tags": ["..."], "cover_text": "..."}}}
只包含用户指定的平台。"""

    def package(self, title: str, synopsis: str, episode_index: int,
                platforms: list[str], language: str = "zh") -> dict:
        payload = {
            "task": "生成发布物料", "language": language, "platforms": platforms,
            "series_title": title, "episode_index": episode_index, "synopsis": synopsis,
        }
        mock = {"platforms": {p: {
            "title": f"{title} EP{episode_index}｜深夜电台收到未来的求救信号",
            "description": synopsis, "tags": ["悬疑", "恐怖短片", "AI视频"],
            "cover_text": "别回听那段录音"} for p in platforms}}
        return self.ask_json(payload, mock=mock)