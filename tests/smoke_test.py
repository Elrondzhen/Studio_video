"""离线冒烟测试: python tests/smoke_test.py

不需要 API key，用 mock 模式跑通完整流水线并断言:
1. 成片/字幕/营销物料/报告全部产出
2. 断点续跑不产生新增成本
3. chain 连续性模式产出尾帧衔接文件
4. 关键帧自测(QC)结果落库
5. 跨镜头一致性自测: 不合格镜头定向重生成 + 剪辑自动重跑
测试项目与数据库记录在结束后自动清理。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.asset_manager import AssetManager  # noqa: E402
from pipeline.task_manager import TaskManager  # noqa: E402
from pipeline.workflow import Workflow  # noqa: E402
from utils import load_configs, setup_logging  # noqa: E402


def _clean(wf: Workflow, name: str) -> None:
    with wf.tasks._lock:
        for table in ("tasks", "usage"):
            wf.tasks._conn.execute(f"DELETE FROM {table} WHERE project=?", (name,))
        wf.tasks._conn.commit()


def _make_project(cfgs, name: str, mode: str) -> AssetManager:
    assets = AssetManager(name, cfgs["settings"])
    assets.save_config({
        "name": name, "idea": "冒烟测试: 深夜走廊的红灯", "script_file": None,
        "reference_images": [], "episodes": 1, "language": "zh",
        "platforms": ["douyin"],
        "video": {"ratio": "16:9", "resolution": "720p",
                  "shot_duration": 5, "continuity_mode": mode},
    })
    return assets


def _base_asserts(wf, assets, name, mode):
    final = assets.path("outputs", "ep01_final.mp4")
    assert final.exists(), f"[{mode}] 成片缺失"
    assert assets.path("subtitles", "ep01_zh.srt").exists(), f"[{mode}] 字幕缺失"
    assert assets.path("outputs", "ep01_marketing.json").exists(), f"[{mode}] 营销物料缺失"
    assert assets.path("outputs", "report.md").exists(), f"[{mode}] 报告缺失"
    assert assets.path("storyboards", "ep01_consistency.json").exists(), \
        f"[{mode}] 一致性自测产物缺失"
    # 关键帧自测结果落库(第一镜为 generate 策略)
    kf = wf.tasks.result_of(TaskManager.make_key(name, "keyframe", 1, 1))
    assert kf and kf.get("qc") and kf["qc"].get("pass"), f"[{mode}] 关键帧 QC 未执行"
    if mode == "chain":
        assert list(assets.path("frames").glob("*_tail.png")), "[chain] 未产出尾帧衔接文件"


def main() -> int:
    cfgs = load_configs()
    setup_logging("WARNING")
    wf = Workflow(cfgs, mock=True)

    # ---- 场景1/2: parallel 与 chain 全流程 + 续跑零成本 ----
    for mode in ("parallel", "chain"):
        name = f"_smoke_{mode}"
        assets = _make_project(cfgs, name, mode)
        _clean(wf, name)
        try:
            report = wf.run_project(name)
            _base_asserts(wf, assets, name, mode)
            assert report["cost"]["total_rmb"] > 0, f"[{mode}] 成本未记录"
            cost_before = wf.tasks.total_cost(name)
            wf.run_project(name)
            assert wf.tasks.total_cost(name) == cost_before, f"[{mode}] 续跑产生了新增成本"
            print(f"[{mode}] OK  成片={assets.path('outputs', 'ep01_final.mp4').name}  "
                  f"成本=¥{cost_before:.2f}  续跑零新增  关键帧QC+一致性自测通过")
        finally:
            _clean(wf, name)
            shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 场景3: 一致性自测不合格 -> 镜头2定向重生成 -> 剪辑重跑 ----
    name = "_smoke_regen"
    assets = _make_project(cfgs, name, "parallel")
    _clean(wf, name)
    qc_agent = wf.agents["qc"]
    orig = qc_agent.review_consistency
    calls = {"n": 0}

    def flaky(shot_frames, reference_images, style_bible, characters, language="zh"):
        calls["n"] += 1
        res = orig(shot_frames, reference_images, style_bible, characters, language)
        if calls["n"] == 1:  # 第一轮判定镜头2人物外观漂移
            for s in res["shots"]:
                if s["shot_id"] == 2:
                    s["consistent"] = False
                    s["issues"] = ["毛衣颜色与镜头1不一致"]
                    s["fix_suggestion"] = "强调米色毛衣"
            res["overall_pass"] = False
        return res

    qc_agent.review_consistency = flaky
    try:
        wf.run_project(name)
        cons = assets.load_json("storyboards/ep01_consistency.json")
        assert cons["rounds"] == 2, f"一致性重生成轮数异常: {cons['rounds']}"
        assert calls["n"] == 2, "一致性复审未执行"
        r2 = wf.tasks.result_of(TaskManager.make_key(name, "shot_video", 1, 2))
        assert "画面稳定清晰" in r2["prompt"], "镜头2提示词未被修订"
        assert wf.tasks.is_done(TaskManager.make_key(name, "edit", 1)), "剪辑未重跑"
        assert assets.path("outputs", "ep01_final.mp4").exists(), "重生成后成片缺失"
        assert all(s["consistent"] for s in cons["shots"]), "复审后仍标记不一致"
        print("[regen] OK  一致性不合格->镜头2定向重生成->提示词修订->剪辑重跑->复审通过")
    finally:
        qc_agent.review_consistency = orig
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())