"""成本追踪: token/图片/视频用量 -> 人民币估算，写入 SQLite，支持预算熔断"""
from __future__ import annotations

import threading

from utils import get_logger

log = get_logger("cost")


class BudgetExceeded(RuntimeError):
    pass


class CostTracker:
    def __init__(self, settings: dict, task_manager):
        # 持有 settings 引用(而非快照)，项目级 runtime/pricing 覆盖即时生效
        self.settings = settings
        self.tasks = task_manager
        self.current_project = None
        self._lock = threading.Lock()
        self._reserved: dict[str, float] = {}  # 已提交未结算的预占成本(并发安全)

    @property
    def pricing(self) -> dict:
        return self.settings.get("pricing", {})

    @property
    def budget(self) -> float | None:
        v = float(self.settings.get("runtime", {}).get("budget_rmb", 0) or 0)
        return v or None

    def set_project(self, project: str) -> None:
        self.current_project = project

    # ---------- 计价 ----------
    def estimate(self, rec: dict) -> float:
        kind = rec.get("kind")
        model = rec.get("model", "")
        if kind == "text":
            p = self.pricing.get("text_models", {}).get(model)
            if not p:  # 未知模型按 qwen-plus 兜底
                p = self.pricing.get("text_models", {}).get("qwen-plus",
                                                            {"input": 0.0008, "output": 0.002})
            return (rec.get("input_tokens", 0) * p["input"] +
                    rec.get("output_tokens", 0) * p["output"]) / 1000.0
        if kind == "image":
            per = self.pricing.get("image_models", {}).get(model, 0.14)
            return per * rec.get("images", 1)
        if kind == "video":
            vm = self.pricing.get("video_models", {})
            entry = vm.get(model, vm.get("default", 15.0))
            if isinstance(entry, dict):
                # 美元计价: {per_million_tokens_usd, input_video_per_million_tokens_usd}
                rate = float(self.pricing.get("usd_to_rmb", 7.1))
                key = ("input_video_per_million_tokens_usd" if rec.get("has_input_video")
                       else "per_million_tokens_usd")
                per_m = float(entry.get(key, entry.get("per_million_tokens_usd", 0))) * rate
            else:
                per_m = float(entry)  # 人民币 / 1M token
            return rec.get("video_tokens", 0) * per_m / 1_000_000.0
        return 0.0

    # ---------- 记录 (作为 provider 的 usage_cb) ----------
    def record(self, rec: dict) -> None:
        # 动态路由提供实时价格目录的精确估价时直接采用，否则按 settings 价格表估算
        cost = rec["cost_rmb"] if rec.get("cost_rmb") is not None else self.estimate(rec)
        project = self.current_project or "_unknown"
        self.tasks.record_usage(project, rec, cost)
        log.info("用量 %s/%s %s -> ¥%.4f (项目累计 ¥%.2f)",
                 rec.get("provider"), rec.get("model"), rec.get("kind"), cost,
                 self.tasks.total_cost(project))

    # ---------- 预算 ----------
    def _spent_plus_reserved(self, project: str) -> float:
        return self.tasks.total_cost(project) + self._reserved.get(project, 0.0)

    def check_budget(self, project: str) -> None:
        if self.budget is None:
            return
        with self._lock:
            spent = self._spent_plus_reserved(project)
        if spent >= self.budget:
            raise BudgetExceeded(
                f"项目 {project} 已花费/预占 ¥{spent:.2f}，达到预算上限 ¥{self.budget:.2f}。"
                "调高 config/settings.yaml runtime.budget_rmb 后重跑即可续传。")

    def estimate_video_cost(self, params: dict, model: str, fps: int = 24) -> float:
        """按分辨率/时长/比例预估单条视频成本(用于提交前预占)"""
        from providers.seedance_client import _dims
        w, h = _dims(str(params.get("resolution", "1080p")),
                     str(params.get("ratio", "16:9")))
        tokens = int(w * h * fps * float(params.get("duration", 5)) / 1024)
        return self.estimate({"kind": "video", "model": model, "video_tokens": tokens})

    def acquire(self, project: str, amount: float) -> None:
        """原子地 检查预算+预占成本，防止并发镜头同时通过检查"""
        if self.budget is None:
            return
        with self._lock:
            spent = self._spent_plus_reserved(project)
            if spent + amount > self.budget:
                raise BudgetExceeded(
                    f"项目 {project} 已花费/预占 ¥{spent:.2f}，本条预计 ¥{amount:.2f}，"
                    f"将超出预算上限 ¥{self.budget:.2f}。"
                    "调高 config/settings.yaml runtime.budget_rmb 后重跑即可续传。")
            self._reserved[project] = self._reserved.get(project, 0.0) + amount

    def release(self, project: str, amount: float) -> None:
        with self._lock:
            self._reserved[project] = max(0.0, self._reserved.get(project, 0.0) - amount)

    def report(self, project: str) -> dict:
        rows = self.tasks.usage_rows(project)
        by_provider: dict[str, float] = {}
        by_model: dict[str, float] = {}
        for r in rows:
            by_provider[r["provider"]] = by_provider.get(r["provider"], 0) + r["cost_rmb"]
            by_model[r["model"]] = by_model.get(r["model"], 0) + r["cost_rmb"]
        return {
            "total_rmb": round(sum(r["cost_rmb"] for r in rows), 4),
            "by_provider": {k: round(v, 4) for k, v in by_provider.items()},
            "by_model": {k: round(v, 4) for k, v in by_model.items()},
            "calls": len(rows),
            "video_seconds": round(sum(r["duration"] for r in rows if r["kind"] == "video"), 1),
            "budget_rmb": self.budget,
        }