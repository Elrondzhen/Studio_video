# AI Studio 🎬

> 批量 AI 短片生成工作流：输入**参考图片 + 故事脚本**，自动产出**成片 + 多平台发布物料**。
>
> 双模型分工 —— **Qwen 负责全部 LLM 任务，Seedance 只负责视频生成。**

## ✨ 特性

- 📝 **全链路自动化** — 剧集规划 → 剧本 → 分镜 → 提示词 → 关键帧 → 视频生成 → 字幕 → 剪辑 → 营销物料
- 🔁 **批量生产** — 一次生成 N 集连载短片，支持多项目批量运行
- 🎯 **三道视觉自测** — 关键帧 vs 参考图 / 视频质量 / 跨镜头人物一致性，不合格自动修订重生成
- 🧩 **两种连续性模式** — `parallel` 并发快产 / `chain` 上一镜尾帧接下一镜首帧
- ⏯️ **断点续跑** — SQLite 任务持久化，Seedance 任务 ID 落库，中断重跑不重复计费
- 💰 **成本管控** — 人民币成本追踪 + 单项目预算熔断
- 🛰️ **动态模型路由（可选）** — 实时拉取 Modelflare 视频 API 价格，在画幅/分辨率/参考图能力约束下自动选性价比最高的模型；固定链路原样保留
- 🌏 **多语言字幕** + 抖音 / B站 / YouTube 发布物料
- 🧪 **离线 mock 模式** — 无需 API key 跑通全流程

## 🔄 工作流

```
参考图 + 故事脚本
   │  Qwen: 风格圣经 → 剧集规划 → 剧本 → 分镜 → 连续性 → 提示词
   ▼
每集镜头级生成 (并发)
   ├─ 关键帧文生图 ── 自测① vs 参考图 ── 不合格→重绘
   ├─ Seedance 视频 ── 自测② 抽帧 QC ── 不合格→重生成
   └─ 全集完成后 ──── 自测③ 跨镜头一致性 ── 不合格镜头→定向重生成
   │  字幕 → ffmpeg 拼接/烧录/BGM → 营销物料
   ▼
成片 (4K/3:4 可配) + 成本报告
```

模块职责、输入/输出路径与文件格式详解见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

## 📋 环境要求

| 依赖 | 说明 |
|---|---|
| Python ≥ 3.10 | 依赖仅 `requests` + `PyYAML` |
| FFmpeg / FFprobe | 需在 PATH 中，或在 `config/settings.yaml` 指定绝对路径 |
| 阿里云百炼 API Key | Qwen 文本/视觉 + wan 文生图，[申请地址](https://bailian.console.aliyun.com) |
| 火山方舟 API Key | Seedance 视频生成，[申请地址](https://console.volcengine.com/ark) |
| Modelflare API Key（可选） | 仅在开启动态模型路由时需要，[申请地址](https://modelflare.dev) |

## 🚀 安装

```bash
git clone https://github.com/Elrondzhen/Studio_video.git
cd Studio_video
pip install -r requirements.txt
ffmpeg -version   # 验证 ffmpeg 可用
```

## ⚙️ 配置

### API Key

```powershell
# Windows PowerShell
$env:DASHSCOPE_API_KEY = "sk-..."   # 阿里云百炼
$env:ARK_API_KEY       = "..."      # 火山方舟
$env:MODELFLARE_API_KEY = "..."     # 可选: 动态模型路由
```

```bash
# Linux / macOS
export DASHSCOPE_API_KEY="sk-..."
export ARK_API_KEY="..."
export MODELFLARE_API_KEY="..."     # 可选: 动态模型路由
```

### 模型

| 配置文件 | 关键项 | 默认值 |
|---|---|---|
| `config/qwen.yaml` | `models.text` / `models.vision` / `models.image` | `qwen-max-latest` / `qwen-vl-max-latest` / `wan2.2-t2i-flash` |
| `config/seedance.yaml` | `default_model` | ⚠️ `doubao-seedance-2-6` 为占位，**请替换为方舟控制台的确切模型版本 ID 或接入点 ID** |
| `config/settings.yaml` | 并发 / 预算 / 自测开关 / 价格表 / 字幕 / BGM | 见文件内注释 |

## 🏁 快速开始

### 1. 离线试跑（不花一分钱）

```bash
python main.py run the_last_signal --mock
```

Mock 模式用预设 JSON + ffmpeg 占位视频走完整条流水线，产物在 `projects/the_last_signal/outputs/`。

### 2. 生成你的第一个视频

```bash
# 复制单文件模板，改名编辑（故事、参考图、集数、规格全在这一个文件里）
cp templates/project.yaml my_story.yaml

# 编辑 my_story.yaml 后运行
python main.py run my_story.yaml --mock   # 先离线验证
python main.py run my_story.yaml          # 真实生成
```

## 📖 使用

### 单文件复用（推荐）

做新视频**只需编辑一个 YAML 文件**：

- 故事支持内联 `script: |`，参考图/脚本/BGM 相对路径基于该文件所在目录解析，文件放哪都行
- **修改文件后重跑 = 自动清空旧缓存重新生成**；未修改重跑 = 断点续跑
- `video` / `subtitle` / `audio` / `runtime` 组可按项目覆盖全局配置，省略则用默认

### 命令参考

| 命令 | 说明 |
|---|---|
| `python main.py run <项目名或brief.yaml>` | 运行工作流（自动断点续跑） |
| `python main.py init <项目名> --script 脚本.txt --images a.png b.png --episodes 3` | 传统方式建项目 |
| `python main.py init --brief my_story.yaml` | 从单文件建项目（不运行） |
| `python main.py batch <项目1> <项目2>` / `batch --all` | 批量运行多项目 |
| `python main.py status <项目名>` | 任务状态 + 失败原因 + 累计成本 |
| `python main.py report <项目名>` | 生成/查看项目报告 |
| `python main.py pricing [--refresh] [--mode balanced]` | 实时拉取视频 API 价格并推荐最优模型 |
| `python main.py list` | 列出所有项目 |

常用参数：`--mock` 离线模式 · `--only shots,edit` 只跑指定阶段 · `--episodes 1,3` 只跑指定集 · `--workers 4` 镜头并发数

阶段名：`refs` `plan` `script` `board` `continuity` `prompts` `shots` `consistency` `subtitles` `edit` `marketing` `report`

## 🎯 质量自测

三道闭环均由 qwen-vl 视觉审查，开关与次数在 `config/settings.yaml` 的 `runtime` 组：

| 自测 | 时机 | 检查内容 | 不合格处理 |
|---|---|---|---|
| ① 关键帧 | 视频生成**前** | 人物外观 vs 参考图、画风、畸变、构图 | 修订提示词重绘（默认 ≤2 次），在图片层拦截坏首帧 |
| ② 视频质量 | 每条视频生成后 | 抽首/中/尾帧对照提示词 + 参考图上下文 | 修订提示词重生成（默认 ≤1 次） |
| ③ 跨镜头一致性 | 每集全部镜头完成后 | 人物外观漂移、道具矛盾、色调统一性 | 不合格镜头定向重生成 + 自动重新剪辑（默认 ≤1 轮） |

## 💰 成本与预算

- 计价：文本按千 token、图片按张、视频按 `宽×高×fps×时长/1024` token；Seedance 2.6 美元价经汇率换算为人民币
- **生成/输出分辨率分离**（省钱关键）：`video.gen_resolution` 决定生成与计费，`video.resolution` 决定成片规格，ffmpeg lanczos 放大补足：

| 策略 | 配置 | 单条 5s 成本 |
|---|---|---|
| 草稿试错 | `gen_resolution: 480p` | ≈¥1.3 |
| **推荐：1080p 生成 + 4K 输出** | `gen_resolution: 1080p, resolution: 4k` | **≈¥6.6（省 75%）** |
| 原生 4K | `gen_resolution: 4k` | ≈¥26.3 |

- 想要真细节提升而非插值放大：`video.upscale.method: command` 接外部 AI 超分（Real-ESRGAN / Topaz 等，命令模板 `{input}`/`{output}` 逐镜头处理）
- 预算熔断：提交前原子"检查+预占"，超限停止生成（退出码 2），调高预算后重跑即续传；默认单项目预算 ¥500
- ⚠️ `settings.yaml` 价格表为估算值，请按官网最新价格校准

## 🛰️ 动态模型路由（可选）

实时读取 [Modelflare 视频价格页](https://modelflare.dev/zh/pricing?view=media&type=video) 内嵌的 API 价格数据（85 个视频模型、按秒/按 token、输入视频优惠档、汇率），在**画幅、分辨率、时长、参考图数量**等能力约束下，为每个镜头挑选性价比最高的模型。

```yaml
# config/settings.yaml -> runtime.model_routing（或写进单文件 brief 的 runtime 里）
runtime:
  model_routing:
    enabled: true            # false=完全沿用原固定链路(Qwen + Seedance 直连)
    mode: balanced           # cost=最低价 / balanced=性价比最高 / quality=质量优先
    api_key_env: MODELFLARE_API_KEY
    refresh_hours: 6         # 实时价格缓存 TTL，过期自动重拉；断网回退缓存→静态快照
    tier_floor: 0.70         # 质量下限，默认排除 fast/mini/lite
    allow_resolution_fallback: true  # 生成分辨率不支持时选更省钱的相邻档+lanczos放大
    attach_references: true  # 附带参考图作 reference_image（不加价，提升一致性）
    max_price_rmb: null      # 可选单条上限
    exclude_models: []       # 可选黑名单 / prefer_vendors / only_models
    fallback_to_fixed: true  # 无 key 或无候选时自动回退固定 Seedance 链路
```

- **固定链路不变**：`enabled: false`（默认）或未设 `MODELFLARE_API_KEY` 时，走原有 Qwen + Seedance 直连流程
- **输入与输出双重优化**：计价同时考虑输入视频折扣档、参考图复用、输出分辨率/时长；QC 或一致性不合格时自动升档换更可靠模型
- **可观测**：`python main.py pricing --refresh` 查看实时价格与最优模型；`outputs/route_decisions.json` 与 `report.md` 记录逐镜头路由及相对固定链路的节省额

## 📂 目录结构

```
studio/
├── main.py                 # CLI 入口
├── config/                 # qwen.yaml / seedance.yaml / settings.yaml / pricing_snapshot.json
├── agents/                 # 8 个 Qwen 智能体（策划/编剧/分镜/提示词/连续性/本地化/QC/营销）
├── providers/              # qwen_client / seedance_client / router_client（各含 Mock 实现）
├── pipeline/               # 工作流编排 / 动态路由 / SQLite 任务 / 资产 / ffmpeg 剪辑 / 成本
├── media/                  # 关键帧生成 / 视频抽帧 / 字幕处理
├── templates/project.yaml  # ⭐ 单文件项目模板（复用时只改这个文件的副本）
├── projects/               # 每个项目一个目录（输入 + 全部产物）
├── database/tasks.db       # 任务状态 + 用量流水（gitignore）
├── tests/                  # 离线测试（mock，无需 API key）
└── docs/ARCHITECTURE.md    # 架构与输入输出详解
```

项目产物结构（`projects/<name>/`）：`input/` 输入 → `scripts/` `storyboards/` `prompts/` 中间产物 → `keyframes/` `clips/` 素材 → `subtitles/` 字幕 → **`outputs/` 成片 + 营销物料 + 报告**。

## 🧪 测试

全部离线运行（mock 模式，无需 API key，需要 ffmpeg）：

```bash
python tests/smoke_test.py   # 冒烟: parallel/chain 双模式 + 断点续跑 + 自测闭环
python tests/edge_test.py    # 边界: 非法LLM输出/缺产物/覆盖保护/报告刷新/并发竞态/故障注入
python tests/brief_test.py   # 单文件: brief建项目/改文件清缓存/续跑零成本
python tests/upscale_test.py # 成本: 生成/输出分辨率分离计费 + 超分钩子 + 失败处理
python tests/router_test.py  # 路由: 实时价格/缓存回退/双计费/策略/端到端+API结构
```

## ⚠️ 已知限制

- 示例项目参考图为纯色占位图，真实使用前请替换
- Seedance 2.6 的确切模型 ID 需从方舟控制台获取后填入配置（开启动态路由后由 Modelflare 模型 ID 接管）
- 动态路由价格为 Modelflare 聚合价，随供应商调整实时变化；质量档位为启发式估计，可用 `only_models` / `tier_floor` 收敛
- Seedance 1.0 系列无声（成片补静音轨，可配 BGM）；支持音频的版本会保留原声
- 同一项目请勿在两个进程同时运行（无跨进程锁，会重复计费）
- `chain` 模式一致性重生成只修复被标记镜头，其后镜头衔接如有问题可 `--only shots,consistency,edit` 重跑
- 字幕烧录依赖 ffmpeg 的 libass（常见发行版自带）

## 📚 文档

- [架构与输入输出详解](docs/ARCHITECTURE.md) — 逐模块用途、全部输入/输出路径、JSON 格式、数据库表结构、数据流示例
