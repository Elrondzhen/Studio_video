"""连续性: 检查跨镜头的角色/道具/光线/风格一致性并修订镜头表"""
from __future__ import annotations

from .base import BaseAgent


class ContinuityAgent(BaseAgent):
    name = "continuity_agent"
    system = """你是场记/连续性指导。检查镜头表中跨镜头的一致性问题:
角色外观(发型/服装)、道具、场景空间关系、光线方向、色调风格、时间线。
发现问题时直接修订对应镜头的 visual/lighting 字段使其一致，不改变剧情与时长。
同时为每个镜头确认 first_frame_strategy:
- chain 模式: 除第一镜外全部用 prev_tail(上一镜尾帧作首帧)
- parallel 模式: 全部用 generate(独立关键帧)，第一镜可用 reference(若有参考图)
只输出 JSON，格式:
{
  "issues": ["发现的一致性问题(无则空数组)"],
  "notes": "整体连续性说明",
  "revised_shots": [ ...与输入镜头表同结构、同数量的完整镜头对象... ]
}"""

    def check(self, storyboard: dict, style_bible: dict, mode: str = "parallel",
              has_reference: bool = False, language: str = "zh") -> dict:
        payload = {
            "task": "连续性检查与修订", "language": language,
            "continuity_mode": mode, "has_reference": has_reference,
            "storyboard": storyboard, "style_bible": style_bible,
        }
        shots = []
        for i, sh in enumerate(storyboard.get("shots", [])):
            sh = dict(sh)
            if mode == "chain":
                sh["first_frame_strategy"] = "prev_tail" if i > 0 else \
                    ("reference" if has_reference else "generate")
            else:
                sh["first_frame_strategy"] = "reference" if (i == 0 and has_reference) \
                    else "generate"
            shots.append(sh)
        mock = {"issues": [], "notes": f"mock 连续性检查通过 (mode={mode})",
                "revised_shots": shots}
        result = self.ask_json(payload, mock=mock)
        # 兜底: 模型漏返镜头时保留原镜头表
        if not result.get("revised_shots") or \
                len(result["revised_shots"]) != len(storyboard.get("shots", [])):
            result["revised_shots"] = storyboard.get("shots", [])
        return result