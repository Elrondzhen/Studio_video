"""公共工具: 配置加载 / 日志 / JSON 读写 / ffmpeg 封装 / 图片编码"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"

_log_ready = False


def setup_logging(level: str = "INFO") -> None:
    global _log_ready
    if _log_ready:
        return
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    _log_ready = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def load_yaml(path: str | Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_configs() -> dict:
    return {
        "settings": load_yaml(CONFIG_DIR / "settings.yaml"),
        "qwen": load_yaml(CONFIG_DIR / "qwen.yaml"),
        "seedance": load_yaml(CONFIG_DIR / "seedance.yaml"),
    }


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_json(path: str | Path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str | Path, data) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return p


def read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def image_to_data_url(path: str | Path) -> str:
    """本地图片 -> base64 data URL (qwen-vl 与 seedance 均支持)"""
    p = Path(path)
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def run_ffmpeg(args: list[str], cfg: dict, cwd: str | Path | None = None) -> None:
    """执行 ffmpeg，失败抛异常并带上 stderr 尾部"""
    cmd = [cfg["ffmpeg"]["bin"], "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {' '.join(cmd)}\n{proc.stderr[-1500:]}")


def probe_duration(path: str | Path, cfg: dict) -> float:
    cmd = [cfg["ffmpeg"]["ffprobe_bin"], "-v", "error",
           "-show_entries", "format=duration", "-of", "json", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {path}\n{proc.stderr[-500:]}")
    return float(json.loads(proc.stdout)["format"]["duration"])


def extract_json(text: str):
    """从 LLM 输出中稳健地提取 JSON 对象/数组"""
    text = text.strip()
    if text.startswith("```"):
        # 去掉 markdown 代码围栏
        first_nl = text.find("\n")
        text = text[first_nl + 1:] if first_nl >= 0 else text
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 退而求其次: 找第一个 { 或 [ 到最后一个 } 或 ]
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if 0 <= start < end:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError(f"无法从模型输出解析 JSON: {text[:300]}...")