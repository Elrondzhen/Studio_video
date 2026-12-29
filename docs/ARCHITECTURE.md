# ai-studio 架构与输入输出详解

> 批量 AI 视频生成工作流。**Qwen 负责全部 LLM 任务，Seedance 只负责视频生成。**
> 可选动态模型路由：按 Modelflare 实时视频 API 价格切换最优视频模型，固定链路原样保留。
> 本文档说明每个模块的用途、全部输入/输出路径、文件格式与数据流。
> 快速上手见 [README.md](../README.md)。

---

## 1. 系统总览

```
【输入】参考图 + 故事脚本/创意 + project.yaml
   │
   ▼
refs ──qwen-vl──> 风格圣经(style_bible.json)
plan ──qwen─────> 批量剧集规划(plan.json, N集)
   │  每集循环:
   ├─ script      剧本扩写        ──qwen──> scripts/epNN_script.json
   ├─ board       分镜拆解        ──qwen──> storyboards/epNN_board.json
   ├─ continuity  连续性修订      ──qwen──> storyboards/epNN_continuity.json
   ├─ prompts     提示词工程      ──qwen──> prompts/epNN_prompts.json
   ├─ shots       镜头级生成(并发):
   │    ├─ keyframe   关键帧文生图 ──wan2.2─> keyframes/*.png
   │    │    └─ 自测1: vs参考图 ──qwen-vl─ 不合格→修订重绘
   │    └─ shot_video 视频生成    ──路由/seedance─> clips/*.mp4
   │         ├─ 动态路由(可选): 实时价格 → 选最优模型/分辨率
   │         └─ 自测2: 抽帧QC ──qwen-vl─ 不合格→升档重生成
   ├─ consistency 自测3: 跨镜头人物一致性 ──qwen-vl─
   │    └─ 不合格镜头→定向重生成→重开剪辑
   ├─ subtitles   字幕生成/翻译   ──qwen──> subtitles/epNN_lang.srt
   ├─ edit        拼接/烧录/BGM   ──ffmpeg─> outputs/epNN_final.mp4
   └─ marketing   发布物料        ──qwen──> outputs/epNN_marketing.json
   │
   ▼
report ──> outputs/report.md + report.json (成本/任务/自测汇总)
```

---

## 2. 模块用途说明（逐文件）

### 2.1 根目录

| 文件 | 用途 |
|---|---|
| `main.py` | CLI 入口。子命令: `init`(建项目, 支持 `--brief`) / `run`(跑工作流, **可直接传单文件 brief YAML**) / `batch`(批量多项目) / `status`(任务状态) / `report`(报告) / `pricing`(实时视频价格+最优模型推荐) / `list`(项目列表)。负责参数解析、brief 相对路径解析、退出码(0成功/1失败/2预算熔断/130中断) |
| `utils.py` | 公共工具: 配置加载、日志、JSON 读写、`deep_merge`(项目级配置覆盖)、图片→base64 data URL、ffmpeg/ffprobe 封装(含 Windows 瞬时文件锁重试)、LLM 输出 JSON 稳健提取 |
| `requirements.txt` | Python 依赖: `requests` + `PyYAML`（ffmpeg 为外部二进制，需在 PATH） |
| `templates/project.yaml` | **单文件项目模板**: 复用时复制改名，只编辑这一个文件(内联故事+参考图+集数+规格+可选覆盖项) |
| `tests/smoke_test.py` | 离线冒烟测试: parallel/chain 双模式全流程、断点续跑零成本、关键帧 QC、一致性重生成闭环 |
| `tests/edge_test.py` | 边界/破坏性测试: 缺上游产物、非法 LLM 输出防御、init 覆盖保护、报告刷新、并发写竞态、故障注入+预占释放 |
| `tests/brief_test.py` | 单文件测试: brief 自动建项目、项目级覆盖生效、改文件清缓存、未改续跑零成本 |
| `tests/upscale_test.py` | 成本测试: 生成/输出分辨率分离与计费、外部超分钩子逐镜头调用、超分失败处理 |
| `tests/router_test.py` | 动态路由测试: 实时价格拉取/缓存/离线快照、双计费模型、约束与策略、端到端计费、Modelflare API 结构 |

### 2.2 `config/` — 配置层（全部 YAML，改配置不改代码）

| 文件 | 用途 |
|---|---|
| `settings.yaml` | 全局设置: 运行模式(real/mock)、并发/重试/预算、三道自测开关与次数、视频默认规格、字幕、BGM、ffmpeg 路径、**价格表(成本估算)**、`runtime.model_routing`(动态路由开关与策略) |
| `qwen.yaml` | 百炼 DashScope: API 地址、密钥环境变量名、三个模型 ID(文本/视觉/文生图)、各 agent 采样温度、文生图参数 |
| `seedance.yaml` | 火山方舟 Ark: API 地址、密钥环境变量名、模型 ID(2.6/1.0pro/lite)、轮询间隔/超时、默认生成参数(分辨率/时长/比例等) |
| `pricing_snapshot.json` | 随仓库分发的视频 API 价格静态快照(85 个模型，含能力约束与档位)，断网且无缓存时的最终回退 |

### 2.3 `agents/` — 8 个 Qwen 智能体（全部 LLM 任务）

每个 agent = system prompt + JSON 输出契约 + mock 数据。基类 `base.py` 统一消息组装与 JSON 解析。

| 文件 | 类 | 用途 | 输入 → 输出 |
|---|---|---|---|
| `base.py` | `BaseAgent` | 基类: system+user 消息组装、`ask_json`/`ask_text`、mock 通道 | — |
| `story_planner.py` | `StoryPlanner` | 剧集策划: 把创意/脚本拆成 N 集可独立成片的连载计划(钩子/高潮/悬念) | idea+风格圣经+集数 → `plan.json` |
| `script_writer.py` | `ScriptWriter` | 编剧: 分集梗概扩写为场景剧本(动作/对白/旁白/情绪/时长) | 分集计划+角色 → `epNN_script.json` |
| `storyboard_agent.py` | `StoryboardAgent` | ①`analyze_references`(qwen-vl): 参考图→风格圣经 ②`board`: 剧本→镜头表(每镜5/10秒、运镜、字幕文本、首帧策略) | 参考图 → `style_bible.json`；剧本 → `epNN_board.json` |
| `prompt_engineer.py` | `PromptEngineer` | 提示词工程: 镜头→Seedance 视频提示词+关键帧文生图提示词(主体→动作→运镜→光线→风格)；`revise` 按 QC 问题清单修订提示词 | 镜头表+风格圣经 → `epNN_prompts.json` |
| `continuity_agent.py` | `ContinuityAgent` | 场记: 文本层面检查跨镜头一致性(角色外观/道具/光线/风格)，修订镜头并按模式分配首帧策略 | 分镜表 → `epNN_continuity.json` |
| `localization_agent.py` | `LocalizationAgent` | 本地化: 字幕/文案多语言翻译(口语化、平台习惯、氛围保留) | 字幕条目+目标语言 → 译文条目 |
| `qc_agent.py` | `QCAgent` | **三道自测**(qwen-vl): ①`review_keyframe` 关键帧vs参考图 ②`review` 视频抽帧质量(带参考图/上一镜尾帧上下文) ③`review_consistency` 跨镜头人物外观漂移 | 图片+提示词 → 评分/pass/issues/修订建议 |
| `marketing_agent.py` | `MarketingAgent` | 运营: 各平台(抖音/B站/YouTube)标题/简介/标签/封面文案 | 剧集信息+平台列表 → `epNN_marketing.json` |

### 2.4 `providers/` — 模型 API 客户端（双模型边界）

| 文件 | 用途 |
|---|---|
| `qwen_client.py` | `QwenClient`: 百炼 OpenAI 兼容接口 `chat`(文本)/`vision`(图片理解)/`chat_json`(JSON+解析失败自动修复)；DashScope 原生异步接口 `generate_image`(wan 文生图: 提交→轮询→下载)。指数退避重试(429/5xx)、用量回调计费。`MockQwenClient`: 离线返回 canned JSON + ffmpeg 占位图 |
| `seedance_client.py` | `SeedanceClient`: 方舟异步视频任务 `create_task`(文生视频/首帧/首尾帧/输入视频，参数以 `--flag` 追加 prompt)→`wait_task`(轮询)→`generate`(下载+计费)。task_id 支持断点续传。`MockSeedanceClient`: ffmpeg testsrc2 占位视频，成本按真实分辨率估算 |
| `router_client.py` | `ModelflareVideoClient`: 动态路由执行层，统一视频入口 `POST /v1/videos`→`GET /v1/videos/{id}`→`GET /v1/videos/{id}/content`，构造 `content[]` 多模态消息(text/first_frame/reference_image/video_url)，按实时目录价格写回 usage；`MockRouterVideoClient`: 离线占位视频但走真实路由决策与实时价格计费 |

### 2.5 `pipeline/` — 编排与基础设施

| 文件 | 用途 |
|---|---|
| `workflow.py` | **核心编排器** `Workflow`: 12 个阶段按序执行；镜头级线程池并发(parallel)或尾帧串行(chain)；三道自测闭环与定向重生成；LLM 输出规范化防御；**项目级配置覆盖**(video/subtitle/audio/runtime 原地合并)；**配置变更检测**(project.yaml 哈希变化→清空缓存重新生成)；**视频客户端选择**(固定 Seedance / 动态路由自动切换)；`write_report` 报告生成 |
| `model_router.py` | `PricingCatalog`: 实时拉取 Modelflare 视频价格页内嵌 JSON → 规范化 85 个模型能力/价格/汇率 → 缓存(`database/pricing_cache.json`)与快照回退；按输入(输入视频折扣/参考图)+输出(分辨率/时长/token)计价，在能力约束下执行 `cost/balanced/quality` 策略与 QC 升档 |
| `task_manager.py` | `TaskManager`(SQLite): 任务唯一键 `项目:阶段:集:镜`，状态机 pending/running/done/failed/skipped；**断点续跑**(done 复用结果)；`reopen` 定向重开任务；`delete_project` 配置变更清缓存；`update_payload` 记录 Seedance task_id 防重复计费；usage 用量流水表 |
| `asset_manager.py` | `AssetManager`: 项目目录脚手架(10 个子目录)、project.yaml 读写、参考图解析(通配符)、输入拷贝、产物路径约定、manifest 成片清单 |
| `video_editor.py` | `VideoEditor`(ffmpeg): 可选外部 AI 超分钩子(命令模板逐镜头)→`normalize` 统一规格(**lanczos** 缩放+黑边/帧率/补静音轨)→`concat` 拼接→`burn_subtitles` 字幕烧录→`mix_bgm` BGM 混音；Windows 路径转义规避；瞬时失败重试 |
| `cost_tracker.py` | `CostTracker`: 文本(¥/千token)、图片(¥/张)、视频(token=w×h×fps×时长/1024，2.6 美元价×汇率)计价；**预算熔断** `acquire/release` 原子"检查+预占"(并发安全)；成本报告。持有 settings 引用，项目级预算覆盖即时生效 |

### 2.6 `media/` — 媒体处理

| 文件 | 用途 |
|---|---|
| `image_generator.py` | `ImageGenerator`: 按镜头首帧策略产出关键帧——`reference`(直接用参考图)/`generate`(wan 文生图，比例→尺寸映射)/`prev_tail`(由 workflow 传上一镜尾帧)/`none`(纯文生视频) |
| `video_analyzer.py` | `VideoAnalyzer`(ffmpeg): `extract_qc_frames` 抽首/中/尾三帧供 QC；`extract_tail_frame` 抽尾帧供 chain 衔接 |
| `subtitle_processor.py` | `SubtitleProcessor`: 镜头时长累计→SRT 时间轴；多语言本地化(调 LocalizationAgent)；写 SRT 文件 |

---

## 3. 输入详解

以示例项目为例，根目录 `D:\project\studio\`，新项目结构相同。

> **单文件复用**: 复制 `templates/project.yaml` 改名编辑(故事/参考图/集数/规格全在其中)，
> `python main.py run 我的.yaml` 自动建项目并运行。相对路径基于该文件所在目录解析。
> **修改该文件后重跑自动清空旧缓存重新生成；未修改则断点续跑。**
> 下文 3.3 的 `project.yaml` 即该单文件落盘后的形态。

### 3.1 故事脚本 / 创意（三选一，必填）

优先级: `script`(内联) > `script_file` > `idea`

| 路径/字段 | 说明 |
|---|---|
| `project.yaml` 的 `script: \|` 字段 | **内联故事脚本**(单文件 brief 推荐方式)。建议包含: 世界观、主要角色(外貌固定描述)、分集主线、视觉风格 |
| `projects\<项目>\input\story.txt` | 故事脚本文件(UTF-8 纯文本)，由 `script_file` 指向(相对项目目录或绝对路径) |
| `project.yaml` 的 `idea` 字段 | 一句话创意(无脚本时使用)，如 "深夜电台收到来自未来的求救信号" |

### 3.2 参考图片（可选，强烈建议）

| 路径 | 说明 |
|---|---|
| `projects\<项目>\input\ref_01.png` ... | 角色/场景/风格参考图，jpg/png 均可。`project.yaml` 的 `reference_images` 支持通配符(如 `input/ref_*.png`)与多条目 |

用途: ① qwen-vl 提炼风格圣经 ② 首镜可直接作视频首帧(`reference` 策略) ③ 关键帧 QC / 视频 QC / 一致性自测的对照基准。
**无参考图也能跑**(风格圣经退化为默认电影感写实)，但人物一致性保障减弱。

### 3.3 项目配置 `projects\<项目>\project.yaml`（单文件 brief 落盘形态）

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | str | 项目名(与目录同名) |
| `script` | str | **内联故事脚本**(优先级最高) |
| `idea` | str | 创意文本(无脚本时使用) |
| `script_file` | str/null | 脚本路径(相对项目目录或绝对路径) |
| `reference_images` | list | 参考图路径/通配符列表(brief 模式下相对路径已解析为绝对) |
| `episodes` | int | **批量集数** |
| `language` | str | 源语言(默认 zh) |
| `platforms` | list | 营销物料目标平台: douyin/bilibili/youtube |
| `video.ratio` | str | 画幅: 16:9 / 9:16 / 1:1 / 3:4 / 4:3 / 21:9 |
| `video.gen_resolution` | str | **Seedance 生成分辨率(计费依据)**: 480p/720p/1080p/2k/4k；省略则用 resolution |
| `video.resolution` | str | **成片输出分辨率**: 生成后 lanczos 放大/缩小到该规格 |
| `video.upscale` | dict | 可选外部 AI 超分: `{method: ffmpeg/command, command: "模板 {input} {output}"}`，逐镜头处理 |
| `video.shot_duration` | int | 单镜头默认时长: 5 或 10 秒 |
| `video.continuity_mode` | str | `parallel`(独立关键帧+并发，快) / `chain`(上一镜尾帧接下一镜首帧，串行，衔接最强) |
| `subtitle.*` | dict | **可选覆盖**全局字幕设置: languages/burn_in/font_size |
| `audio.*` | dict | **可选覆盖**: bgm_file/bgm_volume |
| `runtime.*` | dict | **可选覆盖**: budget_rmb/max_workers/各自测开关与次数/`model_routing` 动态路由开关与策略 |

覆盖规则: 项目级 `video/subtitle/audio/runtime` 深度合并到全局 `settings.yaml` 之上，
仅对本项目生效；模型 ID/价格表/网络参数仍为全局(config/*.yaml)。
**修改本文件后重跑会自动清空该项目任务与成本记录重新生成**(哈希检测)。

### 3.4 全局配置 `config\settings.yaml`（关键项）

| 配置组 | 关键项 | 说明 |
|---|---|---|
| `mode` | real / mock | mock 不调用任何付费 API |
| `runtime` | `max_workers` | 镜头级视频生成并发数(默认3) |
| | `budget_rmb` | 单项目预算上限(默认¥500)，超出熔断(退出码2) |
| | `keyframe_qc` / `keyframe_max_regenerations` | 自测1开关/重绘上限(默认 true/2) |
| | `qc_max_regenerations` | 自测2视频重生成上限(默认1) |
| | `consistency_check` / `consistency_max_regenerations` | 自测3开关/重生成轮数(默认 true/1) |
| | `model_routing` | 动态路由: enabled(默认 false)/mode(cost/balanced/quality)/refresh_hours/tier_floor/allow_resolution_fallback/attach_references/max_price_rmb/exclude_models/prefer_vendors/only_models/fallback_to_fixed |
| `video` | ratio/resolution/fps 等 | 项目级未配置时的默认值 |
| `audio` | `bgm_file` / `bgm_volume` | BGM 文件路径(相对项目目录)/音量(0.25) |
| `subtitle` | `languages` / `burn_in` / `font_size` | 字幕语言列表(如 [zh,en])/是否烧录/字号 |
| `ffmpeg` | `bin` / `ffprobe_bin` | 不在 PATH 时填绝对路径 |
| `pricing` | `usd_to_rmb` / 三类价格表 | 成本估算单价(**按官网账单校准**) |

### 3.5 密钥与运行环境

| 项 | 说明 |
|---|---|
| 环境变量 `DASHSCOPE_API_KEY` | 阿里云百炼(Qwen/wan)，`config/qwen.yaml api_key_env` 可改名 |
| 环境变量 `ARK_API_KEY` | 火山方舟(Seedance)，`config/seedance.yaml api_key_env` 可改名 |
| 环境变量 `MODELFLARE_API_KEY` | 仅在 `runtime.model_routing.enabled: true` 时需要(动态路由统一视频 API)，`model_routing.api_key_env` 可改名 |
| ffmpeg / ffprobe | 需在 PATH，或改 `settings.yaml ffmpeg.bin` |
| Python ≥ 3.10 | `pip install -r requirements.txt` |

---

## 4. 输出详解

### 4.1 最终交付物 — `projects\<项目>\outputs\`

| 路径模板 | 生成阶段 | 内容 |
|---|---|---|
| `epNN_final.mp4` | edit | **成片**: 全部镜头拼接+规格统一+字幕烧录+可选BGM。规格=project.yaml 的 ratio/resolution |
| `epNN_marketing.json` | marketing | 各平台发布物料: `{platforms: {douyin: {title, description, tags[], cover_text}, ...}}` |
| `report.md` | report | 人读报告: 总成本/分模型成本/任务统计表/一致性自测结果/失败任务/成片清单 |
| `report.json` | report | 机读版同上，含 `cost`(total_rmb/by_provider/by_model/video_seconds)、`tasks`、`failed`、`outputs`、可选 `routing` 路由汇总 |
| `route_decisions.json` | shots/report | 动态路由决策记录: 逐镜头 `model/resolution/cost_rmb/tier/reason/alternatives` + 相对固定链路节省额 |

### 4.2 中间产物 — `projects\<项目>\`（可追溯 / 断点续跑依据）

| 路径模板 | 生成阶段/模块 | 内容与用途 |
|---|---|---|
| `style_bible.json` | refs / StoryboardAgent(vision) | 风格圣经: `{visual_style, palette[], lighting, characters[{name,appearance}], locations[], rules[], reference_summary[]}`。后续所有镜头的一致性基准 |
| `plan.json` | plan / StoryPlanner | 剧集规划: `{title, logline, theme, characters[], episodes[{index,title,synopsis,hook,cliffhanger,target_duration}]}` |
| `scripts\epNN_script.json` | script / ScriptWriter | 场景剧本: `{episode, title, scenes[{scene_id,location,time,action,dialogue[],narration,mood,duration_hint}]}` |
| `storyboards\epNN_board.json` | board / StoryboardAgent | 原始分镜: `{episode, shots[{shot_id,scene_id,duration(5/10),subject,visual,camera,lighting,mood,subtitle_text,first_frame_strategy}]}`(时长/ID 已规范化) |
| `storyboards\epNN_continuity.json` | continuity / ContinuityAgent | 连续性修订: `{issues[], notes, revised_shots[]}`。**revised_shots 是后续所有阶段的镜头依据** |
| `prompts\epNN_prompts.json` | prompts / PromptEngineer | `{episode, prompts[{shot_id, prompt(视频提示词), keyframe_prompt(首帧图提示词), params{duration,ratio,resolution,camerafixed}}]}`。一致性重生成会更新 keyframe_prompt |
| `keyframes\epNN_shotMM.png` | shots / ImageGenerator | 各镜头首帧关键帧(generate 策略)。reference 策略直接用 input 参考图，prev_tail 用 frames 尾帧 |
| `clips\epNN_shotMM.mp4` | shots / SeedanceClient | 各镜头原始片段。QC 重生成产生 `epNN_shotMM_v2.mp4`；成片用哪个以任务库结果为准 |
| `frames\epNN_shotMM_{first,mid,last}.png` | shots / VideoAnalyzer | 视频 QC 抽帧(首/中/尾) |
| `frames\epNN_shotMM_cons_*.png` | consistency / VideoAnalyzer | 一致性自测代表帧 |
| `frames\epNN_shotMM_tail.png` | shots(chain) / VideoAnalyzer | 上一镜尾帧=下一镜首帧(chain 模式衔接文件) |
| `subtitles\epNN_<lang>.srt` | subtitles / SubtitleProcessor | 标准 SRT 字幕，时间轴按镜头时长累计；多语言时每语言一份 |
| `storyboards\epNN_consistency.json` | consistency / QCAgent | 跨镜头自测结果: `{overall_pass, notes, rounds, shots[{shot_id,consistent,issues[],fix_suggestion}]}` |
| `manifest.json` | edit / AssetManager | 成片清单: `{outputs:[{episode,final,duration,clips[]}]}` |
| `.run_hash` | run_project | project.yaml 内容哈希，用于检测配置变更→清空缓存重新生成 |
| `logs\` | (预留) | 日志目录 |

### 4.3 全局状态 — `database\tasks.db`（SQLite，所有项目共用）

**tasks 表** — 任务状态与断点续跑:

| 列 | 说明 |
|---|---|
| `key` | 唯一键 `项目:阶段:epNN:shotMM` |
| `project / stage / episode / shot` | 定位字段 |
| `status` | pending / running / done / failed / skipped |
| `attempts` | 执行次数 |
| `payload` | JSON: Seedance task_id 字典(防重复计费)、重生成 attempt、修订后 prompt |
| `result` | JSON: 阶段产物(路径/QC结果/时长等)，done 后重跑直接复用 |
| `error` | 失败原因 |
| `created_at / updated_at` | 时间戳 |

**usage 表** — API 用量与成本流水:

| 列 | 说明 |
|---|---|
| `project / provider / model / kind` | 归属与模型(kind: text/image/video) |
| `input_tokens / output_tokens` | 文本用量 |
| `images` | 图片张数 |
| `video_tokens / duration` | 视频 token(w×h×fps×时长/1024)与秒数 |
| `cost_rmb / ts` | 估算成本(元)与时间 |

### 4.4 价格缓存 — `database\pricing_cache.json`

实时拉取 `https://modelflare.dev/zh/pricing?view=media&type=video` 后的规范化缓存（按 `refresh_hours` 刷新，gitignore）。加载优先级：**实时拉取 → 缓存 → `config/pricing_snapshot.json` 静态快照**；断网不影响运行。

---

## 5. 命名规则

```
ep{集号:02d}                第1集 → ep01
ep{集号:02d}_shot{镜头号:02d}   第2集第3镜 → ep02_shot03
_v{n} 后缀                  QC 第2次重生成 → ep01_shot03_v2.mp4
_cons / _tail / _retake_tail  一致性抽帧 / chain尾帧 / 重生成衔接尾帧
```

## 6. 阶段 × 模块 × 产物对照总表

| 阶段 | 执行模块 | 模型 | 消费 | 产出 |
|---|---|---|---|---|
| refs | StoryboardAgent.analyze_references | qwen-vl | input 参考图 | style_bible.json |
| plan | StoryPlanner | qwen | 脚本/idea + style_bible | plan.json |
| script | ScriptWriter | qwen | plan + style_bible | scripts/epNN_script.json |
| board | StoryboardAgent.board | qwen | script + style_bible | storyboards/epNN_board.json |
| continuity | ContinuityAgent | qwen | board + style_bible | storyboards/epNN_continuity.json |
| prompts | PromptEngineer | qwen | continuity + style_bible | prompts/epNN_prompts.json |
| shots/keyframe | ImageGenerator + QCAgent.review_keyframe | wan + qwen-vl | prompts + 参考图 | keyframes/*.png |
| shots/shot_video | SeedanceClient + VideoAnalyzer + QCAgent.review | **seedance** + qwen-vl | keyframe + prompts | clips/*.mp4 + frames/* |
| consistency | QCAgent.review_consistency + PromptEngineer.revise | qwen-vl + qwen | clips + 参考图 + 角色设定 | epNN_consistency.json (触发定向重生成) |
| subtitles | SubtitleProcessor + LocalizationAgent | qwen | continuity + prompts | subtitles/epNN_lang.srt |
| edit | VideoEditor | ffmpeg | clips + srt + bgm | outputs/epNN_final.mp4 + manifest.json |
| marketing | MarketingAgent | qwen | plan | outputs/epNN_marketing.json |
| report | write_report | — | tasks.db + manifest + consistency | outputs/report.{md,json} |

## 7. 单镜头数据流示例（第1集第2镜，parallel 模式）

```
prompts/ep01_prompts.json 的 shot_id=2 条目
  ├─ keyframe_prompt ──wan2.2──> keyframes/ep01_shot02.png
  │     └─ qwen-vl 对照参考图打分 → 不合格: 修订提示词重绘(≤2次)
  ├─ prompt + 关键帧 ──seedance(4k 3:4 5s)──> clips/ep01_shot02.mp4
  │     └─ 抽帧 frames/ep01_shot02_{first,mid,last}.png
  │        qwen-vl 对照 prompt+参考图 → 不合格: 修订重生成(≤1次) → _v2.mp4
  └─ 全集完成后: 代表帧参与跨镜头一致性自测
        不合格 → 修订视频提示词+关键帧 → 定向重生成 → 重开 edit
```

## 8. 动态模型路由（可选）

固定链路（Qwen 全部 LLM + Seedance 直连）保持原样；`runtime.model_routing.enabled: true` 时仅在视频生成节点切换执行层。

```
PricingCatalog.load()
  ├─ GET modelflare.dev/zh/pricing?view=media&type=video
  ├─ 解析 <script id="modelflare-public-content-data"> JSON
  │    contract.type=video + openai-video 入口 → 85 个 ModelSpec
  │    (ratios/resolutions/durations/max_references/prices/cny_rate/tier)
  └─ 缓存 database/pricing_cache.json → 断网回退 config/pricing_snapshot.json

Shot 决策 (workflow._shot_video → resolve_decision)
  ├─ 能力过滤: 画幅 / 时长 / 参考图数量 / 质量下限 / 白黑名单 / 单条上限
  ├─ 成本估算: 按秒(price×duration) 或 按token(w×h×fps×t/1024×每百万价)
  │    + 输入视频优惠档 + 生成分辨率向下兼容(lanczos 放大补足输出)
  ├─ 排序: cost=最低价 / balanced=最低单位质量成本 / quality=最高档位
  └─ 决策写 payload.decisions[str(attempt)]，断点续跑复用同一模型

执行 (providers/router_client.py)
  ├─ POST /v1/videos (content: text + first_frame + reference_image + video_url)
  ├─ GET /v1/videos/{id} 轮询 (queued/in_progress → completed/failed)
  ├─ GET /v1/videos/{id}/content 下载
  └─ usage 写回实时目录估价(cost_rmb 覆盖 settings 估算)，参与预算预占/熔断

QC 闭环升级
  ├─ 自测2/3 不合格 → escalation +1 → 切换 quality 策略并抬高 tier_floor
  └─ 自动换更高档模型重生成，避免廉价模型反复失败
```

CLI 查看实时价格与推荐：`python main.py pricing --refresh [--mode balanced]`。