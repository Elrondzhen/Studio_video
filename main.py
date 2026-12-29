"""ai-horror-studio CLI —— 批量 AI 视频生成工作流

用法:
  # 单文件复用(推荐): 复制 templates/project.yaml 改名编辑，直接运行
  python main.py run my_story.yaml [--mock]

  # 传统方式
  python main.py init <项目名> --idea "创意" [--script 脚本.txt] [--images a.png b.png]
                    [--episodes 3] [--ratio 16:9] [--resolution 1080p]
  python main.py init --brief my_story.yaml      # 只建项目不运行
  python main.py run <项目名> [--mock] [--only shots,edit] [--episodes 1,2] [--workers 3]
  python main.py batch <项目1> <项目2> ... | --all [--mock]
  python main.py status <项目名>
  python main.py report <项目名>
  python main.py pricing [--refresh] [--mode balanced]   # 实时价格与最优模型推荐
  python main.py list
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pipeline.asset_manager import AssetManager
from pipeline.cost_tracker import BudgetExceeded, CostTracker
from pipeline.model_router import PricingCatalog
from pipeline.task_manager import TaskManager
from pipeline.workflow import STAGES, Workflow, write_report
from utils import ROOT, load_configs, load_yaml, setup_logging


def _load_brief(path: Path, cfgs) -> tuple[str, AssetManager]:
    """单文件 brief -> 项目。相对路径(script_file/reference_images/bgm)基于 brief 所在目录解析"""
    brief = load_yaml(path)
    if not isinstance(brief, dict):
        raise SystemExit(f"brief 文件不是合法 YAML 映射: {path}")
    name = str(brief.get("name") or path.stem)
    base = path.resolve().parent

    def _abs(v):
        return v if Path(v).is_absolute() else str(base / v)

    if brief.get("script_file"):
        brief["script_file"] = _abs(brief["script_file"])
    if brief.get("reference_images"):
        brief["reference_images"] = [_abs(r) for r in brief["reference_images"]]
    if isinstance(brief.get("audio"), dict) and brief["audio"].get("bgm_file"):
        brief["audio"]["bgm_file"] = _abs(brief["audio"]["bgm_file"])
    brief["name"] = name
    assets = AssetManager(name, cfgs["settings"])
    assets.save_config(brief)
    return name, assets


def _db_and_costs(cfgs):
    db = Path(cfgs["settings"]["app"]["database"])
    if not db.is_absolute():
        db = ROOT / db
    tasks = TaskManager(db)
    return tasks, CostTracker(cfgs["settings"], tasks)


def cmd_init(args, cfgs):
    if args.brief:
        name, assets = _load_brief(Path(args.brief), cfgs)
        print(f"从 brief 创建项目: {name} ({assets.dir})")
        print(f"运行: python main.py run {name} --mock")
        return 0
    if not args.name:
        raise SystemExit("需要项目名，或用 --brief 指定单文件配置")
    assets = AssetManager(args.name, cfgs["settings"])
    if assets.config_path().exists() and not args.force:
        raise SystemExit(
            f"项目 {args.name} 已存在 ({assets.config_path()})。\n"
            "直接编辑 project.yaml 修改配置，或加 --force 覆盖(已有产物与任务记录保留)。")
    copied = assets.copy_inputs(args.script, args.images or [])
    settings_video = cfgs["settings"].get("video", {})
    pcfg = {
        "name": args.name,
        "idea": args.idea or "",
        "script_file": copied["script_file"],
        "reference_images": copied["reference_images"] or ["input/ref_*.png"],
        "episodes": args.episodes,
        "language": args.language,
        "platforms": [p.strip() for p in args.platforms.split(",") if p.strip()],
        "video": {
            "ratio": args.ratio or settings_video.get("ratio", "16:9"),
            "resolution": args.resolution or settings_video.get("resolution", "1080p"),
            "shot_duration": args.shot_duration or settings_video.get("shot_duration", 5),
            "continuity_mode": args.continuity or settings_video.get("continuity_mode", "parallel"),
        },
    }
    assets.save_config(pcfg)
    print(f"项目已创建: {assets.dir}")
    print(f"  配置: {assets.config_path()}")
    print(f"  参考图: {len(copied['reference_images'])} 张 (可继续放入 input/ 目录)")
    print(f"下一步: python main.py run {args.name} --mock   # 离线联调")
    print(f"        python main.py run {args.name}          # 真实生成(需 API key)")
    return 0


def _parse_only(only: str | None):
    if not only:
        return None
    stages = [s.strip() for s in only.split(",") if s.strip()]
    bad = [s for s in stages if s not in STAGES]
    if bad:
        raise SystemExit(f"未知阶段: {bad}，可选: {STAGES}")
    return stages


def _parse_episodes(episodes: str | None):
    if not episodes:
        return None
    return [int(x) for x in episodes.split(",") if x.strip()]


def cmd_run(args, cfgs):
    # 支持两种目标: 项目名 或 单文件 brief YAML(自动建项目后运行)
    target = Path(args.name)
    if target.suffix.lower() in (".yaml", ".yml") and target.exists():
        name, assets = _load_brief(target, cfgs)
        print(f"brief -> 项目 {name} ({assets.dir})")
    else:
        name = args.name
    wf = Workflow(cfgs, mock=args.mock)
    try:
        report = wf.run_project(name, only=_parse_only(args.only),
                                episodes_filter=_parse_episodes(args.episodes),
                                workers=args.workers)
    except BudgetExceeded as e:
        print(f"\n[预算熔断] {e}", file=sys.stderr)
        return 2
    cost = report.get("cost")
    if cost:
        print(f"\n完成: {name} | 成本 ¥{cost['total_rmb']:.2f} | "
              f"视频 {cost['video_seconds']}s | 调用 {cost['calls']} 次")
    for o in report.get("outputs", []):
        print(f"  成片 EP{o['episode']}: {o['final']} ({o['duration']}s)")
    return 0


def cmd_batch(args, cfgs):
    if args.all:
        projects_dir = Path(cfgs["settings"]["app"]["projects_dir"])
        if not projects_dir.is_absolute():
            projects_dir = ROOT / projects_dir
        names = sorted(p.name for p in projects_dir.iterdir()
                       if (p / "project.yaml").exists()
                       and not p.name.startswith(("_", ".")))
    else:
        names = args.projects
    if not names:
        raise SystemExit("没有可运行的项目。用 init 创建，或检查 projects/ 目录")
    wf = Workflow(cfgs, mock=args.mock)
    failed = []
    for name in names:
        print(f"\n######## 批量项目: {name} ########")
        try:
            wf.run_project(name, workers=args.workers)
        except BudgetExceeded as e:
            print(f"[预算熔断] {e}", file=sys.stderr)
            failed.append(name)
            break  # 预算熔断停止整个批次
        except Exception as e:
            print(f"[失败] {name}: {e}", file=sys.stderr)
            failed.append(name)
    print(f"\n批量完成: {len(names) - len(failed)}/{len(names)} 成功")
    return 1 if failed else 0


def cmd_status(args, cfgs):
    tasks, costs = _db_and_costs(cfgs)
    summary = tasks.summary(args.name)
    if not summary:
        print(f"项目 {args.name} 暂无任务记录")
        return 0
    print(f"项目: {args.name}")
    print(f"{'阶段':<14}{'状态':<10}数量")
    for r in summary:
        print(f"{r['stage']:<14}{r['status']:<10}{r['n']}")
    failed = tasks.failed_tasks(args.name)
    if failed:
        print("\n失败任务:")
        for f in failed:
            print(f"  {f['key']}: {f['error']}")
    print(f"\n累计成本: ¥{tasks.total_cost(args.name):.4f}")
    return 0


def cmd_report(args, cfgs):
    tasks, costs = _db_and_costs(cfgs)
    assets = AssetManager(args.name, cfgs["settings"])
    report = write_report(assets, tasks, costs, args.name)
    print(assets.path("outputs", "report.md").read_text(encoding="utf-8"))
    return 0


def cmd_pricing(args, cfgs):
    """实时读取 Modelflare 视频价格并展示当前规格下的最优模型"""
    cat = PricingCatalog(cfgs["settings"])
    if args.refresh:
        cat.load(force=True)
    cat.cfg["mode"] = args.mode or cat.cfg.get("mode", "balanced")
    v = cfgs["settings"].get("video", {})
    ratio = args.ratio or v.get("ratio", "3:4")
    res = args.resolution or v.get("gen_resolution") or v.get("resolution", "1080p")
    dur = args.duration or int(v.get("shot_duration", 5))
    print(f"价格来源: {cat.source} | 视频模型 {len(cat.catalog.get('models', []))} 个 | "
          f"汇率 {cat.usd_to_rmb} | 缓存 {cat.cache_path}")
    print(f"规格: {ratio} / 生成{res} / {dur}s / 策略 {cat.cfg['mode']}\n")
    best = cat.select(ratio=ratio, resolution=res, duration=dur,
                      has_first_frame=True, n_references=1)
    if not best:
        print("无满足约束的模型，请检查 model_routing 过滤条件")
        return 1
    print(f"最优: {best.model} ({best.vendor}) 生成{best.resolution} "
          f"¥{best.cost_rmb:.2f}/条 | 档位{best.tier} | {best.reason}")
    print("备选:")
    for a in best.alternatives:
        print(f"  {a['model']:<30} ¥{a['cost_rmb']:.2f} 档位{a['tier']}")
    return 0


def cmd_list(args, cfgs):
    projects_dir = Path(cfgs["settings"]["app"]["projects_dir"])
    if not projects_dir.is_absolute():
        projects_dir = ROOT / projects_dir
    if not projects_dir.exists():
        print("(无项目)")
        return 0
    tasks, _ = _db_and_costs(cfgs)
    for p in sorted(projects_dir.iterdir()):
        if (p / "project.yaml").exists() and not p.name.startswith(("_", ".")):
            cost = tasks.total_cost(p.name)
            print(f"{p.name:<24} 已花费 ¥{cost:.2f}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ai-horror-studio", description="批量 AI 视频生成工作流 (Qwen + Seedance)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="创建项目")
    p.add_argument("name", nargs="?", help="项目名(--brief 时可省略)")
    p.add_argument("--brief", help="从单文件 brief YAML 创建项目(模板: templates/project.yaml)")
    p.add_argument("--idea", help="创意/故事梗概文本")
    p.add_argument("--script", help="故事脚本文件路径(拷入项目 input/)")
    p.add_argument("--images", nargs="*", help="参考图片路径(可多张)")
    p.add_argument("--episodes", type=int, default=1, help="批量集数(默认1)")
    p.add_argument("--language", default="zh")
    p.add_argument("--platforms", default="douyin,bilibili,youtube")
    p.add_argument("--ratio", choices=["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"])
    p.add_argument("--resolution", choices=["480p", "720p", "1080p", "2k", "4k"])
    p.add_argument("--shot-duration", type=int, choices=[5, 10])
    p.add_argument("--continuity", choices=["parallel", "chain"])
    p.add_argument("--force", action="store_true", help="覆盖已存在项目的配置")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("run", help="运行项目工作流(自动断点续跑)")
    p.add_argument("name", help="项目名 或 单文件 brief YAML 路径(自动建项目)")
    p.add_argument("--mock", action="store_true", help="离线联调，不调用付费 API")
    p.add_argument("--only", help=f"只运行指定阶段(逗号分隔): {','.join(STAGES)}")
    p.add_argument("--episodes", help="只运行指定集(逗号分隔, 如 1,3)")
    p.add_argument("--workers", type=int, help="镜头并发数(覆盖 settings)")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("batch", help="批量运行多个项目")
    p.add_argument("projects", nargs="*")
    p.add_argument("--all", action="store_true", help="运行 projects/ 下全部项目")
    p.add_argument("--mock", action="store_true")
    p.add_argument("--workers", type=int)
    p.set_defaults(fn=cmd_batch)

    p = sub.add_parser("status", help="查看任务状态与成本")
    p.add_argument("name")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("report", help="生成/查看项目报告")
    p.add_argument("name")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("pricing", help="实时读取视频 API 价格并推荐最优模型")
    p.add_argument("--refresh", action="store_true", help="强制拉取实时价格(忽略缓存)")
    p.add_argument("--mode", choices=["cost", "balanced", "quality"], default=None,
                   help="性价比策略(默认取 config/settings.yaml)")
    p.add_argument("--ratio", default=None)
    p.add_argument("--resolution", default=None)
    p.add_argument("--duration", type=int, default=None)
    p.set_defaults(fn=cmd_pricing)

    p = sub.add_parser("list", help="列出所有项目")
    p.set_defaults(fn=cmd_list)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfgs = load_configs()
    setup_logging(cfgs["settings"]["app"].get("log_level", "INFO"))
    try:
        return args.fn(args, cfgs)
    except KeyboardInterrupt:
        print("\n已中断。重跑同一命令即可从断点继续。", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"\n[错误] {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())