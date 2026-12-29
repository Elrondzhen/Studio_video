"""视频分析: ffmpeg 抽帧(首/中/尾/尾帧)，供 QC 与连续性链使用"""
from __future__ import annotations

from pathlib import Path

from utils import ensure_dir, get_logger, probe_duration, run_ffmpeg

log = get_logger("video_analyzer")


class VideoAnalyzer:
    def __init__(self, settings: dict):
        self.settings = settings

    def _grab(self, video: Path, ts: float, out: Path) -> Path:
        ensure_dir(out.parent)
        # retries: 刚生成的片段可能被杀软/索引短暂锁定，读取侧瞬时失败重试
        run_ffmpeg(["-ss", f"{max(ts, 0):.3f}", "-i", str(video),
                    "-frames:v", "1", str(out)], self.settings, retries=2)
        return out

    def extract_qc_frames(self, video: str | Path, out_dir: str | Path,
                          stem: str) -> list[Path]:
        """首/中/尾三帧，供 qwen-vl QC"""
        video = Path(video)
        dur = probe_duration(video, self.settings)
        out_dir = Path(out_dir)
        return [
            self._grab(video, 0.1, out_dir / f"{stem}_first.png"),
            self._grab(video, dur / 2, out_dir / f"{stem}_mid.png"),
            self._grab(video, dur - 0.25, out_dir / f"{stem}_last.png"),
        ]

    def extract_tail_frame(self, video: str | Path, out_path: str | Path) -> Path:
        """尾帧(用于 chain 连续性模式: 上一镜尾帧 = 下一镜首帧)"""
        video = Path(video)
        dur = probe_duration(video, self.settings)
        return self._grab(video, dur - 0.15, Path(out_path))