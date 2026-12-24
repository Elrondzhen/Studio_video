"""提示词工程: 镜头表 -> Seedance 视频提示词 + 关键帧文生图提示词"""
from __future__ import annotations

import json

from .base import BaseAgent


class PromptEngineer(BaseAgent):
    name = "prompt_engineer"
    system = """你是 AI 视频提示词工程师，为 Seedance 文生/图生视频模型写提示词。
规则:
1. 提示词为中文自然语言，结构: 主体+外观 -> 动作 -> 运镜 -> 光线/氛围 -> 风格后缀。
2. 融入风格圣经的色调/质感/角色外观，保证跨镜头一致。
3. 一个镜头只写一个连续动作，避免多事件切换; 避免否定句(模型不擅长否定)。
4. 运镜用明确术语: 缓慢推近/拉远/横移/环绕/手持跟拍/固定机位。
5. keyframe_prompt 为该镜头首帧静态画面描述(用于文生图)，与视频提示词同风格同外观。
只输出 JSON，格式:
{
  "episode": 1,
  "prompts": [
    {"shot_id": 1, "prompt": "视频提示词", "keyframe_prompt": "首帧图片提示词",
     "params": {"duration": 5, "ratio": "16:9", "resolution": "1080p", "camerafixed": false}}
  ]
}
params.duration 必须与镜头表一致(5 或 10)。camerafixed=true 表示固定机位。"""

    def build(self, storyboard: dict, style_bible: dict, video_defaults: dict,
              language: str = "zh") -> dict:
        payload = {
            "task": "生成 Seedance 提示词", "language": language,
            "storyboard": storyboard, "style_bible": style_bible,
            "video_defaults": video_defaults,
        }
        prompts = []
        for sh in storyboard.get("shots", []):
            style = style_bible.get("visual_style", "电影感写实")
            prompts.append({
                "shot_id": sh["shot_id"],
                "prompt": f"{sh.get('subject', '')}，{sh.get('visual', '')}，"
                          f"{sh.get('camera', '固定机位')}，{sh.get('lighting', '')}，"
                          f"{style}，{sh.get('mood', '')}氛围",
                "keyframe_prompt": f"{sh.get('subject', '')}，{sh.get('visual', '')}，"
                                   f"{sh.get('lighting', '')}，{style}",
                "params": {"duration": sh.get("duration", 5),
                           "ratio": video_defaults.get("ratio", "16:9"),
                           "resolution": video_defaults.get("resolution", "1080p"),
                           "camerafixed": sh.get("camera", "").startswith("固定")},
            })
        mock = {"episode": storyboard.get("episode", 1), "prompts": prompts}
        return self.ask_json(payload, mock=mock)

    def revise(self, prompt: str, qc_issues: list[str], style_bible: dict) -> str:
        """QC 不通过后，按问题清单修订提示词"""
        payload = {"task": "修订视频提示词", "original_prompt": prompt,
                   "qc_issues": qc_issues, "style_bible": style_bible,
                   "instruction": "针对问题修订提示词，只输出修订后的提示词文本，不要解释。"}
        mock = prompt + "，画面稳定清晰，主体外观保持一致"
        return self.ask_text(json.dumps(payload, ensure_ascii=False), mock=mock).strip()