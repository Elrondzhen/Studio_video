"""QC 自测: 三道闭环
1. review_keyframe    关键帧 vs 参考图/风格圣经 (人物外观/风格，生成视频前拦截)
2. review             单镜头视频质量 (抽帧 vs 提示词 + 参考图上下文)
3. review_consistency 跨镜头人物/道具/风格一致性 (实际画面对比)
"""
from __future__ import annotations

from pathlib import Path

from .base import BaseAgent


class QCAgent(BaseAgent):
    name = "qc_agent"

    SYSTEM = """你是视频质量审查员。给你同一镜头的首/中/尾三帧截图和生成提示词；
如附带参考图或上一镜头尾帧，请一并对照。
评估: 1) 主体与外观是否符合提示词与参考图(发型/服装/面部特征)
2) 画面是否有畸变/肢体错误/伪影 3) 三帧间是否连贯(无跳变)
4) 风格色调是否符合要求 5) 与上一镜头尾帧衔接是否自然(如提供)。
score 为 0-10; score>=7 且无严重畸变则 pass=true。
只输出 JSON，格式:
{"score": 8, "pass": true, "issues": ["问题列表(无则空)"],
 "fix_suggestion": "给提示词工程师的修订建议(通过则空字符串)"}"""

    KEYFRAME_SYSTEM = """你是关键帧审查员。第一张图是 AI 生成的视频首帧关键帧，
其后是参考图(如有)。对照风格圣经与参考图评估:
1) 人物外观是否与参考图/角色设定一致(面部/发型/服装/体型)
2) 画风/色调/光线是否符合风格圣经 3) 有无畸变/肢体错误/伪影
4) 构图是否适合作为视频首帧(主体清晰、有动作起点)。
score 为 0-10; score>=7 且人物外观无偏差则 pass=true。
只输出 JSON，格式:
{"score": 8, "pass": true, "issues": ["问题列表(无则空)"],
 "fix_suggestion": "给文生图提示词的修订建议(通过则空字符串)"}"""

    CONSISTENCY_SYSTEM = """你是连续性审查员。按镜头顺序给你每集各镜头的代表帧，
最后附参考图(如有)。逐镜头检查跨镜头一致性:
1) 人物外观漂移: 同一角色的面部/发型/服装/体型在不同镜头间是否一致
2) 道具/场景空间关系是否矛盾 3) 色调/光线/画风是否统一 4) 与参考图是否一致。
注意: 不同角色出现在不同镜头是正常的; 只标记真正的外观漂移与矛盾。
只输出 JSON，格式:
{"overall_pass": true, "notes": "整体说明",
 "shots": [{"shot_id": 1, "consistent": true,
            "issues": ["问题(无则空)"], "fix_suggestion": "修订建议(一致则空)"}]}
shots 必须覆盖输入的每个镜头。"""

    # ---------- 1. 关键帧自测 ----------
    def review_keyframe(self, keyframe: str | Path, reference_images: list,
                        style_bible: dict, keyframe_prompt: str,
                        language: str = "zh") -> dict:
        user = (f"关键帧提示词:\n{keyframe_prompt}\n\n风格圣经:\n"
                f"{style_bible.get('visual_style', '')}; "
                f"角色: {style_bible.get('characters', [])}; "
                f"规则: {style_bible.get('rules', [])}\n\n"
                f"第一张为待审关键帧，其后为参考图。语言: {language}")
        images = [keyframe] + list(reference_images or [])
        mock = {"score": 8, "pass": True, "issues": [], "fix_suggestion": ""}
        result = self.client.vision(user, images, system=self.KEYFRAME_SYSTEM,
                                    agent=self.name, as_json=True, mock_response=mock)
        return self._norm(result)

    # ---------- 2. 单镜头视频自测 ----------
    def review(self, frames: list[str | Path], prompt: str, style_bible: dict,
               language: str = "zh", context_images: list | None = None) -> dict:
        user = (f"生成提示词:\n{prompt}\n\n风格要求:\n"
                f"{style_bible.get('visual_style', '')}; 规则: {style_bible.get('rules', [])}\n\n"
                f"前三张为同一镜头的首帧/中帧/尾帧截图。")
        if context_images:
            user += f"其后 {len(context_images)} 张为参考图/上一镜头尾帧，请对照人物一致性。"
        user += f"请审查。语言: {language}"
        images = list(frames) + list(context_images or [])
        mock = {"score": 8, "pass": True, "issues": [], "fix_suggestion": ""}
        result = self.client.vision(user, images, system=self.SYSTEM, agent=self.name,
                                    as_json=True, mock_response=mock)
        return self._norm(result)

    # ---------- 3. 跨镜头一致性自测 ----------
    def review_consistency(self, shot_frames: list[dict], reference_images: list,
                           style_bible: dict, characters: list,
                           language: str = "zh") -> dict:
        listing = "\n".join(
            f"镜头{sf['shot_id']}: {sf.get('prompt', '')[:80]}" for sf in shot_frames)
        user = (f"按顺序附上的前 {len(shot_frames)} 张图为各镜头代表帧:\n{listing}\n\n"
                f"其后为参考图(如有)。角色设定: {characters}\n"
                f"风格规则: {style_bible.get('rules', [])}\n"
                f"请逐镜头检查跨镜头一致性。语言: {language}")
        images = [sf["frame"] for sf in shot_frames] + list(reference_images or [])
        mock = {"overall_pass": True, "notes": "mock 一致性检查通过",
                "shots": [{"shot_id": sf["shot_id"], "consistent": True,
                           "issues": [], "fix_suggestion": ""} for sf in shot_frames]}
        result = self.client.vision(user, images, system=self.CONSISTENCY_SYSTEM,
                                    agent=self.name, as_json=True, mock_response=mock)
        result.setdefault("overall_pass", False)
        result.setdefault("notes", "")
        # 兜底: 模型漏返的镜头视为一致，避免误触发重生成
        by_id = {s.get("shot_id"): s for s in result.get("shots", [])}
        result["shots"] = [
            by_id.get(sf["shot_id"], {"shot_id": sf["shot_id"], "consistent": True,
                                      "issues": [], "fix_suggestion": ""})
            for sf in shot_frames]
        return result

    @staticmethod
    def _norm(result: dict) -> dict:
        result.setdefault("score", 0)
        result.setdefault("pass", False)
        result.setdefault("issues", [])
        result.setdefault("fix_suggestion", "")
        return result