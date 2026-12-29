# ai-horror-studio

批量 AI 视频生成工作流。**双模型分工：Qwen 负责全部 LLM 任务，Seedance 只负责视频生成。**

输入参考图片 + 故事脚本/创意，自动完成：剧集规划 → 剧本 → 分镜 → 连续性检查 →
提示词工程 → 关键帧文生图 → Seedance 视频生成 → 视觉 QC（不通过自动修订重生成）→
多语言字幕 → ffmpeg 剪辑成片 → 各平台营销物料 → 成本报告。

📖 **详细的模块用途、全部输入/输出路径与格式说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。**

## 架构

```
参考图 ──qwen-vl──> 风格圣经 ─┐
故事脚本 ────────────────────┴─qwen─> 剧集计划(批量N集)
                                     │ 每集:
                                     ├─ 剧本 → 分镜 → 连续性修订 → Seedance提示词
                                     ├─ 关键帧(wan2.2文生图/参考图/上一镜尾帧)
                                     │    └─ 自测1: vs参考图(qwen-vl) 不合格→重绘
                                     ├─ Seedance 生成(并发) → 自测2: 抽帧QC(qwen-vl)
                                     │    └─ 不合格 → 修订提示词 → 重生成
                                     ├─ 自测3: 跨镜头人物一致性(qwen-vl)
                                     │    └─ 不合格镜头 → 定向重生成 → 重新剪辑
                                     ├─ 字幕(SRT, 可多语言) → ffmpeg拼接/烧录/BGM
                                     └─ 营销物料(抖音/B站/YouTube)
                                     ↓
                              成片 + report.md + 成本(¥)
```

| 目录 | 职责 |
|---|---|
| `config/` | `qwen.yaml`(百炼) / `seedance.yaml`(火山方舟) / `settings.yaml`(全局+价格表) |
| `agents/` | 8 个 Qwen agent: story_planner, script_writer, storyboard_agent, prompt_engineer, continuity_agent, localization_agent, qc_agent, marketing_agent |
| `providers/` | `qwen_client.py`(chat/vision/文生图) `seedance_client.py`(异步视频任务)，各含 Mock 实现 |
| `pipeline/` | `workflow.py`(编排) `task_manager.py`(SQLite断点续跑) `asset_manager.py`(项目资产) `video_editor.py`(ffmpeg) `cost_tracker.py`(人民币成本+预算熔断) |
| `media/` | `image_generator.py`(关键帧) `video_analyzer.py`(抽帧) `subtitle_processor.py`(SRT) |
| `projects/` | 每个项目一个目录，含 `project.yaml` 与全部产物 |
| `database/tasks.db` | 任务状态 + API 用量流水 |
| `tests/` | 离线测试: smoke_test(双模式+续跑) / edge_test(边界与故障注入) |

## 快速开始

### 1. 环境

```bash
pip install -r requirements.txt
# ffmpeg/ffprobe 需在 PATH 中(或改 config/settings.yaml ffmpeg.bin 为绝对路径)
```

### 2. API Key（环境变量）

```bash
# Windows PowerShell
$env:DASHSCOPE_API_KEY = "sk-..."   # 阿里云百炼: https://bailian.console.aliyun.com
$env:ARK_API_KEY       = "..."      # 火山方舟:   https://console.volcengine.com/ark
```

- Qwen 走百炼 OpenAI 兼容接口，默认用最新模型（文本 `qwen-max-latest`、视觉 `qwen-vl-max-latest` 滚动别名，文生图 `wan2.2-t2i-flash`，均可在 `config/qwen.yaml` 更换/固定版本）。
- Seedance 走火山方舟异步任务接口，默认 **Seedance 2.6**（`config/seedance.yaml` 的 `default_model`，**请替换为方舟控制台的确切模型版本 ID 或接入点 ID**），默认 **4K / 3:4**；可切 1.0 pro/lite。

### 3. 离线联调（不花钱，先跑通流程）

```bash
python main.py run the_last_signal --mock   # 示例项目完整流水线
python tests/smoke_test.py                  # 冒烟测试: parallel/chain 双模式 + 断点续跑断言
python tests/edge_test.py                   # 边界测试: 非法LLM输出/缺产物/覆盖保护/报告刷新/并发竞态/故障注入
python tests/brief_test.py                  # 单文件测试: brief建项目/改文件清缓存/续跑零成本
```

Mock 模式用 canned JSON + ffmpeg 占位视频走完整条流水线，产物在
`projects/the_last_signal/outputs/`。

### 4. 单文件复用（推荐）

**做新视频只需改一个文件**：复制 `templates/project.yaml` 改名（如 `my_story.yaml`），
故事脚本（内联）、参考图路径、集数、画幅、字幕、BGM、预算全在这一个文件里：

```bash
python main.py run my_story.yaml --mock   # 离线联调
python main.py run my_story.yaml          # 真实生成(自动建项目)
```

- 相对路径（脚本/参考图/BGM）基于该文件所在目录解析，文件放哪都行
- **修改该文件后重跑 = 自动清空旧缓存全部重新生成**；未修改重跑 = 断点续跑
- `subtitle` / `audio` / `runtime` / `video` 组可省略，省略则用全局 `config/settings.yaml`
- 只建项目不运行: `python main.py init --brief my_story.yaml`

### 5. 真实生成（传统方式）

```bash
# 创建项目: 参考图 + 故事脚本, 批量 3 集
python main.py init my_story --script 脚本.txt --images ref1.png ref2.png --episodes 3

# 或只给创意
python main.py init my_story --idea "深夜电台收到来自未来的求救信号" --episodes 2 --ratio 9:16

# 运行(中断/失败后重跑同一命令自动断点续传)
python main.py run my_story

# 批量跑多个项目
python main.py batch proj_a proj_b --workers 4
python main.py batch --all
```

### 6. 常用命令

```bash
python main.py status my_story          # 任务状态 + 失败原因 + 累计成本
python main.py report my_story          # 生成/查看 outputs/report.md
python main.py list                     # 所有项目
python main.py run my_story --only shots,edit   # 只重跑指定阶段
python main.py run my_story --episodes 1,3      # 只跑指定集
```

阶段名: `refs, plan, script, board, continuity, prompts, shots, consistency, subtitles, edit, marketing, report`

## 关键机制

- **断点续跑**: 每个阶段/镜头是 SQLite 任务，`done` 直接复用；Seedance 任务 ID 提交即落库，
  中断后重跑不会重复提交计费任务。`failed` 任务重跑时自动重试。
- **连续性两种模式**（`settings.yaml video.continuity_mode` 或项目级覆盖）:
  - `parallel`: 每镜头独立文生图关键帧，镜头级并发（快，风格靠风格圣经约束）
  - `chain`: 上一镜尾帧作下一镜首帧（串行，画面衔接最强）
- **三道自测闭环**（qwen-vl 视觉审查，均可在 `settings.yaml runtime` 开关/调次数）:
  1. **关键帧自测** (`keyframe_qc`): 文生图关键帧 vs 参考图/风格圣经——人物外观、
     画风色调、畸变、构图。不合格自动修订提示词重绘（最多 `keyframe_max_regenerations` 次）。
     在提交昂贵的视频生成**之前**拦截坏首帧。
  2. **视频质量自测**: 每条成片抽首/中/尾帧 + 参考图/上一镜尾帧上下文 → 对照提示词
     打分（主体符合度/畸变/连贯性/风格/衔接）。不合格自动修订提示词重生成
     （最多 `qc_max_regenerations` 次）。
  3. **跨镜头一致性自测** (`consistency_check`): 每集全部镜头生成后，抽各镜代表帧 +
     参考图 + 角色设定 → 逐镜头检查人物外观漂移（面部/发型/服装）、道具矛盾、
     色调光线统一性。不合格镜头**定向重生成**（修订提示词，最多
     `consistency_max_regenerations` 轮），并自动重开剪辑任务重新拼接成片。
     结果存 `storyboards/epNN_consistency.json`，汇总进 report.md。
- **预算熔断**: `runtime.budget_rmb` 单项目上限，提交前原子地"检查+预占"预估成本
  （并发安全），超出即停止提交新视频任务（退出码 2），调高预算后重跑续传。
- **成本追踪**: 文本按千 token（¥）、图片按张（¥）、视频按 `宽×高×fps×时长/1024` token 计费。
  Seedance 2.6 按美元计价（4K 生成 $5.0882/1M token，带输入视频 $3.1312/1M token），
  经 `pricing.usd_to_rmb` 汇率换算成人民币；1.0 系列按 ¥/1M token。
  价格表在 `settings.yaml pricing`（**估算值，请按官网最新价格校准**）。
  4K 3:4 单条 5s 视频约 ¥26；默认单项目预算 ¥500。
- **输入视频档**: 镜头 JSON 中可加 `input_video: "https://..."`（公网 URL），
  走 Seedance 带输入视频的更低计费档（字段格式以方舟最新文档为准）。

## 项目产物结构

```
projects/<name>/
├── project.yaml            # 项目配置(集数/比例/分辨率/平台/语言)
├── input/                  # 故事脚本 + 参考图
├── style_bible.json        # 参考图提炼的视觉风格圣经
├── plan.json               # 批量剧集计划
├── scripts/ storyboards/ prompts/    # 各集剧本/分镜/提示词
├── keyframes/ clips/ frames/         # 关键帧/镜头片段/抽帧
├── subtitles/ep01_zh.srt             # 字幕(可多语言)
└── outputs/
    ├── ep01_final.mp4                # 成片
    ├── ep01_marketing.json           # 各平台标题/简介/标签/封面文案
    └── report.md / report.json       # 成本与任务报告
```

## 注意

- 示例项目 `the_last_signal` 的参考图为纯色占位图，真实使用前请替换为实际参考图。
- Seedance 1.0 系列无声（成片补静音轨，可配 `audio.bgm_file` 混入背景音乐）；
  2.6 等支持音频的模型版本会保留原声并参与混音。
- 字幕烧录依赖 ffmpeg 的 libass（常见发行版均自带）。
- `--only` 跳过的上游阶段需已有产物文件，否则报错提示先跑上游。#   S t u d i o _ v i d e o  
 