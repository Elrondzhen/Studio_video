"""公共工具: 配置加载 / 日志 / JSON 读写 / ffmpeg 封装 / 图片编码"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import subprocess
import time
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


def deep_merge(base: dict, override: dict) -> dict:
    """递归合并 override 到 base(原地修改 base)，用于项目级配置覆盖全局配置"""
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def image_to_data_url(path: str | Path) -> str:
    """本地图片 -> base64 data URL (qwen-vl 与 seedance 均支持)"""
    p = Path(path)
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def run_ffmpeg(args: list[str], cfg: dict, cwd: str | Path | None = None,
               retries: int = 0) -> None:
    """执行 ffmpeg，失败抛异常并带上 stderr 尾部。
    retries>0 时对瞬时失败(如 Windows 杀软短暂锁定新文件)重试；-y 覆盖写保证幂等。"""
    cmd = [cfg["ffmpeg"]["bin"], "-y", "-hide_banner", "-loglevel", "error", *args]
    last_err = ""
    for attempt in range(retries + 1):
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode == 0:
            return
        last_err = proc.stderr[-1500:]
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"ffmpeg 失败: {' '.join(cmd)}\n{last_err}")


def probe_duration(path: str | Path, cfg: dict, retries: int = 3) -> float:
    """读取时长; 对刚写盘文件的瞬时读取失败自动重试"""
    cmd = [cfg["ffmpeg"]["ffprobe_bin"], "-v", "error",
           "-show_entries", "format=duration", "-of", "json", str(path)]
    last_err = ""
    for attempt in range(retries):
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode == 0:
            try:
                return float(json.loads(proc.stdout)["format"]["duration"])
            except (KeyError, ValueError, json.JSONDecodeError) as e:
                last_err = f"输出解析失败: {e}"
        else:
            last_err = f"rc={proc.returncode} {proc.stderr[-500:]}"
        if attempt < retries - 1:
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"ffprobe 失败: {path}\n{last_err}")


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