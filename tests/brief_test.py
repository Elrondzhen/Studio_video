"""单文件 brief 测试: python tests/brief_test.py

验证"每次复用只改一个文件"的设计:
1. run <brief.yaml> 自动建项目: 内联脚本/相对参考图路径解析/项目级 subtitle、video 覆盖
2. 修改 brief 重跑 -> 自动清空旧缓存全部重新生成
3. 未修改重跑 -> 断点续跑零新增成本
4. init --brief 只建项目不运行
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

import main as cli  # noqa: E402
from pipeline.asset_manager import AssetManager  # noqa: E402
from pipeline.task_manager import TaskManager  # noqa: E402
from utils import ROOT, load_configs, setup_logging  # noqa: E402

NAME = "_edge_brief"
TMP = ROOT / "tests" / "_tmp_brief"


def _clean(cfgs):
    db = ROOT / cfgs["settings"]["app"]["database"]
    tasks = TaskManager(db)
    tasks.delete_project(NAME)
    tasks.delete_project(NAME + "2")
    tasks.close()
    shutil.rmtree(ROOT / cfgs["settings"]["app"]["projects_dir"] / NAME, ignore_errors=True)
    shutil.rmtree(ROOT / cfgs["settings"]["app"]["projects_dir"] / (NAME + "2"), ignore_errors=True)
    shutil.rmtree(TMP, ignore_errors=True)


def main() -> int:
    cfgs = load_configs()
    setup_logging("ERROR")
    _clean(cfgs)

    # 准备 brief: 内联脚本 + 相对路径参考图 + 项目级覆盖
    (TMP / "refs").mkdir(parents=True)
    shutil.copyfile(ROOT / "projects/the_last_signal/input/ref_01.png",
                    TMP / "refs" / "ref.png")
    brief = {
        "name": NAME,
        "script": "测试故事: 深夜走廊尽头的红灯忽明忽暗，主播循声而去。",
        "reference_images": ["refs/*.png"],
        "episodes": 1, "language": "zh", "platforms": ["douyin"],
        "video": {"ratio": "16:9", "resolution": "720p",
                  "shot_duration": 5, "continuity_mode": "parallel"},
        "subtitle": {"languages": ["zh", "en"]},   # 覆盖全局 [zh]
        "runtime": {"budget_rmb": 100},
    }
    brief_path = TMP / "brief.yaml"
    brief_path.write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False),
                          encoding="utf-8")

    try:
        # ---- 1. run brief 自动建项目 + 覆盖生效 ----
        assert cli.main(["run", str(brief_path), "--mock"]) == 0
        assets = AssetManager(NAME, cfgs["settings"])
        assert assets.path("outputs", "ep01_final.mp4").exists(), "brief 运行未产出成片"
        assert assets.path("subtitles", "ep01_en.srt").exists(), "项目级 subtitle 覆盖未生效"
        bible = assets.load_json("style_bible.json")
        assert bible.get("reference_summary"), "相对路径参考图未解析"
        pcfg = assets.load_config()
        assert Path(pcfg["reference_images"][0]).is_absolute(), "参考图未转绝对路径"
        print("[1] OK  run brief 自动建项目, 内联脚本/相对参考图/subtitle覆盖 生效")

        # ---- 2. 修改 brief -> 清缓存重新生成 ----
        db = ROOT / cfgs["settings"]["app"]["database"]
        tasks = TaskManager(db)
        cost1 = tasks.total_cost(NAME)
        brief["episodes"] = 2
        brief["script"] = "修改后的故事: 发射室的磁带自行转动。"
        brief_path.write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False),
                              encoding="utf-8")
        assert cli.main(["run", str(brief_path), "--mock"]) == 0
        plan = assets.load_json("plan.json")
        assert len(plan["episodes"]) == 2, "修改 brief 后集数未更新"
        assert assets.path("outputs", "ep02_final.mp4").exists(), "第2集未生成"
        row = tasks.get(TaskManager.make_key(NAME, "plan"))
        assert row["attempts"] == 1, f"配置变更未清空缓存(attempts={row['attempts']})"
        cost2 = tasks.total_cost(NAME)
        assert cost2 > cost1, "重新生成未产生新成本"
        print(f"[2] OK  修改 brief -> 缓存清空重新生成 ¥{cost1:.2f} -> ¥{cost2:.2f}, 2集")

        # ---- 3. 未修改重跑 -> 零新增 ----
        assert cli.main(["run", str(brief_path), "--mock"]) == 0
        assert tasks.total_cost(NAME) == cost2, "未修改 brief 重跑产生了新增成本"
        print("[3] OK  未修改重跑 -> 断点续跑零新增")

        # ---- 4. init --brief 只建项目 ----
        brief2 = dict(brief, name=NAME + "2", episodes=1)
        brief2_path = TMP / "brief2.yaml"
        brief2_path.write_text(yaml.safe_dump(brief2, allow_unicode=True, sort_keys=False),
                               encoding="utf-8")
        assert cli.main(["init", "--brief", str(brief2_path)]) == 0
        assets2 = AssetManager(NAME + "2", cfgs["settings"])
        assert assets2.config_path().exists()
        assert not assets2.path("outputs", "ep01_final.mp4").exists(), "init 不应运行工作流"
        tasks.close()
        print("[4] OK  init --brief 只建项目不运行")
    finally:
        _clean(cfgs)

    print("BRIEF TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())