"""故事规划: 把创意/故事脚本拆成可批量生产的剧集计划"""
from __future__ import annotations

from .base import BaseAgent


class StoryPlanner(BaseAgent):
    name = "story_planner"
    system = """你是短视频剧集策划人，擅长悬疑/恐怖题材的连载短片。
根据用户提供的创意或故事脚本、参考图风格圣经，规划一批可独立成片的剧集。
要求: 每集有强钩子开头、完整小高潮、结尾悬念; 各集共享世界观与角色但可独立观看。
只输出 JSON，格式:
{
  "title": "系列总标题",
  "logline": "一句话故事梗概",
  "theme": "主题",
  "characters": [{"name": "角色名", "description": "性格与动机", "visual": "固定外观描述"}],
  "episodes": [
    {"index": 1, "title": "分集标题", "synopsis": "本集剧情梗概(100字内)",
     "hook": "开场钩子", "cliffhanger": "结尾悬念", "target_duration": 30}
  ]
}
episodes 数量必须等于用户要求的集数。target_duration 单位为秒。"""

    def plan(self, idea: str, style_bible: dict, episodes: int, language: str = "zh") -> dict:
        payload = {
            "task": "规划剧集",
            "language": language,
            "episode_count": episodes,
            "idea_or_script": idea,
            "style_bible": style_bible,
        }
        mock = {
            "title": "最后的信号", "logline": "深夜电台主播收到来自未来的求救信号。",
            "theme": "科技恐怖", "characters": [
                {"name": "林晚", "description": "深夜电台主播，执着于真相",
                 "visual": "30岁女性，黑色齐肩发，米色毛衣，疲惫眼神"}],
            "episodes": [
                {"index": i + 1, "title": f"第{i + 1}集：信号", "synopsis": "林晚在直播中收到诡异求救信号，追踪来源发现异常。",
                 "hook": "电流声中传出自己的声音", "cliffhanger": "信号来源竟是直播间本身",
                 "target_duration": 20}
                for i in range(episodes)
            ],
        }
        return self.ask_json(payload, mock=mock)