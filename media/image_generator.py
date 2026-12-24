"""关键帧图片生成: 按镜头的首帧策略产出 first_frame 图片"""
from __future__ import annotations

from pathlib import Path

from utils import get_logger

log = get_logger("image_gen")

# 画面比例 -> 文生图尺寸 (wan2.2 支持)
_RATIO_SIZE = {"16:9": "1664*928", "9:16": "928*1664", "1:1": "1328*1328",
               "4:3": "1472*1104", "3:4": "1104*1472", "21:9": "1792*768"}


class ImageGenerator:
    def __init__(self, qwen_client, settings: dict):
        self.qwen = qwen_client
        self.settings = settings

    def size_for_ratio(self, ratio: str) -> str:
        return _RATIO_SIZE.get(ratio, _RATIO_SIZE["16:9"])

    def keyframe(self, shot: dict, prompt_rec: dict, out_path: str | Path,
                 ratio: str = "16:9", reference_images: list[Path] | None = None) -> Path | None:
        """返回首帧图片路径; prev_tail 由 workflow 解析(依赖上一镜头成片)，none 返回 None"""
        strategy = shot.get("first_frame_strategy", "generate")
        if strategy == "none":
            return None
        if strategy == "prev_tail":
            return None  # workflow 负责传入上一镜尾帧
        if strategy == "reference":
            refs = reference_images or []
            if refs:
                idx = int(shot.get("reference_image") or 0)
                ref = refs[min(idx, len(refs) - 1)]
                log.info("镜头 %s 使用参考图作首帧: %s", shot.get("shot_id"), ref.name)
                return ref
            log.warning("镜头 %s 策略为 reference 但无参考图，回退 generate", shot.get("shot_id"))
        # generate
        kf_prompt = prompt_rec.get("keyframe_prompt") or prompt_rec.get("prompt", "")
        return self.qwen.generate_image(kf_prompt, out_path, size=self.size_for_ratio(ratio))