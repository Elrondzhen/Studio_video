"""资产管理: 项目目录结构 / project.yaml / 参考图 / 产物路径约定"""
from __future__ import annotations

import shutil
from pathlib import Path

from utils import ROOT, ensure_dir, load_yaml, read_json, write_json

# 项目内子目录约定
SUBDIRS = ["input", "scripts", "storyboards", "prompts", "keyframes",
           "clips", "frames", "subtitles", "outputs", "logs"]


class AssetManager:
    def __init__(self, project_name: str, settings: dict):
        projects_dir = Path(settings["app"]["projects_dir"])
        if not projects_dir.is_absolute():
            projects_dir = ROOT / projects_dir
        self.name = project_name
        self.dir = ensure_dir(projects_dir / project_name)
        for sub in SUBDIRS:
            ensure_dir(self.dir / sub)
        self.settings = settings

    # ---------- 路径 ----------
    def path(self, *parts) -> Path:
        return self.dir.joinpath(*parts)

    def config_path(self) -> Path:
        return self.dir / "project.yaml"

    def load_config(self) -> dict:
        if not self.config_path().exists():
            raise FileNotFoundError(
                f"项目 {self.name} 缺少 project.yaml，先运行: python main.py init {self.name} ...")
        return load_yaml(self.config_path())

    def save_config(self, cfg: dict) -> None:
        import yaml
        with open(self.config_path(), "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)

    # ---------- 输入 ----------
    def reference_images(self, pcfg: dict) -> list[Path]:
        refs = []
        for pattern in pcfg.get("reference_images", []) or []:
            p = Path(pattern)
            if p.is_absolute():
                refs.extend(sorted(p.parent.glob(p.name)) if any(
                    ch in p.name for ch in "*?[") else ([p] if p.exists() else []))
            elif any(ch in pattern for ch in "*?["):
                refs.extend(sorted(self.dir.glob(pattern)))
            elif (self.dir / pattern).exists():
                refs.append(self.dir / pattern)
        return refs

    def script_text(self, pcfg: dict) -> str:
        # 优先内联脚本(单文件 brief)，其次脚本文件，最后 idea
        inline = (pcfg.get("script") or "").strip()
        if inline:
            return inline
        sf = pcfg.get("script_file")
        if sf:
            p = Path(sf)
            if not p.is_absolute():
                p = self.dir / sf
            if p.exists():
                return p.read_text(encoding="utf-8")
        return pcfg.get("idea", "") or ""

    def copy_inputs(self, script_src: str | None, image_srcs: list[str]) -> dict:
        """init 时把外部输入拷贝进项目 input/"""
        copied = {"script_file": None, "reference_images": []}
        if script_src:
            dst = self.path("input", Path(script_src).name)
            shutil.copyfile(script_src, dst)
            copied["script_file"] = f"input/{dst.name}"
        for i, src in enumerate(image_srcs, 1):
            ext = Path(src).suffix or ".png"
            dst = self.path("input", f"ref_{i:02d}{ext}")
            shutil.copyfile(src, dst)
            copied["reference_images"].append(f"input/{dst.name}")
        return copied

    # ---------- 产物 ----------
    def artifact(self, kind: str, filename: str):
        return self.path(kind, filename)

    def save_json(self, relpath: str, data) -> Path:
        return write_json(self.dir / relpath, data)

    def load_json(self, relpath: str, default=None):
        return read_json(self.dir / relpath, default)

    def ep_stem(self, episode: int) -> str:
        return f"ep{episode:02d}"

    def manifest(self) -> dict:
        return self.load_json("manifest.json", {"outputs": []})

    def add_output(self, entry: dict) -> None:
        m = self.manifest()
        m["outputs"] = [o for o in m["outputs"]
                        if o.get("episode") != entry.get("episode")] + [entry]
        self.save_json("manifest.json", m)