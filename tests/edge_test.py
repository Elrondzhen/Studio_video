"""边界/破坏性测试: python tests/edge_test.py

覆盖真实模式才会暴露、mock 正常路径测不到的问题:
1. 缺上游产物时的友好报错 (--only 跳阶段)
2. LLM 非法输出防御 (duration=7/3、重复 shot_id、提示词时长与分镜不一致)
3. init 覆盖保护 (--force)
4. 一致性重生成后报告刷新 (不复用陈旧 report)
5. 并行双镜头重生成后 prompts.json 完整性 (竞态写修复)
6. 生成失败时预算预占释放 + 失败任务重试续跑
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as cli  # noqa: E402
from pipeline.asset_manager import AssetManager  # noqa: E402
from pipeline.task_manager import TaskManager  # noqa: E402
from pipeline.workflow import Workflow  # noqa: E402
from utils import load_configs, setup_logging  # noqa: E402


def _clean(wf, name):
    with wf.tasks._lock:
        for t in ("tasks", "usage"):
            wf.tasks._conn.execute(f"DELETE FROM {t} WHERE project=?", (name,))
        wf.tasks._conn.commit()


def _project(cfgs, name):
    assets = AssetManager(name, cfgs["settings"])
    assets.save_config({
        "name": name, "idea": "边界测试", "script_file": None,
        "reference_images": [], "episodes": 1, "language": "zh",
        "platforms": ["douyin"],
        "video": {"ratio": "16:9", "resolution": "720p",
                  "shot_duration": 5, "continuity_mode": "parallel"},
    })
    return assets


def main() -> int:
    cfgs = load_configs()
    setup_logging("ERROR")
    wf = Workflow(cfgs, mock=True)

    # ---- 1. 缺上游产物友好报错 ----
    name = "_edge_artifact"
    assets = _project(cfgs, name)
    _clean(wf, name)
    try:
        wf.run_project(name, only=["refs", "plan", "script"])
        try:
            wf.run_project(name, only=["shots"])
            raise AssertionError("缺产物未报错")
        except RuntimeError as e:
            assert "缺少上游产物" in str(e), f"报错不友好: {e}"
        print("[1] OK  缺上游产物 -> 友好报错")
    finally:
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 2. LLM 非法输出防御 + 负 workers ----
    name = "_edge_llm"
    assets = _project(cfgs, name)
    _clean(wf, name)
    orig_board = wf.agents["storyboard"].board
    orig_build = wf.agents["prompt"].build

    def bad_board(script, bible, shot_duration=5, ratio="16:9", language="zh"):
        return {"episode": 1, "shots": [
            {"shot_id": 1, "duration": 7, "visual": "a", "subtitle_text": "一"},
            {"shot_id": 1, "duration": 3, "visual": "b", "subtitle_text": "二"},
            {"shot_id": 9, "duration": 10, "visual": "c", "subtitle_text": "三"},
        ]}

    def bad_build(storyboard, bible, video_defaults, language="zh"):
        res = orig_build(storyboard, bible, video_defaults, language)
        for rec in res["prompts"]:
            rec["params"]["duration"] = 7  # 非法时长
        return res

    wf.agents["storyboard"].board = bad_board
    wf.agents["prompt"].build = bad_build
    try:
        wf.run_project(name, workers=-1)  # 负并发应被钳制为1
        board = assets.load_json("storyboards/ep01_board.json")
        ids = [s["shot_id"] for s in board["shots"]]
        durs = [s["duration"] for s in board["shots"]]
        assert len(set(ids)) == 3, f"shot_id 未去重: {ids}"
        assert all(d in (5, 10) for d in durs), f"时长未规范化: {durs}"
        prompts = assets.load_json("prompts/ep01_prompts.json")["prompts"]
        assert [p["params"]["duration"] for p in prompts] == durs, "提示词时长未与分镜同步"
        for sid in ids:
            r = wf.tasks.result_of(TaskManager.make_key(name, "shot_video", 1, sid))
            assert r["duration"] in (5, 10), f"视频时长非法: {r}"
        assert assets.path("outputs", "ep01_final.mp4").exists()
        print(f"[2] OK  非法LLM输出防御 ids={ids} durs={durs}, workers=-1 钳制")
    finally:
        wf.agents["storyboard"].board = orig_board
        wf.agents["prompt"].build = orig_build
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 3. init 覆盖保护 ----
    name = "_edge_init"
    assets = AssetManager(name, cfgs["settings"])
    _clean(wf, name)
    try:
        assert cli.main(["init", name, "--idea", "x"]) == 0
        try:
            cli.main(["init", name, "--idea", "y"])
            raise AssertionError("重复 init 未被拦截")
        except SystemExit as e:
            assert "已存在" in str(e)
        assert cli.main(["init", name, "--idea", "y", "--force"]) == 0
        assert assets.load_config()["idea"] == "y"
        print("[3] OK  init 覆盖保护 + --force")
    finally:
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 4. 一致性重生成后报告刷新 ----
    name = "_edge_report"
    assets = _project(cfgs, name)
    _clean(wf, name)
    qc = wf.agents["qc"]
    orig_cons = qc.review_consistency
    try:
        wf.run_project(name)
        c1 = wf.tasks.total_cost(name)
        calls = {"n": 0}

        def flaky(shot_frames, refs, bible, characters, language="zh"):
            calls["n"] += 1
            res = orig_cons(shot_frames, refs, bible, characters, language)
            if calls["n"] == 1:
                for s in res["shots"]:
                    if s["shot_id"] == 2:
                        s["consistent"] = False
                        s["issues"] = ["外观漂移"]
                res["overall_pass"] = False
            return res

        qc.review_consistency = flaky
        wf.tasks.reopen(TaskManager.make_key(name, "consistency", 1))
        wf.run_project(name)
        c2 = wf.tasks.total_cost(name)
        assert c2 > c1, "重生成未产生新成本"
        report = assets.load_json("outputs/report.json")
        assert abs(report["cost"]["total_rmb"] - c2) < 0.01, \
            f"报告陈旧: report={report['cost']['total_rmb']} actual={c2}"
        print(f"[4] OK  一致性重生成后报告刷新 ¥{c1:.2f} -> ¥{c2:.2f}")
    finally:
        qc.review_consistency = orig_cons
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 5. 并行双镜头重生成 prompts.json 完整性 ----
    name = "_edge_race"
    assets = _project(cfgs, name)
    _clean(wf, name)
    qc = wf.agents["qc"]
    orig_cons = qc.review_consistency
    try:
        calls = {"n": 0}

        def flaky2(shot_frames, refs, bible, characters, language="zh"):
            calls["n"] += 1
            res = orig_cons(shot_frames, refs, bible, characters, language)
            if calls["n"] == 1:
                for s in res["shots"]:
                    if s["shot_id"] in (2, 3):
                        s["consistent"] = False
                        s["issues"] = ["服装不一致"]
                res["overall_pass"] = False
            return res

        qc.review_consistency = flaky2
        wf.run_project(name, workers=3)
        prompts = assets.load_json("prompts/ep01_prompts.json")  # 损坏会抛异常
        revised = [p["shot_id"] for p in prompts["prompts"]
                   if "画面稳定清晰" in (p.get("keyframe_prompt") or "")]
        assert set(revised) == {2, 3}, f"关键帧提示词修订缺失: {revised}"
        cons = assets.load_json("storyboards/ep01_consistency.json")
        assert cons["rounds"] == 2 and cons["overall_pass"]
        assert assets.path("outputs", "ep01_final.mp4").exists()
        print("[5] OK  并行双镜头重生成, prompts.json 完整, 复审通过")
    finally:
        qc.review_consistency = orig_cons
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    # ---- 6. 生成失败: 预占释放 + 重试续跑 ----
    name = "_edge_fail"
    assets = _project(cfgs, name)
    _clean(wf, name)
    orig_gen = wf.seedance.generate
    try:
        calls = {"n": 0}

        def fail_once(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("模拟 API 故障")
            return orig_gen(*a, **kw)

        wf.seedance.generate = fail_once
        try:
            wf.run_project(name)
            raise AssertionError("注入故障未导致失败")
        except RuntimeError:
            pass
        assert wf.costs._reserved.get(name, 0) == 0, "失败后预算预占未释放"
        wf.seedance.generate = orig_gen
        wf.run_project(name)  # 断点续跑: 失败任务重试
        assert assets.path("outputs", "ep01_final.mp4").exists()
        print("[6] OK  故障注入 -> 预占释放 -> 续跑成功")
    finally:
        wf.seedance.generate = orig_gen
        _clean(wf, name)
        shutil.rmtree(assets.dir, ignore_errors=True)

    print("EDGE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())