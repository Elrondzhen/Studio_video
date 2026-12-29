"""动态模型路由测试: python tests/router_test.py

1. 实时价格拉取/缓存/离线快照回退
2. 双计费模型(按秒 / 按token + 输入视频优惠档)计价正确性
3. 路由约束(画幅/时长/参考图/黑名单/价格上限)与策略(cost/balanced/quality/QC升档)
4. 端到端 mock 工作流: 动态路由决策落盘、精确计费、报告节省额、固定链路不受影响
5. Modelflare 统一视频 API 请求结构(离线打桩验证)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

import main as cli  # noqa: E402
from pipeline.asset_manager import AssetManager  # noqa: E402
from pipeline.model_router import PricingCatalog, RouteDecision  # noqa: E402
from pipeline.task_manager import TaskManager  # noqa: E402
from providers.router_client import ModelflareVideoClient  # noqa: E402
from utils import ROOT, load_configs, setup_logging  # noqa: E402

NAME = "_edge_router"
NAME_FIXED = "_edge_router_fixed"
TMP = ROOT / "tests" / "_tmp_router"


def _clean(cfgs):
    tasks = TaskManager(ROOT / cfgs["settings"]["app"]["database"])
    for n in (NAME, NAME_FIXED):
        tasks.delete_project(n)
    tasks.close()
    shutil.rmtree(ROOT / "projects" / NAME, ignore_errors=True)
    shutil.rmtree(ROOT / "projects" / NAME_FIXED, ignore_errors=True)
    shutil.rmtree(TMP, ignore_errors=True)


def _brief(path: Path, name: str, enabled: bool) -> None:
    brief = {
        "name": name, "script": "测试: 动态模型路由性价比最优。",
        "reference_images": [], "episodes": 1, "language": "zh",
        "platforms": ["douyin"],
        "video": {"ratio": "3:4", "gen_resolution": "1080p", "resolution": "4k",
                  "shot_duration": 5, "continuity_mode": "parallel"},
        "runtime": {"budget_rmb": 500, "max_workers": 2,
                    "model_routing": {"enabled": enabled, "mode": "balanced"}},
    }
    path.write_text(yaml.safe_dump(brief, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")


def main() -> int:
    cfgs = load_configs()
    setup_logging("ERROR")
    _clean(cfgs)
    TMP.mkdir(parents=True)
    tasks = TaskManager(ROOT / cfgs["settings"]["app"]["database"])
    try:
        # ---- 1. 实时价格 + 缓存 + 快照回退 ----
        cat = PricingCatalog(cfgs["settings"])
        live = cat.load(force=True)
        assert live["models"] and live["pricing_cny_rate"] > 0
        by_name = {m["name"]: m for m in live["models"]}
        assert "seedance-2.6" in by_name and "wan2.7-i2v" in by_name
        assert cat.source == "live"
        assert cat.cache_path.exists()
        print(f"[1] OK  实时拉取 {len(live['models'])} 个视频模型, 汇率 {cat.usd_to_rmb}")

        # 断网 -> 用缓存
        orig = cat.fetch_live
        cat.fetch_live = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("offline"))
        cat.load(force=True)
        assert cat.source == "cache" and len(cat.catalog["models"]) == len(live["models"])
        # 断网且无缓存 -> 用随仓库静态快照
        cache_bak = cat.cache_path.read_text(encoding="utf-8")
        cat.cache_path.unlink()
        cat.load(force=True)
        assert cat.source == "snapshot" and len(cat.catalog["models"]) >= 80
        cat.cache_path.write_text(cache_bak, encoding="utf-8")
        cat.fetch_live = orig
        print("[2] OK  断网回退缓存 / 静态快照")

        # ---- 2. 双计费模型计价 ----
        s26 = cat.get("seedance-2.6")
        assert s26 and s26.billing_mode == "token"
        c_t2v = cat.estimate_cost(s26, resolution="1080p", ratio="3:4", duration=5)
        c_iv = cat.estimate_cost(s26, resolution="1080p", ratio="3:4", duration=5,
                                 has_input_video=True)
        assert c_iv < c_t2v, "输入视频优惠档应低于普通档"
        h3 = cat.get("MiniMax-H3")
        assert h3 and h3.billing_mode == "video_resolution"
        c_h3 = cat.estimate_cost(h3, resolution="768p", ratio="3:4", duration=5)
        assert abs(c_h3 - 0.0782608696 * 5 * cat.usd_to_rmb) < 0.01
        print(f"[3] OK  token档 ¥{c_t2v:.2f}(输入视频¥{c_iv:.2f}) / 按秒档 ¥{c_h3:.2f}")

        # ---- 3. 路由约束与策略 ----
        cat.cfg["exclude_models"] = []
        cat.cfg["max_price_rmb"] = None
        cat.cfg["only_models"] = []
        cat.cfg["prefer_vendors"] = []
        cat.cfg["tier_floor"] = 0.70
        for mode in ("cost", "balanced", "quality"):
            cat.cfg["mode"] = mode
            d = cat.select(ratio="3:4", resolution="1080p", duration=5, has_first_frame=True)
            assert d and d.cost_rmb > 0
            assert all(a["cost_rmb"] >= d.cost_rmb - 1e-6 for a in d.alternatives) if mode != "quality" else True
        cat.cfg["mode"] = "balanced"
        d = cat.select(ratio="3:4", resolution="1080p", duration=5, has_first_frame=True)
        d_up = cat.select(ratio="3:4", resolution="1080p", duration=5,
                          has_first_frame=True, escalation=2)
        assert d_up.tier > d.tier, "QC 升级后应选择更高档位模型"
        cat.cfg["max_price_rmb"] = 4.0
        d_cap = cat.select(ratio="3:4", resolution="1080p", duration=5,
                           has_first_frame=True)
        assert d_cap and d_cap.cost_rmb <= 4.0
        cat.cfg["max_price_rmb"] = None
        cat.cfg["only_models"] = ["seedance-2.6", "wan2.7-i2v"]
        d_only = cat.select(ratio="3:4", resolution="1080p", duration=5, has_first_frame=True)
        assert d_only.model in ("seedance-2.6", "wan2.7-i2v")
        cat.cfg["only_models"] = []
        cat.cfg["exclude_models"] = [d_only.model] if d_only else []
        d_ex = cat.select(ratio="3:4", resolution="1080p", duration=5, has_first_frame=True)
        assert d_ex.model != (d_only.model if d_only else "")
        cat.cfg["exclude_models"] = []
        print(f"[4] OK  策略/升档({d.model}→{d_up.model})/白名单/黑名单")

        # ---- 4. 端到端 mock 动态路由 ----
        p_dyn = TMP / "dyn.yaml"
        _brief(p_dyn, NAME, True)
        assert cli.main(["run", str(p_dyn), "--mock"]) == 0
        assets = AssetManager(NAME, cfgs["settings"])
        route = assets.load_json("outputs/route_decisions.json")
        assert route and route["enabled"] and route["shots"] == 3
        assert route["saved_rmb"] > 0, "动态路由应比固定 4K/1080p Seedance 省钱"
        report = (assets.path("outputs/report.md")).read_text(encoding="utf-8")
        assert "动态模型路由" in report
        rows = [r for r in tasks.usage_rows(NAME) if r["kind"] == "video"]
        assert len(rows) == 3 and all(r["provider"] == "modelflare" for r in rows)
        expect = sum(float(d["cost_rmb"]) for d in route["decisions"].values())
        assert abs(sum(r["cost_rmb"] for r in rows) - expect) < 1e-3
        all_rows = tasks.usage_rows(NAME)
        assert abs(tasks.total_cost(NAME) - sum(r["cost_rmb"] for r in all_rows)) < 1e-3
        print(f"[5] OK  动态路由全流程: {route['by_model']} "
              f"¥{route['routed_cost_rmb']:.2f} vs 固定 ¥{route['fixed_baseline_rmb']:.2f} "
              f"(省 ¥{route['saved_rmb']:.2f})")

        # ---- 5. 固定链路不受影响 ----
        p_fix = TMP / "fix.yaml"
        _brief(p_fix, NAME_FIXED, False)
        assert cli.main(["run", str(p_fix), "--mock"]) == 0
        af = AssetManager(NAME_FIXED, cfgs["settings"])
        assert not af.path("outputs/route_decisions.json").exists()
        frows = [r for r in tasks.usage_rows(NAME_FIXED) if r["kind"] == "video"]
        assert len(frows) == 3 and all(r["provider"] == "seedance" for r in frows)
        print("[6] OK  关闭路由时完全沿用原固定 Seedance 链路")

        # ---- 6. Modelflare 统一视频 API 请求结构(离线打桩) ----
        os.environ["MODELFLARE_API_KEY"] = "test-only-key"
        client = ModelflareVideoClient(cat, cfgs["settings"])
        calls = []

        class Resp:
            def __init__(self, data, code=200, chunks=None):
                self._data, self.status_code, self._chunks = data, code, chunks or []

            def json(self):
                return self._data

            def iter_content(self, chunk_size=1 << 20):
                return iter(self._chunks)

            def raise_for_status(self):
                pass

        real_request = __import__("requests").request

        def fake_request(method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if method == "POST" and url.endswith("/videos"):
                return Resp({"id": "task-123"})
            if method == "GET" and url.endswith("/videos/task-123"):
                return Resp({"id": "task-123", "status": "completed", "metadata": {}})
            if method == "GET" and url.endswith("/content"):
                return Resp({}, chunks=[b"fake-mp4-bytes"])
            raise AssertionError(f"未预期请求: {method} {url}")

        import requests
        requests.request = fake_request
        try:
            decision = RouteDecision(model="seedance-2.6", vendor="ByteDance",
                                     resolution="1080p", cost_rmb=12.34, tier=0.96,
                                     mode="balanced", reason="test")
            out = TMP / "out.mp4"
            info = client.generate("一只猫", out, first_frame=ROOT / "projects/the_last_signal/input/ref_01.png",
                                   params={"ratio": "3:4", "duration": 5, "resolution": "1080p"},
                                   decision=decision,
                                   reference_images=[ROOT / "projects/the_last_signal/input/ref_01.png"])
            assert calls[0][0] == "POST" and calls[0][1].endswith("/v1/videos")
            payload = calls[0][2]
            assert payload["model"] == "seedance-2.6" and payload["resolution"] == "1080p"
            assert payload["duration"] == 5 and payload["ratio"] == "3:4"
            roles = [c.get("role") for c in payload["content"]]
            assert roles == ["first_frame", "reference_image"] or "first_frame" in roles
            assert out.read_bytes() == b"fake-mp4-bytes"
            assert info["cost_rmb"] == 12.34
        finally:
            requests.request = real_request
            os.environ.pop("MODELFLARE_API_KEY", None)
        print("[7] OK  Modelflare /v1/videos 提交/轮询/下载/计费结构正确")
    finally:
        tasks.close()
        _clean(cfgs)

    print("ROUTER TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
