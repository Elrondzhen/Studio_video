"""动态模型路由: 实时读取 Modelflare 视频 API 价格，按性价比选择最优模型。

- 数据源: https://modelflare.dev/zh/pricing?view=media&type=video
  页面内嵌 <script id="modelflare-public-content-data"> JSON，含全部模型实时价格、
  支持的画幅/分辨率/时长/参考图数量、美元汇率(pricing_cny_rate)。
- 缓存: database/pricing_cache.json (TTL 可配)；网络失败自动回退缓存 →
  config/pricing_snapshot.json (随仓库分发的静态快照)。
- 计费兼顾输入(首帧/参考图/输入视频折扣档)与输出(分辨率/时长/token)，
  在能力约束内按策略(cost / balanced / quality)选出最高性价比模型。
- 固定链路(Seedance 直连)不受影响: model_routing.enabled=false 或无
  MODELFLARE_API_KEY 时完全沿用原流程。
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

from providers.seedance_client import _dims
from utils import ROOT, get_logger

log = get_logger("router")

PRICING_URL = "https://modelflare.dev/zh/pricing?view=media&type=video"
EMBED_RE = re.compile(
    r'<script id="modelflare-public-content-data" type="application/json">(.*?)</script>',
    re.S)
RES_ORDER = ["360p", "480p", "540p", "720p", "768p", "1080p", "2k", "4k"]

# 内置质量档位修正(0.4~1.0): 用于在同等价格下避免误选玩具模型
_TIER_KEYWORDS = [
    (("v4", "3.0", "3.1", "2.6", "2.5", "h3", "q4", "prime", "max", "omni"), 0.90),
    (("1.0", "2.0", "2.3", "2.7", "2.4"), 0.76),
]
_LITE_RE = re.compile(r"(^|[-_.])(flash|lite|mini|turbo|fast|preview)([-_.]|$)")
_TIER_FLOOR = 0.70  # 默认排除 fast/mini/lite 低质档；QC 升级时再放宽/升档

DEFAULT_ROUTING = {
    "enabled": False,              # true 开启动态路由；false 保留原固定链路
    "mode": "balanced",            # cost=最低价 / balanced=性价比最高 / quality=质量优先
    "api_base": "https://modelflare.dev/v1",
    "api_key_env": "MODELFLARE_API_KEY",
    "refresh_hours": 6,            # 价格缓存有效期(小时)
    "tier_floor": 0.70,            # 最低质量档位，默认排除 fast/mini/lite 廉价档
    "allow_resolution_fallback": True,  # 生成分辨率不支持时选更省钱的相邻档并 lanczos 放大
    "attach_references": True,     # 附带参考图作为 reference_image(不额外计费，提升一致性)
    "max_price_rmb": None,         # 可选单条上限(元)
    "exclude_models": [],
    "prefer_vendors": [],
    "only_models": [],
    "fallback_to_fixed": True,     # 路由不可用(无 key/无候选)时回退固定 Seedance 链路
}


@dataclass
class ModelSpec:
    name: str
    vendor: str
    billing_mode: str                 # video_resolution(按秒) / token(按1M token)
    ratios: list[str]
    resolutions: list[str]
    durations: list[int]
    max_references: int
    prices: dict[str, float]          # 分辨率 -> USD/秒 或 USD/1M token
    input_video_prices: dict[str, float] = field(default_factory=dict)
    official_prices: dict[str, float] = field(default_factory=dict)
    tier: float = 0.75
    discount: float = 1.0


@dataclass
class RouteDecision:
    model: str
    vendor: str
    resolution: str
    cost_rmb: float
    tier: float
    mode: str
    reason: str
    ratio: str = "3:4"
    duration: float = 5
    alternatives: list[dict] = field(default_factory=list)
    catalog_source: str = "snapshot"
    catalog_at: float = 0.0

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def _res_key(res: str) -> int:
    return RES_ORDER.index(res) if res in RES_ORDER else 99


def _tier_of(name: str, official_max: float, price_percentile: float) -> float:
    low = name.lower()
    if _LITE_RE.search(low) or "muse-video" in low or "pro-fast" in low:
        tier = 0.50 + 0.08 * price_percentile
    else:
        tier = 0.72 + 0.18 * price_percentile
        for keys, val in _TIER_KEYWORDS:
            if any(k in low for k in keys):
                tier = val + (0.06 * price_percentile)
                break
    if "-mf" in low:
        tier = min(1.0, tier + 0.05)
    return round(max(0.40, min(1.0, tier)), 3)


def _parse_raw(raw: dict, vendors: dict) -> ModelSpec | None:
    """把 Modelflare 页面原始条目规范化为 ModelSpec；非视频/非统一接口返回 None"""
    contract = raw.get("contract") or {}
    if contract.get("type") != "video":
        return None
    endpoints = raw.get("supported_endpoint_types") or []
    if "openai-video" not in endpoints:
        return None
    mode = raw.get("billing_mode") or ""
    sec = raw.get("video_resolution_price") or {}
    tok = raw.get("video_token_price") or {}
    if not sec and not tok:
        return None

    def split_prices(d: dict) -> tuple[dict, dict]:
        normal, iv = {}, {}
        for k, v in d.items():
            if not isinstance(v, (int, float)):
                continue
            key = str(k).lower().replace("_input_video", "")
            (iv if "_input_video" in str(k) else normal)[key] = float(v)
        return normal, iv

    prices, iv_prices = split_prices(sec if mode == "video_resolution" else tok)
    off_sec = raw.get("official_video_resolution_price") or {}
    off_tok = raw.get("official_video_token_price") or {}
    official, _ = split_prices(off_sec if mode == "video_resolution" else off_tok)
    if not prices:
        return None
    opts = (raw.get("media_options") or {}).get("video") or {}
    resolutions = [str(r).lower() for r in (opts.get("resolutions") or list(prices))]
    ratios = opts.get("ratios") or []
    durations = [int(d) for d in (opts.get("seconds") or [5, 10]) if int(d) > 0]
    return ModelSpec(
        name=str(raw["model_name"]),
        vendor=str(vendors.get(raw.get("vendor_id"), "unknown")),
        billing_mode="video_resolution" if mode == "video_resolution" else "token",
        ratios=[str(r) for r in ratios],
        resolutions=sorted(set(resolutions), key=_res_key),
        durations=durations,
        max_references=int(opts.get("max_references") or 0),
        prices=prices,
        input_video_prices=iv_prices,
        official_prices=official,
    )


def normalize_catalog(data: dict) -> dict:
    """从 modelflare-public-content-data 提取视频模型目录"""
    vendors = {v["id"]: v["name"] for v in data.get("vendors", [])}
    specs = [s for r in data.get("data", []) if (s := _parse_raw(r, vendors))]
    # 官方价格分位数用于质量档位估计(同系列内价格越高通常质量越好)
    off_vals = sorted(max(s.official_prices.values(), default=0.0) for s in specs)
    n = max(1, len(off_vals) - 1)
    for s in specs:
        omax = max(s.official_prices.values(), default=0.0)
        pct = (sum(1 for v in off_vals if v <= omax) - 1) / n if off_vals else 0.5
        s.tier = _tier_of(s.name, omax, pct)
        if s.official_prices and s.prices:
            ratios = [s.official_prices[k] / s.prices[k] for k in s.prices
                      if k in s.official_prices and s.prices[k] > 0]
            s.discount = round(sum(ratios) / len(ratios), 3) if ratios else 1.0
    return {
        "generated_at_ms": data.get("generated_at_ms", 0),
        "pricing_cny_rate": float(data.get("pricing_cny_rate") or 6.64),
        "pricing_version": data.get("pricing_version"),
        "models": [s.__dict__ for s in specs],
    }


class PricingCatalog:
    def __init__(self, settings: dict):
        self.cfg = dict(DEFAULT_ROUTING, **(settings.get("runtime", {}).get("model_routing") or {}))
        self.settings = settings
        self._lock = threading.Lock()
        db = Path(settings.get("app", {}).get("database", "database/tasks.db"))
        if not db.is_absolute():
            db = ROOT / db
        self.cache_path = db.parent / "pricing_cache.json"
        self.snapshot_path = ROOT / "config" / "pricing_snapshot.json"
        self.catalog: dict = {}
        self.source = "none"
        if self.enabled:
            self.load(force=False)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    def reconfigure(self, settings: dict) -> None:
        """项目级 runtime.model_routing 覆盖生效(不清空已加载的价格目录)"""
        self.settings = settings
        self.cfg = dict(DEFAULT_ROUTING,
                        **(settings.get("runtime", {}).get("model_routing") or {}))
        if self.enabled and not self.catalog.get("models"):
            self.load(force=False)

    @property
    def usd_to_rmb(self) -> float:
        return float((self.catalog or {}).get("pricing_cny_rate")
                     or self.settings.get("pricing", {}).get("usd_to_rmb", 7.1))

    # ---------- 加载 / 实时刷新 ----------
    def load(self, force: bool = False) -> dict:
        ttl = float(self.cfg.get("refresh_hours", 6)) * 3600
        cached = self._read_json(self.cache_path)
        fresh = bool(cached and cached.get("models") and
                     time.time() - float(cached.get("fetched_at", 0)) < ttl)
        if force or not fresh:
            try:
                live = self.fetch_live()
                self.catalog, self.source = live, "live"
                self._write_json(self.cache_path, dict(live, fetched_at=time.time()))
                log.info("实时价格已更新: %d 个视频模型 (汇率 %.3f, 版本 %s)",
                         len(live["models"]), live["pricing_cny_rate"],
                         live.get("pricing_version"))
                return self.catalog
            except Exception as e:
                log.warning("实时拉取价格失败(%s)，回退本地价格数据", e)
        if cached and cached.get("models"):
            self.catalog, self.source = cached, "cache"
        else:
            snap = self._read_json(self.snapshot_path) or {}
            self.catalog, self.source = snap, "snapshot"
        if self.catalog.get("models"):
            log.info("价格目录已加载: %d 个模型 (来源=%s, 汇率 %.3f)",
                     len(self.catalog["models"]), self.source, self.usd_to_rmb)
        return self.catalog

    def fetch_live(self, timeout: int = 20) -> dict:
        resp = requests.get(PRICING_URL, timeout=timeout,
                            headers={"User-Agent": "ai-studio-price-router/1.0"})
        resp.raise_for_status()
        m = EMBED_RE.search(resp.text)
        if not m:
            raise RuntimeError(f"价格页面结构变化，未找到内嵌 JSON: {PRICING_URL}")
        payload = json.loads(m.group(1))
        catalog = normalize_catalog(payload.get("data") or {})
        if not catalog["models"]:
            raise RuntimeError("价格目录为空")
        return catalog

    @staticmethod
    def _read_json(path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as e:
            log.warning("价格缓存写入失败: %s", e)

    def specs(self) -> list[ModelSpec]:
        if not self.catalog.get("models"):
            self.load(force=False)
        return [ModelSpec(**m) for m in self.catalog.get("models", [])]

    def get(self, name: str) -> ModelSpec | None:
        if not self.catalog.get("models"):
            self.load(force=False)
        for m in self.catalog.get("models", []):
            if m["name"] == name:
                return ModelSpec(**m)
        return None

    # ---------- 计价 ----------
    def pick_gen_resolution(self, spec: ModelSpec, want: str) -> str:
        """选实际生成分辨率：优先精确匹配；否则按配置向下省钱的邻近档，再向上"""
        if want in spec.resolutions:
            return want
        allow_down = bool(self.cfg.get("allow_resolution_fallback", True))
        lower = [r for r in spec.resolutions if _res_key(r) < _res_key(want)]
        higher = [r for r in spec.resolutions if _res_key(r) > _res_key(want)]
        if allow_down and lower:
            return max(lower, key=_res_key)
        if higher:
            return min(higher, key=_res_key)
        return max(spec.resolutions, key=_res_key)

    def estimate_cost(self, spec: ModelSpec, *, resolution: str, ratio: str,
                      duration: float, fps: int = 24, has_input_video: bool = False,
                      tokens: int | None = None) -> float:
        """人民币/条：同时考虑输入档位(输入视频折扣)与输出规格(分辨率/时长)"""
        res = self.pick_gen_resolution(spec, resolution)
        if spec.billing_mode == "video_resolution":
            usd = spec.prices.get(res, max(spec.prices.values())) * duration
        else:
            table = spec.input_video_prices if (has_input_video and spec.input_video_prices) \
                else spec.prices
            per_m = table.get(res) or spec.prices.get(res) or max(spec.prices.values())
            if tokens is None:
                w, h = _dims(res, ratio)
                tokens = int(w * h * fps * duration / 1024)
            usd = per_m * tokens / 1_000_000.0
        return round(usd * self.usd_to_rmb, 4)

    # ---------- 路由决策 ----------
    def select(self, *, ratio: str = "3:4", resolution: str = "1080p",
               duration: float = 5, fps: int = 24, has_first_frame: bool = False,
               has_input_video: bool = False, n_references: int = 0,
               escalation: int = 0) -> RouteDecision | None:
        """在能力约束内按 mode 选最高性价比模型。escalation 提高质量下限用于 QC 失败升级。"""
        specs = self.specs()
        if not specs:
            return None
        only = set(self.cfg.get("only_models") or [])
        excl = set(self.cfg.get("exclude_models") or [])
        prefer = set(self.cfg.get("prefer_vendors") or [])
        mode = str(self.cfg.get("mode") or "balanced")
        # QC/一致性不合格触发升档：改走质量优先，换更可靠的高档模型兜底
        if escalation > 0 and mode != "quality":
            mode = "quality"
        floor = max(0.0, float(self.cfg.get("tier_floor", 0.70)) + 0.08 * escalation)
        cap = self.cfg.get("max_price_rmb")
        need_ref = has_first_frame or n_references > 0

        candidates = []
        for s in specs:
            if only and s.name not in only:
                continue
            if s.name in excl:
                continue
            if s.ratios and ratio not in s.ratios:
                continue
            if s.durations and -1 not in s.durations and int(duration) not in s.durations:
                continue
            if need_ref and s.max_references < 1:
                continue
            if s.tier < floor:
                continue
            cost = self.estimate_cost(s, resolution=resolution, ratio=ratio,
                                      duration=duration, fps=fps,
                                      has_input_video=has_input_video)
            if cap is not None and cost > float(cap):
                continue
            vendor_bonus = 0.90 if prefer and s.vendor in prefer else 1.0
            if mode == "cost":
                score = cost
            elif mode == "quality":
                score = -s.tier * vendor_bonus
            else:  # balanced: 单位质量成本最低
                score = cost / ((s.tier * vendor_bonus) ** 2)
            candidates.append((score, cost, s))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1], -x[2].tier))
        score, cost, best = candidates[0]
        gen_res = self.pick_gen_resolution(best, resolution)
        reasons = [f"mode={mode}", f"档位{best.tier}", f"折扣{best.discount}x"]
        if has_input_video and best.input_video_prices:
            reasons.append("命中输入视频优惠档")
        if gen_res != resolution:
            reasons.append(f"生成{gen_res}→lanczos放大")
        if escalation:
            reasons.append(f"QC升级{escalation}级")
        return RouteDecision(
            model=best.name, vendor=best.vendor, resolution=gen_res,
            cost_rmb=cost, tier=best.tier, mode=mode,
            reason="; ".join(reasons), ratio=ratio, duration=duration,
            alternatives=[{"model": s.name, "cost_rmb": c, "tier": s.tier}
                          for _, c, s in candidates[1:4]],
            catalog_source=self.source,
            catalog_at=float(self.catalog.get("fetched_at", 0) or
                             self.catalog.get("generated_at_ms", 0) / 1000),
        )
