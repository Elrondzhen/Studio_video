"""生成分辨率/输出分辨率分离 + 超分钩子测试: python tests/upscale_test.py

1. gen_resolution=480p 生成 + resolution=720p 输出:
   计费按 480p token、成片为 720p (lanczos 放大)
2. upscale.method=command 外部超分钩子被逐镜头调用(标记文件验证)
3. 超分命令失败 -> 剪辑任务失败并报错
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

import main as cli  # noqa: E402
from pipeline.asset_manager import AssetManager  # noqa: E402
from pipeline.task_manager import TaskManager  # noqa: E402
from utils import ROOT, load_configs, setup_logging  # noqa: E402

NAME = "_edge_upscale"
TMP = ROOT / "tests" / "_tmp_up"


def _dims(path: Path, cfgs) -> tuple[int, int]:
    out = subprocess.run(
        [cfgs["settings"]["ffmpeg"]["ffprobe_bin"], "-v", "error",
         "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "json", str(path)], capture_output=True, text=True)
    s = json.loads(out.stdout)["streams"][0]
    return s["width"], s["height"]


def _clean(cfgs):
    tasks = TaskManager(ROOT / cfgs["settings"]["app"]["database"])
    tasks.delete_project(NAME)
    tasks.close()
    shutil.rmtree(ROOT / "projects" / NAME, ignore_errors=True)
    shutil.rmtree(TMP, ignore_errors=True)


def main() -> int:
    cfgs = load_configs()
    setup_logging("ERROR")
    _clean(cfgs)
    TMP.mkdir(parents=True)
    brief_path = TMP / "brief.yaml"
    brief = {
        "name": NAME, "script": "测试: 低分辨率生成高分辨率输出。",
        "reference_images": [], "episodes": 1, "language": "zh",
        "platforms": ["douyin"],
        "video": {"ratio": "16:9", "gen_resolution": "480p", "resolution": "720p",
                  "shot_duration": 5, "continuity_mode": "parallel"},
    }

    def save():
        brief_path.write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False),
                              encoding="utf-8")

    tasks = TaskManager(ROOT / cfgs["settings"]["app"]["database"])
    assets = AssetManager(NAME, cfgs["settings"])
    try:
        # ---- 1. 生成480p / 输出720p, 计费按480p ----
        save()
        assert cli.main(["run", str(brief_path), "--mock"]) == 0
        final = assets.path("outputs", "ep01_final.mp4")
        assert _dims(final, cfgs) == (1280, 720), f"输出尺寸错误: {_dims(final, cfgs)}"
        clip = assets.path("clips", "ep01_shot01.mp4")
        assert _dims(clip, cfgs) == (864, 480), f"生成尺寸错误: {_dims(clip, cfgs)}"
        rows = [r for r in tasks.usage_rows(NAME) if r["kind"] == "video"]
        expect_tokens = int(864 * 480 * 24 * 5 / 1024)  # 48600
        assert all(r["video_tokens"] == expect_tokens for r in rows), \
            f"计费未按生成分辨率: {[r['video_tokens'] for r in rows]}"
        print(f"[1] OK  480p生成(计费{expect_tokens}token/条) -> 720p成片, 3条共"
              f"¥{sum(r['cost_rmb'] for r in rows):.2f}")

        # ---- 2. 外部超分钩子逐镜头调用 ----
        marker = TMP / "hook.log"
        brief["video"]["upscale"] = {
            "method": "command",
            "command": ('ffmpeg -y -hide_banner -loglevel error -i {input} -c copy {output}'
                        f' & echo hit>>"{marker}"'),
        }
        save()
        assert cli.main(["run", str(brief_path), "--mock"]) == 0
        assert marker.exists(), "超分钩子未被调用"
        hits = len(marker.read_text().strip().splitlines())
        assert hits == 3, f"超分应按镜头调用3次, 实际 {hits}"
        assert final.exists() and _dims(final, cfgs) == (1280, 720)
        print("[2] OK  超分钩子逐镜头调用 3 次, 成片正常")

        # ---- 3. 超分命令失败 -> 剪辑失败 ----
        brief["video"]["upscale"]["command"] = "exit 1"
        save()
        rc = cli.main(["run", str(brief_path), "--mock"])
        assert rc == 1, f"超分失败应返回1, 实际 {rc}"
        row = tasks.get(TaskManager.make_key(NAME, "edit", 1))
        assert row["status"] == "failed" and "超分" in (row["error"] or ""), \
            f"剪辑任务未正确记录超分失败: {dict(row)}"
        print("[3] OK  超分命令失败 -> 剪辑任务 failed + 明确报错")
    finally:
        tasks.close()
        _clean(cfgs)

    print("UPSCALE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())