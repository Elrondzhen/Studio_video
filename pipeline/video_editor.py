"""视频剪辑: 规格统一 -> concat 拼接 -> 字幕烧录 -> BGM 混音 (全部 ffmpeg)"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from utils import ensure_dir, get_logger, run_ffmpeg

log = get_logger("editor")

_RES = {"480p": (864, 480), "720p": (1280, 720), "1080p": (1920, 1080),
        "4k": (3840, 2160), "2k": (2560, 1440)}


def target_dims(resolution: str, ratio: str) -> tuple[int, int]:
    w, h = _RES.get(resolution, _RES["1080p"])
    if ratio == "9:16":
        return h, w
    if ratio == "1:1":
        return h, h
    if ratio == "4:3":
        return int(h * 4 / 3) // 2 * 2, h
    if ratio == "3:4":
        return h, int(h * 4 / 3) // 2 * 2
    if ratio == "21:9":
        return int(h * 21 / 9) // 2 * 2, h
    return w, h


class VideoEditor:
    def __init__(self, settings: dict):
        self.settings = settings

    def _has_audio(self, path: Path) -> bool:
        cmd = [self.settings["ffmpeg"]["ffprobe_bin"], "-v", "error",
               "-select_streams", "a", "-show_entries", "stream=codec_type",
               "-of", "json", str(path)]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            return False
        return bool(json.loads(proc.stdout).get("streams"))

    def normalize(self, src: Path, dst: Path, w: int, h: int, fps: int) -> Path:
        """统一分辨率(lanczos缩放+黑边)/帧率/像素格式/音频(aac 44.1k 立体声，无声则补静音)"""
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},format=yuv420p")
        ensure_dir(dst.parent)
        if self._has_audio(src):
            run_ffmpeg(["-i", str(src), "-vf", vf,
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                        "-c:a", "aac", "-ar", "44100", "-ac", "2", str(dst)], self.settings, retries=2)
        else:
            run_ffmpeg(["-i", str(src), "-f", "lavfi", "-i",
                        "anullsrc=r=44100:cl=stereo", "-vf", vf,
                        "-map", "0:v", "-map", "1:a", "-shortest",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                        "-c:a", "aac", str(dst)], self.settings, retries=2)
        return dst

    def concat(self, clips: list[Path], out_path: Path) -> Path:
        """concat demuxer 拼接(要求所有片段已 normalize 为相同规格)"""
        work = out_path.parent / "_concat"
        ensure_dir(work)
        # 片段拷入同一目录，列表用裸文件名，规避 Windows 路径转义问题
        names = []
        for i, c in enumerate(clips):
            name = f"part{i:03d}{c.suffix}"
            shutil.copyfile(c, work / name)
            names.append(name)
        (work / "list.txt").write_text(
            "\n".join(f"file '{n}'" for n in names), encoding="utf-8")
        ensure_dir(out_path.parent)
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", "list.txt",
                    "-c", "copy", str(out_path)], self.settings, cwd=work, retries=2)
        shutil.rmtree(work, ignore_errors=True)
        return out_path

    def burn_subtitles(self, video: Path, srt: Path, out_path: Path,
                       font_size: int = 22) -> Path:
        ensure_dir(out_path.parent)
        style = f"FontSize={font_size},Outline=1,Shadow=0,MarginV=30"
        # cwd 切到 srt 所在目录，滤镜内用裸文件名，规避盘符冒号转义
        run_ffmpeg(["-i", str(video), "-vf",
                    f"subtitles={srt.name}:force_style='{style}'",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                    "-c:a", "copy", str(out_path)], self.settings, cwd=srt.parent, retries=2)
        return out_path

    def mix_bgm(self, video: Path, bgm: Path, out_path: Path, volume: float = 0.25) -> Path:
        ensure_dir(out_path.parent)
        run_ffmpeg(["-i", str(video), "-stream_loop", "-1", "-i", str(bgm),
                    "-filter_complex",
                    f"[1:a]volume={volume}[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
                    "-shortest", str(out_path)], self.settings, retries=2)
        return out_path

    def _apply_upscale(self, clip: Path, out: Path, upscale: dict) -> Path:
        """外部 AI 超分钩子: 命令模板 {input}/{output} 占位，逐镜头处理。
        可接 Real-ESRGAN 包装脚本 / Topaz CLI 等任意工具。"""
        cmd = upscale["command"].format(input=str(clip), output=str(out))
        log.info("外部超分: %s", cmd)
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(
                f"超分命令失败(rc={proc.returncode}): {cmd}\n{proc.stderr[-800:]}")
        if not out.exists():
            raise RuntimeError(f"超分命令未产出文件: {out}")
        return out

    def assemble(self, clip_paths: list[Path], out_path: Path, *,
                 resolution: str = "1080p", ratio: str = "16:9", fps: int = 24,
                 srt_path: Path | None = None, bgm: Path | None = None,
                 bgm_volume: float = 0.25, font_size: int = 22,
                 upscale: dict | None = None) -> Path:
        """完整成片流水线: (可选外部超分) -> normalize -> concat -> 字幕 -> BGM
        resolution 为输出规格; 生成分辨率由 video.gen_resolution 决定，低于输出时 lanczos 放大。"""
        if not clip_paths:
            raise ValueError("没有可拼接的片段")
        w, h = target_dims(resolution, ratio)
        tmp = ensure_dir(out_path.parent / f"_tmp_{out_path.stem}")
        use_sr = bool(upscale and upscale.get("method") == "command"
                      and upscale.get("command"))
        src = [self._apply_upscale(c, tmp / f"sr{i:03d}.mp4", upscale) if use_sr else c
               for i, c in enumerate(clip_paths)]
        norm = [self.normalize(c, tmp / f"norm{i:03d}.mp4", w, h, fps)
                for i, c in enumerate(src)]
        current = self.concat(norm, tmp / "joined.mp4")
        if srt_path and srt_path.exists():
            current = self.burn_subtitles(current, srt_path, tmp / "subbed.mp4", font_size)
        if bgm and Path(bgm).exists():
            current = self.mix_bgm(current, Path(bgm), tmp / "bgm.mp4", bgm_volume)
        ensure_dir(out_path.parent)
        shutil.copyfile(current, out_path)
        shutil.rmtree(tmp, ignore_errors=True)
        log.info("成片输出: %s", out_path)
        return out_path