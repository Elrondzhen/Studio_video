"""字幕处理: 镜头时间轴 -> SRT，多语言本地化"""
from __future__ import annotations

from pathlib import Path

from utils import ensure_dir, get_logger

log = get_logger("subtitle")


def _ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


class SubtitleProcessor:
    def __init__(self, settings: dict, localization_agent=None):
        self.settings = settings
        self.localization = localization_agent

    def build_entries(self, shots: list[dict], prompts: list[dict]) -> list[dict]:
        """按镜头累计时长排时间轴; 文本取镜头 subtitle_text"""
        pmap = {p["shot_id"]: p for p in prompts}
        entries, cursor = [], 0.0
        for i, sh in enumerate(shots, 1):
            dur = float(pmap.get(sh["shot_id"], {}).get("params", {})
                        .get("duration", sh.get("duration", 5)))
            text = (sh.get("subtitle_text") or "").strip()
            if text:
                entries.append({"id": str(i), "start": cursor,
                                "end": cursor + dur - 0.15, "text": text})
            cursor += dur
        return entries

    def localize(self, entries: list[dict], target_lang: str,
                 context: str = "", source_lang: str = "zh") -> list[dict]:
        if target_lang == source_lang or not entries or self.localization is None:
            return entries
        texts = [{"id": e["id"], "text": e["text"]} for e in entries]
        result = self.localization.localize(texts, target_lang, context=context,
                                            source_lang=source_lang)
        tmap = {t["id"]: t["text"] for t in result.get("translations", [])}
        return [dict(e, text=tmap.get(e["id"], e["text"])) for e in entries]

    def write_srt(self, entries: list[dict], out_path: str | Path) -> Path:
        out_path = Path(out_path)
        ensure_dir(out_path.parent)
        lines = []
        for i, e in enumerate(entries, 1):
            lines += [str(i), f"{_ts(e['start'])} --> {_ts(e['end'])}", e["text"], ""]
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path