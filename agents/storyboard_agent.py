"""分镜: 1) 参考图 -> 风格圣经(vision)  2) 场景剧本 -> 镜头表"""
from __future__ import annotations

from pathlib import Path

from .base import BaseAgent


class StoryboardAgent(BaseAgent):
    name = "storyboard_agent"
    system = """你是分镜师。把场景剧本拆解为 AI 视频生成镜头表。
硬性约束: 每个镜头时长只能是 5 或 10 秒; 单镜头只描述一个连续动作/一次运镜;
所有镜头总时长贴近剧本目标时长; 每个镜头写明主体、动作、运镜、光线、情绪。
subtitle_text 为该镜头对应的旁白或台词(用于字幕，可为空)。
只输出 JSON，格式:
{
  "episode": 1,
  "shots": [
    {"shot_id": 1, "scene_id": 1, "duration": 5,
     "subject": "主体(角色/物体)", "visual": "画面内容与动作(具体)",
     "camera": "运镜(如: 缓慢推近/手持跟拍/固定机位)",
     "lighting": "光线", "mood": "情绪",
     "subtitle_text": "字幕文本",
     "first_frame_strategy": "generate"}
  ]
}
first_frame_strategy 取值: generate(文生图关键帧) / reference(直接用参考图) /
prev_tail(用上一镜头尾帧) / none(纯文生视频)。默认 generate。"""

    REF_SYSTEM = """你是视觉指导。分析参考图片，提炼可复用的"风格圣经"，
供后续所有镜头保持视觉一致性。只输出 JSON，格式:
{
  "visual_style": "整体风格(画风/质感/年代感)",
  "palette": ["主色1", "主色2", "主色3"],
  "lighting": "光线风格",
  "characters": [{"name": "图中角色(未知则用 角色A)", "appearance": "外貌/发型/服装的固定描述"}],
  "locations": ["场景元素"],
  "rules": ["必须保持一致的视觉规则，如: 全程冷色调、胶片颗粒感"],
  "reference_summary": [{"file": "文件名", "description": "该图内容一句话"}]
}"""

    def analyze_references(self, image_paths: list[str | Path], language: str = "zh") -> dict:
        """参考图 -> 风格圣经。无参考图时返回空圣经。"""
        if not image_paths:
            return {"visual_style": "电影感写实", "palette": ["冷蓝", "暗灰", "琥珀"],
                    "lighting": "低照度高对比", "characters": [], "locations": [],
                    "rules": ["保持冷色调与胶片颗粒感"], "reference_summary": []}
        mock = {
            "visual_style": "电影感写实恐怖，胶片颗粒", "palette": ["冷蓝", "暗灰", "琥珀"],
            "lighting": "低照度，单光源硬光", "characters": [
                {"name": "角色A", "appearance": "黑色齐肩发女性，米色毛衣"}],
            "locations": ["电台直播间", "昏暗走廊"],
            "rules": ["全程冷色调", "胶片颗粒感", "角色服装发型不变"],
            "reference_summary": [{"file": Path(p).name, "description": "参考图占位描述"}
                                  for p in image_paths],
        }
        prompt = (f"分析这些参考图并输出风格圣经。语言: {language}。"
                  f"文件名列表: {[Path(p).name for p in image_paths]}")
        return self.client.vision(prompt, image_paths, system=self.REF_SYSTEM,
                                  agent=self.name, as_json=True, mock_response=mock)

    def board(self, script: dict, style_bible: dict, shot_duration: int = 5,
              ratio: str = "16:9", language: str = "zh") -> dict:
        payload = {
            "task": "拆分镜头表", "language": language,
            "shot_duration_options": [5, 10], "default_duration": shot_duration,
            "ratio": ratio, "script": script, "style_bible": style_bible,
        }
        shots = []
        for i, sc in enumerate(script.get("scenes", []), 1):
            sub = sc.get("narration") or (sc.get("dialogue") or [{}])[0].get("line", "")
            shots.append({
                "shot_id": i, "scene_id": sc.get("scene_id", i), "duration": shot_duration,
                "subject": "林晚", "visual": sc.get("action", ""),
                "camera": "缓慢推近" if i % 2 else "手持跟拍",
                "lighting": sc.get("time", "低照度冷光"), "mood": sc.get("mood", "紧张"),
                "subtitle_text": sub, "first_frame_strategy": "generate",
            })
        mock = {"episode": script.get("episode", 1), "shots": shots}
        return self.ask_json(payload, mock=mock)