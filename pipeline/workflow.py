"""工作流编排: 参考图分析 -> 剧集规划 -> (每集: 剧本 -> 分镜 -> 连续性 -> 提示词
-> 关键帧+关键帧QC -> Seedance 生成 -> 视频QC -> 跨镜头一致性自测 -> 字幕 -> 剪辑 -> 营销)
-> 成本报告

三道自测闭环: 关键帧vs参考图(不合格重绘) / 视频质量(不合格修订重生成) /
跨镜头人物一致性(不合格镜头定向重生成+重新剪辑)
特性: SQLite 断点续跑 / 镜头级并发 / chain 尾帧连续性 / 预算熔断(原子预占)
"""
from __future__ import annotations

import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from agents import (ContinuityAgent, LocalizationAgent, MarketingAgent,
                    PromptEngineer, QCAgent, ScriptWriter, StoryboardAgent,
                    StoryPlanner)
from media import ImageGenerator, SubtitleProcessor, VideoAnalyzer
from providers import (MockQwenClient, MockRouterVideoClient,
                       MockSeedanceClient, ModelflareVideoClient, QwenClient,
                       SeedanceClient)
from .model_router import PricingCatalog, RouteDecision
from utils import ROOT, deep_merge, get_logger, probe_duration, read_json

from .asset_manager import AssetManager
from .cost_tracker import BudgetExceeded, CostTracker
from .task_manager import TaskManager
from .video_editor import VideoEditor

log = get_logger("workflow")

STAGES = ["refs", "plan", "script", "board", "continuity", "prompts",
          "shots", "consistency", "subtitles", "edit", "marketing", "report"]
EPISODE_STAGES = {"script", "board", "continuity", "prompts", "shots",
                  "consistency", "subtitles", "edit", "marketing"}


def write_report(assets: AssetManager, tasks: TaskManager, costs: CostTracker,
                 project: str) -> dict:
    """生成 outputs/report.json + report.md (CLI report 与工作流共用)"""
    cost = costs.report(project)
    summary = tasks.summary(project)
    failed = tasks.failed_tasks(project)
    report = {"project": project, "cost": cost, "tasks": summary,
              "failed": [{"key": f["key"], "error": f["error"]} for f in failed],
              "outputs": assets.manifest().get("outputs", [])}
    route_file = assets.path("outputs/route_decisions.json")
    if route_file.exists():
        report["routing"] = read_json(route_file, {})
    assets.save_json("outputs/report.json", report)
    lines = [f"# 项目报告: {project}", "",
             f"- 总成本: ¥{cost['total_rmb']:.2f} (预算 ¥{cost['budget_rmb'] or '∞'})",
             f"- API 调用: {cost['calls']} 次, 视频 {cost['video_seconds']}s",
             f"- 分模型成本: {cost['by_model']}", "",
             "## 任务统计", "| 阶段 | 状态 | 数量 |", "|---|---|---|"]
    lines += [f"| {r['stage']} | {r['status']} | {r['n']} |" for r in summary]
    cons_files = sorted(assets.path("storyboards").glob("*_consistency.json"))
    if cons_files:
        lines += ["", "## 跨镜头一致性自测"]
        for cf in cons_files:
            data = read_json(cf, {})
            if data.get("skipped"):
                continue
            bad = [s["shot_id"] for s in data.get("shots", [])
                   if not s.get("consistent", True)]
            status = "通过" if not bad else \
                f"{data.get('rounds', 1)} 轮后镜头 {bad} 仍有问题(详见 {cf.name})"
            lines.append(f"- {cf.stem.replace('_consistency', '')}: {status}")
    if failed:
        lines += ["", "## 失败任务"] + [f"- {f['key']}: {f['error']}" for f in failed]
    routing = report.get("routing")
    if routing and routing.get("enabled"):
        lines += ["", "## 动态模型路由",
                  f"- 价格来源: {routing.get('catalog_source')} "
                  f"(模式 {routing.get('mode')}, 汇率 {routing.get('usd_to_rmb')})",
                  f"- 路由镜头 {routing.get('shots')} 条, 模型分布: {routing.get('by_model')}",
                  f"- 路由估算 ¥{routing.get('routed_cost_rmb', 0):.2f} / "
                  f"固定链路基线 ¥{routing.get('fixed_baseline_rmb', 0):.2f} "
                  f"(节省 ¥{routing.get('saved_rmb', 0):.2f})"]
    lines += ["", "## 成片"] + [
        f"- EP{o['episode']}: {o['final']} ({o['duration']}s)"
        for o in report["outputs"]]
    assets.path("outputs", "report.md").write_text("\n".join(lines), encoding="utf-8")
    return report


class Workflow:
    def __init__(self, configs: dict, mock: bool = False):
        self.settings = configs["settings"]
        self.seedance_cfg = configs["seedance"]
        self._base_settings = copy.deepcopy(self.settings)  # 项目级覆盖前的全局基线
        self.mock = mock or self.settings.get("mode") == "mock"
        db = Path(self.settings["app"]["database"])
        if not db.is_absolute():
            db = ROOT / db
        self.tasks = TaskManager(db)
        self.costs = CostTracker(self.settings, self.tasks)

        qwen_cls = MockQwenClient if self.mock else QwenClient
        self.qwen = qwen_cls(configs["qwen"], self.settings, usage_cb=self.costs.record)
        # 动态模型路由: 关/无 key 时完全沿用原固定 Seedance 链路
        self.router = PricingCatalog(self.settings)
        self.routing_active = False
        self._setup_video_client()
        self.agents = {
            "story": StoryPlanner(self.qwen),
            "script": ScriptWriter(self.qwen),
            "storyboard": StoryboardAgent(self.qwen),
            "prompt": PromptEngineer(self.qwen),
            "continuity": ContinuityAgent(self.qwen),
            "localization": LocalizationAgent(self.qwen),
            "qc": QCAgent(self.qwen),
            "marketing": MarketingAgent(self.qwen),
        }
        self.image_gen = ImageGenerator(self.qwen, self.settings)
        self.analyzer = VideoAnalyzer(self.settings)
        self.subtitles = SubtitleProcessor(self.settings, self.agents["localization"])
        self.editor = VideoEditor(self.settings)
        if self.mock:
            log.info("== MOCK 模式: 不调用付费 API，视频为 ffmpeg 占位片段 ==")

    # ---------- 视频客户端选择 ----------
    def _setup_video_client(self) -> None:
        cfgs = self.seedance_cfg
        mode = "router" if self.router.enabled else "fixed"
        # 同一模式避免重复创建客户端(保留测试/外部对 client 的打桩与调用记录)
        if getattr(self, "_client_mode", None) == mode and hasattr(self, "video_client"):
            return
        if self.router.enabled:
            if self.mock:
                self.video_client = MockRouterVideoClient(
                    self.router, self.settings, usage_cb=self.costs.record)
                self.routing_active = True
                self.seedance = self.video_client
                self._client_mode = "router"
                return
            try:
                self.video_client = ModelflareVideoClient(
                    self.router, self.settings, usage_cb=self.costs.record)
                self.routing_active = True
                self.seedance = self.video_client
                self._client_mode = "router"
                return
            except RuntimeError as e:
                if not self.router.cfg.get("fallback_to_fixed", True):
                    raise
                log.warning("动态路由不可用(%s)，回退固定 Seedance 链路", e)
        seed_cls = MockSeedanceClient if self.mock else SeedanceClient
        self.video_client = seed_cls(cfgs, self.settings, usage_cb=self.costs.record)
        self.routing_active = False
        self.seedance = self.video_client  # 兼容旧属性名
        self._client_mode = "router" if self.routing_active else "fixed"

    # ---------- 任务包装 ----------
    def _load_artifact(self, assets: AssetManager, relpath: str):
        data = assets.load_json(relpath)
        if data is None:
            raise RuntimeError(
                f"缺少上游产物 {relpath}，请先运行对应阶段"
                "(去掉 --only 限制按顺序执行，或先跑上游阶段)")
        return data

    def _run_task(self, project: str, stage: str, fn, episode: int = 0,
                  shot: int = 0, payload: dict | None = None):
        key = TaskManager.make_key(project, stage, episode, shot)
        self.tasks.ensure(key, project, stage, episode, shot, payload)
        if self.tasks.is_done(key):
            log.info("复用已完成任务: %s", key)
            return self.tasks.result_of(key)
        self.tasks.set_status(key, "running", inc_attempts=True)
        try:
            result = fn()
            self.tasks.set_status(key, "done", result=result)
            return result
        except Exception as e:
            self.tasks.set_status(key, "failed", error=f"{type(e).__name__}: {e}")
            raise

    # ---------- 各阶段 ----------
    def _stage_refs(self, assets: AssetManager, pcfg: dict, project: str):
        def fn():
            refs = assets.reference_images(pcfg)
            bible = self.agents["storyboard"].analyze_references(
                refs, pcfg.get("language", "zh"))
            assets.save_json("style_bible.json", bible)
            return {"references": [str(r) for r in refs]}
        return self._run_task(project, "refs", fn)

    def _stage_plan(self, assets: AssetManager, pcfg: dict, project: str):
        def fn():
            bible = assets.load_json("style_bible.json", {})
            idea = assets.script_text(pcfg)
            if not idea.strip():
                raise ValueError("项目缺少故事脚本/创意: project.yaml 的 idea 或 script_file")
            requested = int(pcfg.get("episodes", 1))
            plan = self.agents["story"].plan(
                idea, bible, requested, pcfg.get("language", "zh"))
            # 防御: LLM 输出可能缺 index/title 或集数不符
            eps = plan.get("episodes") or []
            for i, ep in enumerate(eps, 1):
                ep.setdefault("index", i)
                ep.setdefault("title", f"第{ep['index']}集")
                ep.setdefault("synopsis", "")
            if len(eps) != requested:
                log.warning("规划集数 %d 与请求 %d 不符，按模型输出执行", len(eps), requested)
            plan["episodes"] = eps
            assets.save_json("plan.json", plan)
            return plan
        return self._run_task(project, "plan", fn)

    def _stage_script(self, assets, pcfg, project, ep_plan):
        idx = ep_plan["index"]
        stem = assets.ep_stem(idx)

        def fn():
            bible = assets.load_json("style_bible.json", {})
            plan = assets.load_json("plan.json", {})
            script = self.agents["script"].write(
                ep_plan, bible, plan.get("characters", []), pcfg.get("language", "zh"))
            assets.save_json(f"scripts/{stem}_script.json", script)
            return script
        return self._run_task(project, "script", fn, episode=idx)

    def _stage_board(self, assets, pcfg, vcfg, project, idx):
        stem = assets.ep_stem(idx)

        def fn():
            bible = assets.load_json("style_bible.json", {})
            script = self._load_artifact(assets, f"scripts/{stem}_script.json")
            board = self.agents["storyboard"].board(
                script, bible, int(vcfg.get("shot_duration", 5)),
                vcfg.get("ratio", "16:9"), pcfg.get("language", "zh"))
            # 防御: 镜头时长只能是 5/10; shot_id 必须唯一(模型可能返回非法值)
            shots = board.get("shots") or []
            if not shots:
                raise ValueError("分镜结果为空，请检查剧本或重跑 board 阶段")
            seen = set()
            for i, sh in enumerate(shots, 1):
                sid = sh.get("shot_id")
                if not isinstance(sid, int) or sid in seen or sid <= 0:
                    sid = i
                    while sid in seen:
                        sid += 1
                sh["shot_id"] = sid
                seen.add(sid)
                try:
                    d = int(sh.get("duration", vcfg.get("shot_duration", 5)))
                except (TypeError, ValueError):
                    d = int(vcfg.get("shot_duration", 5))
                sh["duration"] = 5 if d <= 7 else 10
            board["shots"] = shots
            assets.save_json(f"storyboards/{stem}_board.json", board)
            return board
        return self._run_task(project, "board", fn, episode=idx)

    def _stage_continuity(self, assets, pcfg, vcfg, project, idx, has_ref):
        stem = assets.ep_stem(idx)

        def fn():
            bible = assets.load_json("style_bible.json", {})
            board = self._load_artifact(assets, f"storyboards/{stem}_board.json")
            result = self.agents["continuity"].check(
                board, bible, vcfg.get("continuity_mode", "parallel"),
                has_ref, pcfg.get("language", "zh"))
            # 防御: 修订镜头与原镜头按位合并，保证 shot_id/duration 等字段完整
            orig = board.get("shots", [])
            revised = result.get("revised_shots") or []
            if len(revised) != len(orig):
                revised = orig
            merged = []
            for o, r in zip(orig, revised):
                m = dict(o)
                if isinstance(r, dict):
                    m.update({k: v for k, v in r.items() if v is not None})
                m["shot_id"] = o["shot_id"]
                merged.append(m)
            result["revised_shots"] = merged
            assets.save_json(f"storyboards/{stem}_continuity.json", result)
            return result
        return self._run_task(project, "continuity", fn, episode=idx)

    def _stage_prompts(self, assets, pcfg, vcfg, project, idx):
        stem = assets.ep_stem(idx)

        def fn():
            bible = assets.load_json("style_bible.json", {})
            cont = self._load_artifact(assets, f"storyboards/{stem}_continuity.json")
            board = {"episode": idx, "shots": cont["revised_shots"]}
            prompts = self.agents["prompt"].build(
                board, bible,
                {"ratio": vcfg.get("ratio", "16:9"),
                 "resolution": vcfg.get("gen_resolution") or vcfg.get("resolution", "1080p")},
                pcfg.get("language", "zh"))
            # 时长以规范化后的分镜为准(保证视频/字幕时间轴一致，防御模型非法值)
            shot_dur = {sh["shot_id"]: sh.get("duration", 5)
                        for sh in cont["revised_shots"]}
            for rec in prompts.get("prompts", []):
                params = rec.setdefault("params", {})
                d = shot_dur.get(rec.get("shot_id"), params.get("duration", 5))
                try:
                    d = int(d)
                except (TypeError, ValueError):
                    d = 5
                params["duration"] = 5 if d <= 7 else 10
            assets.save_json(f"prompts/{stem}_prompts.json", prompts)
            return prompts
        return self._run_task(project, "prompts", fn, episode=idx)

    # ---------- 镜头级生成 ----------
    def _shot_keyframe(self, assets, project, idx, shot, prompt_rec, vcfg, refs,
                       prev_tail: Path | None):
        """解析首帧。prev_tail 由 chain 模式传入; 其余走 keyframe 任务缓存。"""
        strategy = shot.get("first_frame_strategy", "generate")
        sid = shot["shot_id"]
        stem = f"{assets.ep_stem(idx)}_shot{sid:02d}"
        if strategy == "prev_tail" and prev_tail is not None:
            return prev_tail
        if strategy == "none":
            return None

        def fn():
            out = assets.path("keyframes", f"{stem}.png")
            p = self.image_gen.keyframe(shot, prompt_rec, out,
                                        vcfg.get("ratio", "16:9"), refs)
            if p is None:
                return {"path": None}
            # 自测1: 关键帧 vs 参考图/风格圣经，不合格修订提示词重绘(比重生成视频便宜得多)
            qc_res = None
            rt = self.settings.get("runtime", {})
            if strategy == "generate" and rt.get("keyframe_qc", True):
                bible = assets.load_json("style_bible.json", {})
                kf_prompt = prompt_rec.get("keyframe_prompt") or prompt_rec.get("prompt", "")
                max_regen = int(rt.get("keyframe_max_regenerations", 2))
                for attempt in range(max_regen + 1):
                    qc_res = self.agents["qc"].review_keyframe(
                        p, refs, bible, kf_prompt, self._lang(assets))
                    if qc_res.get("pass") or attempt >= max_regen:
                        if not qc_res.get("pass"):
                            log.warning("关键帧 %s QC 未通过但已达重绘上限", stem)
                        break
                    log.info("关键帧 %s 与参考不一致(score=%s)，修订后重绘",
                             stem, qc_res.get("score"))
                    kf_prompt = self.agents["prompt"].revise(
                        kf_prompt, qc_res.get("issues", []) + [qc_res.get("fix_suggestion", "")],
                        bible)
                    p = self.qwen.generate_image(
                        kf_prompt, out, size=self.image_gen.size_for_ratio(vcfg.get("ratio", "16:9")))
            return {"path": str(p), "qc": qc_res}
        res = self._run_task(project, "keyframe", fn, episode=idx, shot=sid)
        return Path(res["path"]) if res.get("path") else None

    def _shot_video(self, assets, project, idx, shot, prompt_rec, first_frame, vcfg,
                    context_images: list | None = None, escalation: int = 0):
        """视频生成 + 自测2(视频QC，带参考图上下文) + 不通过则修订提示词重生成。
        动态路由按实时价格为每条镜头选最优模型；QC 失败自动升档。
        支持 task_id 断点续传。"""
        sid = shot["shot_id"]
        stem = f"{assets.ep_stem(idx)}_shot{sid:02d}"
        key = TaskManager.make_key(project, "shot_video", idx, sid)
        max_regen = int(self.settings.get("runtime", {}).get("qc_max_regenerations", 1))
        bible = assets.load_json("style_bible.json", {})
        refs = assets.reference_images(assets.load_config())
        fps = int(vcfg.get("fps", 24))

        def resolve_decision(params, attempt, payload_decisions, input_video):
            """返回 (RouteDecision|None, model, est_rmb)；同一次 attempt 复用已存决策"""
            saved = payload_decisions.get(str(attempt))
            if saved and self.routing_active:
                d = RouteDecision(**saved)
                params["resolution"] = d.resolution
                return d, d.model, d.cost_rmb
            if self.routing_active:
                d = self.router.select(
                    ratio=params["ratio"], resolution=params["resolution"],
                    duration=params["duration"], fps=fps,
                    has_first_frame=bool(first_frame), has_input_video=bool(input_video),
                    n_references=len(refs), escalation=escalation + attempt)
                if d:
                    params["resolution"] = d.resolution
                    return d, d.model, d.cost_rmb
                if not self.router.cfg.get("fallback_to_fixed", True):
                    raise RuntimeError("动态路由无满足约束的视频模型")
                log.warning("动态路由无可用模型，回退固定 Seedance 链路")
            model = self.seedance._pick_model(has_image=bool(first_frame))
            est = self.costs.estimate_video_cost(params, model, fps)
            return None, model, est

        def fn():
            payload = self.tasks.payload_of(key)
            task_ids = payload.get("task_ids", {})
            decisions = payload.get("decisions", {})
            attempt = int(payload.get("attempt", 0))
            prompt = payload.get("prompt") or prompt_rec["prompt"]
            params = dict(prompt_rec.get("params", {}))
            # 防御: Seedance 只接受 5/10 秒，模型可能返回其他值
            try:
                d = int(params.get("duration", shot.get("duration", 5)))
            except (TypeError, ValueError):
                d = 5
            params["duration"] = 5 if d <= 7 else 10
            params.setdefault("resolution",
                              vcfg.get("gen_resolution") or vcfg.get("resolution", "1080p"))
            params.setdefault("ratio", vcfg.get("ratio", "16:9"))
            params["watermark"] = vcfg.get("watermark", False)
            # 可选: 镜头级输入视频(参考视频/视频编辑)，走更低计费档
            input_video = shot.get("input_video") or prompt_rec.get("input_video")
            qc = None
            while True:
                suffix = "" if attempt == 0 else f"_v{attempt + 1}"
                clip = assets.path("clips", f"{stem}{suffix}.mp4")
                decision, model, est = resolve_decision(params, attempt, decisions,
                                                        input_video)
                decisions[str(attempt)] = decision.to_dict() if decision else None
                # 预算: 原子地检查+预占本条预估成本，结算后释放(并发安全)
                self.costs.acquire(project, est)
                try:
                    # 断点续传: 已提交未下载的 video 任务直接复用
                    task_id = task_ids.get(str(attempt))
                    if not task_id:
                        task_id = self.video_client.create_task(
                            prompt, first_frame=first_frame, input_video=input_video,
                            params=params, model=model, decision=decision,
                            reference_images=refs)
                        task_ids[str(attempt)] = task_id
                        self.tasks.update_payload(key, {
                            "task_ids": task_ids, "attempt": attempt, "prompt": prompt,
                            "decisions": decisions})
                    info = self.video_client.generate(
                        prompt, clip, first_frame=first_frame, input_video=input_video,
                        params=params, model=model, task_id=task_id, decision=decision,
                        reference_images=refs)
                finally:
                    self.costs.release(project, est)
                frames = self.analyzer.extract_qc_frames(
                    clip, assets.path("frames"), f"{stem}{suffix}")
                qc = self.agents["qc"].review(frames, prompt, bible,
                                              self._lang(assets),
                                              context_images=context_images)
                if qc.get("pass") or attempt >= max_regen:
                    if not qc.get("pass"):
                        log.warning("镜头 %s QC 未通过但已达重生成上限，保留最佳结果", stem)
                    return {"clip": str(clip), "qc": qc, "attempts": attempt + 1,
                            "prompt": prompt, "seedance_task_id": info["task_id"],
                            "model": info.get("model"),
                            "router": decision.to_dict() if decision else None,
                            "duration": float(params.get("duration", 5)),
                            "shot_id": sid}
                log.info("镜头 %s QC 未通过(score=%s)，修订提示词后重生成", stem, qc.get("score"))
                prompt = self.agents["prompt"].revise(
                    prompt, qc.get("issues", []) + [qc.get("fix_suggestion", "")], bible)
                attempt += 1
                self.tasks.update_payload(key, {"attempt": attempt, "prompt": prompt})
        return self._run_task(project, "shot_video", fn, episode=idx, shot=sid)

    def _lang(self, assets: AssetManager) -> str:
        try:
            return assets.load_config().get("language", "zh")
        except FileNotFoundError:
            return "zh"

    def _stage_shots(self, assets, pcfg, vcfg, project, idx, workers):
        stem = assets.ep_stem(idx)
        cont = self._load_artifact(assets, f"storyboards/{stem}_continuity.json")
        prompts = self._load_artifact(assets, f"prompts/{stem}_prompts.json")
        shots = cont["revised_shots"]
        pmap = {p["shot_id"]: p for p in prompts["prompts"]}
        refs = assets.reference_images(pcfg)
        mode = vcfg.get("continuity_mode", "parallel")

        def one_shot(shot, prev_tail=None):
            prec = pmap.get(shot["shot_id"])
            if not prec:
                raise ValueError(f"镜头 {shot['shot_id']} 缺少提示词")
            first_frame = self._shot_keyframe(assets, project, idx, shot, prec,
                                              vcfg, refs, prev_tail)
            # 视频 QC 上下文: 参考图 + 上一镜尾帧(chain 模式)，用于人物一致性对照
            context = refs[:1] + ([prev_tail] if prev_tail else [])
            return self._shot_video(assets, project, idx, shot, prec, first_frame,
                                    vcfg, context_images=context)

        results = []
        if mode == "chain":
            prev_tail = None
            for shot in shots:
                res = one_shot(shot, prev_tail)
                results.append(res)
                prev_tail = self.analyzer.extract_tail_frame(
                    res["clip"], assets.path("frames", f"{stem}_shot{shot['shot_id']:02d}_tail.png"))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(one_shot, sh): sh["shot_id"] for sh in shots}
                errors = []
                for fut in as_completed(futures):
                    sid = futures[fut]
                    try:
                        results.append(fut.result())
                    except BudgetExceeded:
                        raise
                    except Exception as e:
                        log.error("镜头 %s 失败: %s", sid, e)
                        errors.append((sid, e))
                if errors:
                    raise RuntimeError(f"{len(errors)} 个镜头生成失败: "
                                       f"{[(s, str(e)) for s, e in errors]}")
        results.sort(key=lambda r: r["shot_id"])
        return {"episode": idx, "shots": results}

    # ---------- 自测3: 跨镜头一致性 ----------
    def _stage_consistency(self, assets, pcfg, vcfg, project, idx, workers):
        """全部镜头生成后，抽代表帧做跨镜头人物/道具/风格比对；
        不合格镜头修订提示词定向重生成，并重开剪辑任务。"""
        stem = assets.ep_stem(idx)

        def fn():
            rt = self.settings.get("runtime", {})
            if not rt.get("consistency_check", True):
                return {"skipped": True}
            cont = self._load_artifact(assets, f"storyboards/{stem}_continuity.json")
            shots = cont["revised_shots"]
            prompts = self._load_artifact(assets, f"prompts/{stem}_prompts.json")["prompts"]
            pmap = {p["shot_id"]: p for p in prompts}
            refs = assets.reference_images(pcfg)
            bible = assets.load_json("style_bible.json", {})
            characters = assets.load_json("plan.json", {}).get("characters", [])
            max_rounds = int(rt.get("consistency_max_regenerations", 1))
            mode = vcfg.get("continuity_mode", "parallel")
            rounds = 0
            while True:
                results, shot_frames = {}, []
                for sh in shots:
                    sid = sh["shot_id"]
                    r = self.tasks.result_of(
                        TaskManager.make_key(project, "shot_video", idx, sid))
                    if not r:
                        raise RuntimeError(f"镜头 {sid} 尚未生成成功，无法做一致性自测")
                    results[sid] = r
                    mid = self.analyzer.extract_qc_frames(
                        r["clip"], assets.path("frames"), f"{stem}_shot{sid:02d}_cons")[1]
                    shot_frames.append({"shot_id": sid, "frame": str(mid),
                                        "prompt": r["prompt"]})
                verdict = self.agents["qc"].review_consistency(
                    shot_frames, refs, bible, characters, self._lang(assets))
                verdict["rounds"] = rounds + 1
                assets.save_json(f"storyboards/{stem}_consistency.json", verdict)
                bad = [s for s in verdict.get("shots", [])
                       if not s.get("consistent", True)]
                if not bad:
                    return verdict
                if rounds >= max_rounds:
                    log.warning("EP%02d 一致性自测仍有问题镜头 %s，已达重生成轮数上限",
                                idx, [s["shot_id"] for s in bad])
                    return verdict
                issues_map = {s["shot_id"]: s.get("issues", []) +
                              [s.get("fix_suggestion", "")] for s in bad}
                bad_ids = set(issues_map)
                log.info("EP%02d 一致性自测不合格镜头 %s，定向重生成 (第%d轮)",
                         idx, sorted(bad_ids), rounds + 1)

                kf_revised = {"any": False}

                def regen(sh):
                    sid = sh["shot_id"]
                    new_prompt = self.agents["prompt"].revise(
                        results[sid]["prompt"], issues_map[sid], bible)
                    key = TaskManager.make_key(project, "shot_video", idx, sid)
                    self.tasks.reopen(key, {"prompt": new_prompt,
                                            "task_ids": {}, "attempt": 0,
                                            "decisions": {}})
                    # 外观漂移可能源自关键帧本身: generate 策略的关键帧一并修订重绘
                    prec = pmap[sid]
                    if sh.get("first_frame_strategy") == "generate" and \
                            rt.get("keyframe_qc", True):
                        prec["keyframe_prompt"] = self.agents["prompt"].revise(
                            prec.get("keyframe_prompt") or prec["prompt"],
                            issues_map[sid], bible)
                        kf_revised["any"] = True
                        self.tasks.reopen(
                            TaskManager.make_key(project, "keyframe", idx, sid))
                    prev_tail = None
                    if mode == "chain":
                        pos = next(i for i, x in enumerate(shots)
                                   if x["shot_id"] == sid)
                        if pos > 0:
                            prev_r = results[shots[pos - 1]["shot_id"]]
                            prev_tail = self.analyzer.extract_tail_frame(
                                prev_r["clip"], assets.path(
                                    "frames", f"{stem}_shot{sid:02d}_retake_tail.png"))
                    first_frame = self._shot_keyframe(assets, project, idx, sh,
                                                      prec, vcfg, refs, prev_tail)
                    return self._shot_video(assets, project, idx, sh, prec,
                                            first_frame, vcfg, context_images=refs[:1],
                                            escalation=1)

                bad_shots = [sh for sh in shots if sh["shot_id"] in bad_ids]
                if mode == "chain":
                    for sh in bad_shots:
                        # 串行: 用重生成后的新结果更新 results，后续镜头取到新尾帧
                        results[sh["shot_id"]] = regen(sh)
                else:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futures = [pool.submit(regen, sh) for sh in bad_shots]
                        for fut in as_completed(futures):
                            fut.result()
                # 提示词文件统一落盘一次(避免并发 regen 竞态写坏 JSON)
                if kf_revised["any"]:
                    assets.save_json(f"prompts/{stem}_prompts.json",
                                     {"episode": idx, "prompts": prompts})
                # 成片素材已变化 -> 重开剪辑与报告任务，后续阶段自动重新执行
                self.tasks.reopen(TaskManager.make_key(project, "edit", idx))
                self.tasks.reopen(TaskManager.make_key(project, "report"))
                rounds += 1
        return self._run_task(project, "consistency", fn, episode=idx)

    # ---------- 后期 ----------
    def _stage_subtitles(self, assets, pcfg, project, idx):
        stem = assets.ep_stem(idx)

        def fn():
            cont = self._load_artifact(assets, f"storyboards/{stem}_continuity.json")
            prompts = self._load_artifact(assets, f"prompts/{stem}_prompts.json")["prompts"]
            entries = self.subtitles.build_entries(cont["revised_shots"], prompts)
            src_lang = pcfg.get("language", "zh")
            langs = self.settings.get("subtitle", {}).get("languages", [src_lang])
            srts = {}
            plan = assets.load_json("plan.json", {})
            for lang in langs:
                localized = self.subtitles.localize(entries, lang,
                                                    context=plan.get("logline", ""),
                                                    source_lang=src_lang)
                p = self.subtitles.write_srt(localized,
                                             assets.path("subtitles", f"{stem}_{lang}.srt"))
                srts[lang] = str(p)
            return {"srts": srts, "entries": len(entries)}
        return self._run_task(project, "subtitles", fn, episode=idx)

    def _stage_edit(self, assets, pcfg, vcfg, project, idx):
        stem = assets.ep_stem(idx)

        def fn():
            shot_results = []
            cont = self._load_artifact(assets, f"storyboards/{stem}_continuity.json")
            for sh in cont["revised_shots"]:
                r = self.tasks.result_of(
                    TaskManager.make_key(project, "shot_video", idx, sh["shot_id"]))
                if not r:
                    raise RuntimeError(f"镜头 {sh['shot_id']} 尚未生成成功，无法剪辑")
                shot_results.append(r)
            shot_results.sort(key=lambda r: r["shot_id"])
            clips = [Path(r["clip"]) for r in shot_results]
            srt = None
            if self.settings.get("subtitle", {}).get("burn_in", True):
                sub_res = self.tasks.result_of(
                    TaskManager.make_key(project, "subtitles", idx))
                if sub_res and sub_res.get("srts"):
                    srt = Path(next(iter(sub_res["srts"].values())))
            bgm = self.settings.get("audio", {}).get("bgm_file")
            if bgm and not Path(bgm).is_absolute():
                bgm = assets.path(bgm)
            out = assets.path("outputs", f"{stem}_final.mp4")
            self.editor.assemble(
                clips, out, resolution=vcfg.get("resolution", "1080p"),
                ratio=vcfg.get("ratio", "16:9"), fps=int(vcfg.get("fps", 24)),
                srt_path=srt, bgm=Path(bgm) if bgm else None,
                bgm_volume=float(self.settings.get("audio", {}).get("bgm_volume", 0.25)),
                font_size=int(self.settings.get("subtitle", {}).get("font_size", 22)),
                upscale=vcfg.get("upscale"))
            duration = probe_duration(out, self.settings)
            assets.add_output({"episode": idx, "final": str(out),
                               "duration": round(duration, 2),
                               "clips": [str(c) for c in clips]})
            return {"final": str(out), "duration": round(duration, 2)}
        return self._run_task(project, "edit", fn, episode=idx)

    def _stage_marketing(self, assets, pcfg, project, idx, ep_plan):
        stem = assets.ep_stem(idx)

        def fn():
            plan = assets.load_json("plan.json", {})
            result = self.agents["marketing"].package(
                plan.get("title", assets.name), ep_plan.get("synopsis", ""), idx,
                pcfg.get("platforms", ["douyin", "bilibili", "youtube"]),
                pcfg.get("language", "zh"))
            assets.save_json(f"outputs/{stem}_marketing.json", result)
            return result
        return self._run_task(project, "marketing", fn, episode=idx)

    def _stage_report(self, assets, project):
        def fn():
            return write_report(assets, self.tasks, self.costs, project)
        return self._run_task(project, "report", fn)

    # ---------- 主入口 ----------
    def run_project(self, name: str, only: list[str] | None = None,
                    episodes_filter: list[int] | None = None,
                    workers: int | None = None) -> dict:
        assets = AssetManager(name, self.settings)
        pcfg = assets.load_config()

        # 项目级配置覆盖(video/subtitle/audio/runtime): 原地更新同一 dict 对象，
        # 所有持有该引用的组件(editor/analyzer/subtitles/costs)即时生效
        self.settings.clear()
        self.settings.update(copy.deepcopy(self._base_settings))
        for group in ("video", "subtitle", "audio", "runtime"):
            if isinstance(pcfg.get(group), dict):
                deep_merge(self.settings.setdefault(group, {}), pcfg[group])
        # 项目级 model_routing 覆盖生效(可能改变视频客户端与路由开关)
        self.router.reconfigure(self.settings)
        self._setup_video_client()

        # 配置变更检测: project.yaml(单文件 brief)被修改 -> 清空旧缓存全部重新生成;
        # 未修改 -> 正常断点续跑
        cfg_hash = hashlib.sha256(
            json.dumps(pcfg, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        hash_file = assets.path(".run_hash")
        if hash_file.exists() and hash_file.read_text(encoding="utf-8").strip() != cfg_hash:
            log.warning("项目配置已变更: 清空旧任务与成本记录，全部重新生成")
            self.tasks.delete_project(name)
        hash_file.write_text(cfg_hash, encoding="utf-8")

        vcfg = dict(self.settings.get("video", {}), **(pcfg.get("video") or {}))
        workers = max(1, workers or int(self.settings.get("runtime", {}).get("max_workers", 3)))
        only = set(only) if only else None
        self.costs.set_project(name)
        self.tasks.reset_failed(name)

        def enabled(stage):
            return only is None or stage in only

        log.info("=== 项目 %s 开始 (mode=%s, workers=%d) ===",
                 name, "mock" if self.mock else "real", workers)

        if enabled("refs"):
            self._stage_refs(assets, pcfg, name)
        if enabled("plan"):
            self._stage_plan(assets, pcfg, name)

        plan = assets.load_json("plan.json")
        if plan is None:
            if only and not enabled("report"):
                raise RuntimeError("缺少 plan.json，请先运行 plan 阶段 (去掉 --only 限制)")
            plan = {"episodes": []}
        episodes = plan.get("episodes", [])
        if episodes_filter:
            episodes = [e for e in episodes if e["index"] in episodes_filter]
        refs = assets.reference_images(pcfg)

        for ep_plan in episodes:
            idx = ep_plan["index"]
            log.info("--- EP%02d %s ---", idx, ep_plan.get("title", ""))
            if enabled("script"):
                self._stage_script(assets, pcfg, name, ep_plan)
            if enabled("board"):
                self._stage_board(assets, pcfg, vcfg, name, idx)
            if enabled("continuity"):
                self._stage_continuity(assets, pcfg, vcfg, name, idx, bool(refs))
            if enabled("prompts"):
                self._stage_prompts(assets, pcfg, vcfg, name, idx)
            if enabled("shots"):
                self._stage_shots(assets, pcfg, vcfg, name, idx, workers)
            if enabled("consistency"):
                self._stage_consistency(assets, pcfg, vcfg, name, idx, workers)
            if enabled("subtitles"):
                self._stage_subtitles(assets, pcfg, name, idx)
            if enabled("edit"):
                self._stage_edit(assets, pcfg, vcfg, name, idx)
            if enabled("marketing"):
                self._stage_marketing(assets, pcfg, name, idx, ep_plan)

        report = None
        if enabled("report"):
            # 从任务库还原本项目路由决策: 批量隔离 + 断点续跑也能完整统计
            decisions = self.tasks.route_decisions_of(name) if self.routing_active else {}
            if decisions:
                by_model: dict[str, int] = {}
                routed = baseline = 0.0
                fixed_model = (self.seedance_cfg.get("default_model")
                               or self.seedance_cfg["models"]["pro"])
                fixed_res = vcfg.get("gen_resolution") or vcfg.get("resolution", "1080p")
                for d in decisions.values():
                    by_model[d["model"]] = by_model.get(d["model"], 0) + 1
                    routed += float(d["cost_rmb"])
                    baseline += self.costs.estimate_video_cost(
                        {"resolution": fixed_res, "ratio": d["ratio"],
                         "duration": d["duration"]}, fixed_model, int(vcfg.get("fps", 24)))
                assets.save_json("outputs/route_decisions.json", {
                    "enabled": True, "mode": self.router.cfg.get("mode"),
                    "catalog_source": self.router.source,
                    "catalog_at": self.router.catalog.get("fetched_at", 0),
                    "usd_to_rmb": self.router.usd_to_rmb,
                    "shots": len(decisions), "by_model": by_model,
                    "routed_cost_rmb": round(routed, 2),
                    "fixed_baseline_rmb": round(baseline, 2),
                    "saved_rmb": round(max(0.0, baseline - routed), 2),
                    "decisions": decisions,
                })
            report = self._stage_report(assets, name)
        log.info("=== 项目 %s 完成 ===", name)
        return report or {"project": name, "status": "stages-done"}