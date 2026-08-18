# 具身智能后端 (embodied-AI server)

> **迁移说明（2026-08-10，从 `robot/server` 搬到 `smart_robot/server`）**
>
> 板子那侧换了：本工程的固件不说 min_server 的 TCP 裸 PCM，而是两块板各自用
> **MR v1 / UDP** 把数据推给上位机（见 `../src/media/protocol.rs`）。所以换掉了
> 两个薄层，pipeline 其余一行没动：
>
> | 薄层 | 原来 | 现在 |
> |---|---|---|
> | 传输 | `transports/robot_tcp.py`（TCP :9100 服务端） | `transports/robot_mr.py`（监听 udp/8006 或 8016） |
> | 视频源 | `sources/camera_ip.py`（OpenCV 拉 RTSP/MJPEG） | `sources/camera_mr.py`（监听 udp/8005） |
>
> 由 `ROBOT_LINK` 选（默认 `mr`，填 `tcp` 回到老路径）。`MrRobotConnection` 和
> `RobotConnection` 接口完全一致，`RobotAudioInput/Output` 两个处理器原样复用。
>
> **进真实流程的是画面 + 一路麦克风**。画面只有一路（机器人板没摄像头）；麦克风
> 两块板都在推，两路都收得到，但只有一路喂模型 —— 由 `MR_MIC_SOURCE` 选，没被
> 选中的那路自动退到旁路。其余按要求做成**薄层旁路**——电脑收得到、仪表盘看得
> 见，但不进流水线：
>
> | 来源 | 端口 | 现状 |
> |---|---|---|
> | A/V 板 USB 摄像头 | udp/8005 | ✅ **进流程** → CameraProducer → Qwen 视觉 |
> | A/V 板 USB 麦克风 | udp/8006 | `MR_MIC_SOURCE=av` 时**进流程**，否则旁路 |
> | 机器人板 ES8311 麦克风 | udp/8016 | `MR_MIC_SOURCE=robot` 时**进流程**，否则旁路 |
> | 机器人板视频（空转） | udp/8015 | 薄层：只统计 |
> | 控制回包 / 唤醒事件 | udp/2233 | 薄层：只打日志 |
> | 模型回复 → 喇叭 | udp/2233 Play | 薄层：默认不下发，`MR_SPEAKER_ENABLED=true` 打开 |
>
> **选机器人板那一路时，`AEC_ENABLED` 要保持 false**：固件里 ESP-SR AEC 已经拿
> 实际 TX DMA 做参考把喇叭声减掉了，上位机再做一遍是对已经干净的 PCM 做第二次
> 消除。反过来，机器人板的 AEC 只能消掉**它自己喇叭**放的声音 —— 模型语音要是
> 还在电脑音箱上播（`MR_SPEAKER_ENABLED=false`），板子照样会听见，那不归 AEC 管。
> 一整套配好是：`MR_MIC_SOURCE=robot` + `MR_SPEAKER_ENABLED=true`，收和放都在
> 同一块板上，AEC 才有意义。
>
> 换麦克风源的自检：`uv run python mic_source_smoke.py`（两种设置各跑一遍，钉住
> 选中那路进流水线、另一路只进旁路、两处不会撞同一个端口、地址簿角色跟着走）。

## 全双工 / 半双工：一个开关，六项一起翻

|            | 全双工 `full`（默认）      | 半双工 `half`               |
|------------|---------------------------|----------------------------|
| 打断       | 说话时插一句就能截住       | 说完才听，中途不接受打断    |
| 麦克风     | 机器人板 ES8311（udp/8016）| A/V 板 USB（udp/8006）      |
| GT911 INT  | GPIO21                    | GPIO37（改线之前那套）      |
| PSRAM      | 8 MiB 可用                 | 没有（GPIO37 是它的数据选通）|
| 板上 AEC   | 开                        | 关（没 PSRAM，跑不了）       |
| 固件 feature | 默认档                   | `legacy-touch-int` + 去掉 `aec` |

**为什么捆在一起**：能不能打断这件事是板上 AEC 撑起来的 —— 允许打断 = 机器人说话时
麦克风一直开着，没有 AEC 它就会听见自己的喇叭，然后自己把自己打断、自问自答。而 AEC
要 ~122 KiB PSRAM，PSRAM 又要 GPIO37 空着。分开配会配出四种组合，其中两种不成立，
而且都不报错、只是现场表现很怪。

```bash
python tools/switch_mode.py                 # 看现在是哪一档
python tools/switch_mode.py half --flash    # 切到半双工并重烧机器人板
python tools/switch_mode.py full --flash --port COM17
```

改 `ROBOT_MODE` **必须重烧机器人板**（引脚号编在固件里），上位机也要重启。
`MR_MIC_SOURCE` / `ALLOW_INTERRUPTIONS` 默认跟着模式走，显式写了就以写的为准。
自检：`uv run python mode_smoke.py`（含"半双工时麦克风上行真的一个字节都不上送"）。

## 5 分钟自主演示流程

有人说「开始介绍」「介绍一下你自己」，机器人就按 `robot_server/demo.py` 里那套
11 段、300 秒的流程讲下去：每段有逐字台词、对应的表情、大屏页面和肚子上那块屏的动作
（第 2 段真的会打开三子棋）。讲完一段停下来等一句「继续」；中途被插话就先正常（简短）
回答，答完等「继续」接着讲。

剧本**整本挂在语音模型的 instructions 里**，不是讲到哪段才给哪段 —— 工具规划器是另
一个模型，等它把状态改过来第一句早说完了。状态（讲到第几段、这段讲完没有）随演示推进
热更新进 instructions。「这段讲完没有」是 `demo.watch` 从 `qwen.state` 的
speaking→ready / speaking→listening 边沿听来的，没人按按钮。

自检：`uv run python demo_smoke.py`（剧本里的表情和页面 id 必须真实存在、「继续」的
两种含义、上下文里有没有第一段台词）。
>
> 薄层那几路在 `transports/mr_sidecar.py`，要转正就在 `app.py` 里接成一个 stage。
> 为什么不干脆不收：不收就没法区分"功能没接"和"板子没在发"，排查时第一个要
> 回答的就是这个。
>
> 另外 `pos/`（90 MB 的独立工程）没有跟过来，`sequences.py` / `studio/pos_studio.py`
> 缺它时安全降级为空列表；要用就设 `POS_DIR` / `POS_DATA_DIR` 指过去。
> `resources/faces.json`（和固件同源）已搬到仓库根。

> **上位机目标检测（2026-08-10，从 `D:\RAProject\camera_and_audio` 的 `tools/` 搬来）**
>
> `server/vision/` 就是那套 `bvp` 工具链——ESP32-S3 UVC 流的检测 / 自动标注 /
> 训练 / 蒸馏 / 推理，整套并进 server，训练和推理共用同一份源码：
>
> ```
> server/vision/
>   bvp/          检测+矫正+训练+标注的包（capture / dataset / annotation /
>                 training / inference / evaluation / vision）
>   configs/      default.yaml
>   weights/      训练好的 checkpoint（723 MB，**不进 git**，见 .gitignore）
>   main.py       原来的命令行入口，照旧能单独用
> ```
>
> 上位机这侧的接线是 `robot_server/detect/`：
>
> | 文件 | 干什么 |
> |---|---|
> | `bvp_detector.py` | 把 `server/vision` 挂进 sys.path，构造 `OnlineDetector`，每帧压成一个小结果 |
> | `processor.py` | pipecat 处理器，摆在 `CameraProducer` 之后；结果上仪表盘，**画面原样往下传** |
>
> **推理硬要求带 CUDA 的 torch**，没有就报错，不会偷偷退到 CPU 或 OpenCV 基线：
> CPU 上一帧几百毫秒追不上相机，"能跑但慢十倍"比起不来更难发现。装法必须走
> bvp 的 pyproject（`[tool.uv.sources]` 锁了 CUDA 12.6 的轮子）：
>
> ```bash
> cd server/vision && uv pip install --python ../.venv ".[train]"
> ```
>
> 实测（RTX 4060 Laptop，torch 2.13.0+cu126）：
>
> * 数据集里**有目标**的 20 张：检出 20/20，score 0.90–0.93，四角都提到了，中位 13.9 ms
> * 实时链路 A/V 板 USB 摄像头 → UDP → 重组 → GPU：中位 10.5 ms（≈95 fps 的余量，
>   相机才 24 fps），按 `DETECT_FPS` 收到 5 fps，跟不上就丢帧不排队
> * 标注为空的帧（画面里没目标）检出 0 —— 这是对的，不是坏了
>
> 检测结果目前**只上仪表盘，不喂给模型**，和其它薄层一个待遇。要接进对话/工具链，
> 在 `processor.py::_publish` 里往下游 push 一个自定义 Frame 即可。
>
> `dataset/`（760 MB）和 `runs/`（2.8 GB）没有跟过来，仍在原工程；训练时用
> `bvp` 自己的参数指过去。

把机器人（ESP32-S3）的**麦克风/喇叭**和一路**局域网摄像头**接入
[pipecat](https://github.com/pipecat-ai/pipecat) 流水线，基模用
**Qwen3.5-Omni-Flash-Realtime**（阿里云 DashScope realtime，OpenAI-realtime 兼容），
并提供一个 Web 仪表盘实时看**日志与状态**。

机器人对接沿用 `../min_server` 的线协议（TCP :9100，裸 PCM 16k/16bit/mono）——
固件那侧完全不用改。

**三个 Web 面，职责分开：**

| 端口 | 面 | 给谁看 | 内容 |
|---|---|---|---|
| **8081** | 后端日志仪表盘 | 内部/调试 | 实时日志 + 状态（不动） |
| **8082** | Studio 对外功能门户 | 小朋友 / 评委 | 语音编程 · 积木编程 · 视觉认知 · 模型微调 |
| **8083** | 家长中心 | 家长 | 孩子画像 · 内部提示词定制 · 对话动态 |

> 想再开更多对外 UI，就往 8082 里加 tab 或另起端口，**8081 始终不碰**。

**Android 附属 APP**（`../apps/android`，Kotlin + gradlew）：学生端/家长端两个 flavor 的
WebView 壳，渲染的就是 8082/8083 网页本身（UI 零漂移）。对齐由
`contract/api_contract.json` 保证：服务端冒烟测试校验契约路由真实存在（`robot_server/contract.py`
在两个门户暴露 `GET /api/contract`），APP 构建时把契约拷进 assets、连接时比对版本。
详见 `../apps/android/README.md`。

## 8083 家长中心 —— 个性化 (personalization)

家长填一份**孩子画像**（昵称/年龄/性别/兴趣/性格/学习目标/回复风格/编程难度/禁忌话题）
外加一段**自定义内部提示词**，存 `personalization.json`（`PERSONA_PATH`）。
**保存即生效**，两条链路同时吃到：

* **语音链路**：`qwen_omni` 的 instructions = 基础系统提示词 + 画像合成段；
  画像变更时若会话在线，直接重发 `session.update` **热更新**（对话中就切换）。
* **编程链路**：`codegen` 生成 RobotIR 时附加 `codegen_hint()` —— 按年龄/难度档
  控制积木数量、嵌套深度、say 内容贴近兴趣。

| 薄层 | 文件 | 职责 |
|---|---|---|
| 画像存储/合成 | `robot_server/personalization.py` | JSON 持久化 + 变更订阅 + 两种提示词合成 |
| 家长端服务器 | `robot_server/parent/server.py` | :8083 REST + 对话动态 WS |
| 家长端页面 | `robot_server/parent/web/index.html` | 画像表单 / 提示词预览 / 互动动态 |

接口：`GET|POST /api/profile`、`POST /api/profile/reset`、`GET /api/prompt/preview`
（看合成后的最终提示词）、`GET /ws`（互动日志流，只转发 qwen/vibe/ai/tool 等家长关心的来源）。
新增可定制字段：在 `personalization.py::_FIELDS` 加一行 + 前端表单加一个控件即可。

## 8082 Studio —— 正式对外功能门户

一个炫酷单页（`robot_server/studio/web/index.html`）：

| Tab | 做什么 | 用到的模型 | 薄层文件 |
|---|---|---|---|
| 🎙️ **语音编程 (Vibe)** | 浏览器捕捉音频 → 转写 → 听懂小朋友想让机器人干什么 → 生成程序 | Qwen（转写走浏览器/后端） | `studio/codegen.py::from_speech` |
| 🧩 **积木编程** | **Blockly**（自托管，不走 CDN）拖搭程序 → 上位机翻成 RobotIR 下发；变量/循环/判断/表达式都有，一句话让 AI vibe 帮改，**改完能摆回画布** | **DeepSeek deepseek-v4-pro** | `studio/web/blocks_ir.js` + `studio/codegen.py::from_prompt` |
| 👁️ **视觉认知** | 认出摄像头当前对着的对象「是谁/是什么」（身份卡） | Qwen 多模态 | `studio/vision_id.py` |
| 🧠 **YOLO 部署** | 挑一个权重（内置 / 以前训好的 / 刚训出来的），**点了「加载」才加载**，在实时画面上框东西 | 本机 YOLO（按需） | `studio/deploy.py` |
| 🎯 **点选跟踪** | 孩子在画面上**点一下**，把那个东西抠出来、框住、一直跟着；之后自动攒数据集 | SAM2/SAM（装不上退 OpenCV） | `track/` + `processors/frame_tap.py` |
| 🤖 **动作库** | 一键触发 mtw 序列库里的动作（与 AI 同一条下发链路） | — | `sequences.py` + `tools.py` |
| 🎬 **动作编排** | 整机快照 → 拼动作序列 → 校验 → 下发板子；mtw CLI 全量透传 | — | `studio/pos_studio.py` |
| 🎞️ **K 帧编排** | 时间轴上一颗一颗关键帧：改关节、调时间、插值预览、**GPR 拟合平滑**、回放下发 | —（GPR 跑在 mtw 的 venv） | `studio/keyframe.py` |
| 🧬 **数字孪生** | 板子舵机实时驱动 MuJoCo 模型，**进这一页才拉起渲染器** | —（MuJoCo 离屏渲染） | `studio/mujoco_twin.py` + `mtw/scripts/mujoco_stream.py` |
| 🎯 **模型微调** | 跟踪攒的样本 → **本机 GPU 真训 YOLO** → best.pt；不够训时退回模拟并标出来 | ultralytics + torch(CUDA) | `studio/finetune.py` + `studio/train_yolo.py` |
| 🧠 **教学可视化** | 全系统五个层次的**实时流程图 + 调度时间线**：此刻哪一层在干活、谁调度了谁 | — | `teach.py` |
| 📊 **评价报告** | 把这段陪伴里真实发生的事汇总成给家长看的评价报告 | Qwen（无 key 时本地指标兜底） | `studio/report.py` |

教学可视化 / K 帧编排 / 点选跟踪 / 积木编程各自是一个独立页面（`/teach`、`/keyframe`、`/track`、`/blocks`），在门户里用 iframe 当 tab 嵌进来，
也可以单独开。分开的理由：`studio/web/index.html` 已经 1200 行，而这三页每页都带自己的
canvas/SVG 动画和状态机；分开之后每页能单独开、单独测，出问题也只影响那一页。

还有一页 `/guide`「使用说明书」：写给第一次见到这套东西的人（目标读者是高中生）——十分钟跑通、每一页干什么、一堂课怎么上、名词表、出问题从哪查。**纯静态、不请求任何接口**，服务半死或断网时它恰恰最该看得见。

### 中间码 RobotIR：三种入口，一份格式，全本机执行

语音编程、积木编程、AI 编程**产物统一成 `RobotIR`（JSON AST）**；
**云端只负责“自然语言/语音 → RobotIR”，校验 / 解析 / 解释执行 / 下发硬件全部在本机**
（`studio/ir.py`，绝不 eval）。选 JSON 的理由：积木能双向序列化、大模型能可靠产出且可
schema 校验、无需 eval 即可本机解释。

```jsonc
{"version":2,"name":"打个招呼","program":[
  {"op":"say","text":"你好呀"},
  {"op":"led","color":"#00e5ff"},
  {"op":"repeat","times":3,"body":[{"op":"move","direction":"forward","distance_m":0.3}]},
  {"op":"if_sees","object":"小猫","body":[{"op":"say","text":"我看到小猫啦"}]}
]}
```

**v2 加了变量与表达式**（`set`/`change`、`while`/`for`、二叉 `if`/`else`、`break`，
条件里能写比较、与或非、四则、取余、随机、字符串拼接），因为原来那套只能顺序 + 计数循环，
稍微像样一点的程序就写不出来。v1 的程序照样收（`ACCEPTED_VERSIONS`）。表达式一律是
**数据**，由 `ir.py` 自己求值 —— 没有 eval、没有反射，出现没见过的 `expr` 直接拒绝。

积木和 IR 之间是**双向**的（`blocks_ir.js` 的 `irFromWorkspace` / `loadIR`），
所以语音说出来的、AI 生成的程序都能摆回画布让孩子接着改。这条双向性由
`blocks_smoke.py` 钉住：在 Node 里跑**真的 Blockly**（headless），来回转一遍必须一模一样
—— 它真抓到过取余 `%` 写回积木时悄悄变成加号（Blockly 的四则积木里没有取余项）。

指令集：`say/led/move/turn/wait`（叶子）+ `repeat/forever/if_sees`（控制）。
新增一种积木 = `ir.py` 的 `LEAF_OPS/BLOCK_OPS` 加一条 + 解释器加一个分支 + 前端 `OP` 加一项。
`Interpreter` 把每条指令映射到 `tools.dispatch`（真接硬件只改 `tools.py`），`if_sees`
复用 `vision_id.sees()`。

### Studio HTTP/WS 接口

```
GET  /                     单页 SPA
GET  /api/config           能力开关 + 模型名
POST /api/vibe   {text}    语音/文字 → RobotIR（Qwen）
POST /api/ai     {text,ir} AI vibe → RobotIR（DeepSeek，可带当前程序做增量修改）
POST /api/run    {ir,speed}本机解释执行，返回整段轨迹
GET  /api/run/ws           流式执行：逐步回推、前端积木高亮
POST /api/vision/identify  识别当前画面主体身份
GET  /frame.jpg /stream.mjpg 与 8081 同一份实时画面
POST /api/finetune/start|stop|ingest, GET /api/finetune/status, GET /api/finetune/ws
GET  /api/twin/meta        数字孪生：模型/关节/舵机映射/当前姿态
POST /api/twin/source|camera|joints|restart
GET  /twin.jpg /twin.mjpg  MuJoCo 实时渲染
GET  /api/deploy/list      能挑哪些权重（内置 / 以前训好的 / 刚训出来的）
POST /api/deploy/load      {path} 点了才加载（这里才第一次碰 torch）
POST /api/twin/start|stop  按需拉起/停掉 MuJoCo 渲染器
POST /api/detect/heartbeat {armed,locked} 页面心跳；/api/detect/release 离开即恢复原图
POST /api/detect/read      让基模读一次矫正靶面上的数字
GET  /detect/annotated.mjpg /detect/rectified.mjpg /detect/rectified.jpg
POST /api/report/generate  {window_minutes?,note?} 生成评价报告并落盘
GET  /api/report/list  /api/report/get?id=
```

没配对应模型 key 时，各入口**自动回退到本地启发式/演示占位**，保证离线也能给评委演示。
模型微调的真实对接口子已留好：`finetune.py::ingest_dataset`（外部服务传入目标图片）+
把 `_train_loop` 换成真实训练 API 的推流即可，前端与事件协议不变。

冒烟测试：`uv run python studio_smoke.py`（离线，覆盖 IR 校验/解释器/启发式/微调/HTTP 路由/
数字识别开关/评价报告/数字孪生换算与渲染）。

### 🧠 YOLO 部署：挑一个模型装上，看它现在能认出什么

训练完的下一个问题是「能不能用」。这一页把能挑的权重列在一起：

    vision/weights/*.pt                  内置的（yolov8n/s/m/x）和以前训好的（student_v3 那批）
    data/finetune_runs/*/train/weights/  **刚在「模型微调」页训出来的**，带着 mAP50、
                                         用了多少张、多少轮 —— 挑模型时最想知道的就是这个

**点了「加载」才加载。** 这是这一页的核心规矩，不是优化：加载一个 YOLO 要碰 torch、
占显存、起步几秒。开机就读进去意味着没人看这一页时也在占着显卡（数字孪生和训练正好
也要那块卡），而且**没装 torch 的机器会因此起不来** —— 而这台机器上别的功能一样都不
需要它。所以 `load()` 之前一行 torch 都不 import，列权重、看状态都只是读文件名。
`deploy_smoke.py` 用 `sys.modules` 把这条规矩钉住了。

加载时会**顺手预热一次**（拿一张 64×64 的黑图跑一遍）：第一次推理要建 CUDA 上下文、
编 cuDNN 算子，实测 4 秒多。不预热的话这 4 秒会落在"加载完之后的第一帧"上——页面显示
已加载、画面却几秒不动，看着像卡死。用户是点了「加载」在等的，这笔时间就该算在这儿。

接口：`GET /api/deploy/list|status`、`POST /api/deploy/load {path}|unload|config`、
`GET /deploy/annotated.mjpg`。自检：`uv run python deploy_smoke.py`。

> **原来这一页是「数字识别」**（YOLO 框选靶面 + 透视矫正 + 停在这页时把送基模的画面
> 换成矫正结果）。那条后端链路还在（`detect/` + `processors/detect_swap.py`，
> `DETECT_ENABLED` 照常控制，检测结果照常上 8081 仪表盘），但**没有页面入口了** ——
> 而"顶替原图送基模"是靠页面心跳触发的，所以那个替换现在不会再发生。要把它找回来
> 得加回一个页面（或者一个别的心跳来源）。

### 🧬 数字孪生：舵机协议驱动 MuJoCo

```
板子 ──READALL all──▶ raw 0..1000 ──(raw-neutral)×0.24°×direction──▶ MuJoCo qpos ──▶ JPEG ──▶ 网页
   src/link.rs 文本口      robot_link.py        mtw/config/robot.mtw.yaml        mujoco_stream.py
```

* **渲染跑在 mtw 自己的 venv**（`mujoco` 装在那儿的 `sim` 组），server 不引入这个依赖：
  `mtw/scripts/mujoco_stream.py` 是一个常驻子进程，stdin 收 JSON 行、stdout 吐 JPEG 帧，
  沿用 `pos_studio.py` 已有的"用 mtw 解释器跑命令"那套做法。
* **映射的唯一事实**是 `mtw/config/robot.mtw.yaml`（8091 关节审阅页和远程调试页共用的那份），
  按 `servo_id` 取零位与方向；再拿 `config/joint_mapping.json` 交叉校验，
  两边打架时以 yaml 为准并打一条 warn。
* 只做**运动学**（`mj_forward`），不跑物理——这是"把舵机当前姿态照着摆出来"的镜像视图，
  跑 `mj_step` 模型会自己倒下去。
* 姿态来源三选一：`live`（跟随真板子）/ `manual`（网页拖滑条，无板演示用）/ `hold`（冻结）。
  读不到板子时**保持上一姿态并如实标状态**，不拿假数据冒充实机。
* 实测 480×360 一帧约 90 ms（RTX 4060 Laptop），出帧稳定在 ~10 fps；
  拖动画面转视角、滚轮缩放的相机参数会搭在下一次渲染请求里一起下发（不额外往返）。

### 📊 评价报告

`studio/report.py` 分成界限清楚的两半：

* `SessionRecorder` —— 订阅事件总线，把「孩子说了什么 / 机器人怎么回 / 编了几次程序 /
  触发了哪些动作 / 识别了什么」记成结构化证据。**只记录不判断**，没有模型也有完整证据。
* `ReportBuilder` —— 先算客观指标（轮次、字数、提问数、参与时长、检测命中率…），
  再交给模型写评语与建议。**没配 key / 模型出错时不空着**：本地按同一份指标给出
  确定性评分（`engine="local"`），页面上如实标注来源，绝不把兜底冒充成模型输出。

五个维度固定顺序（前端雷达图靠它）：表达交流 / 好奇提问 / 动手创造 / 观察发现 / 专注坚持。
报告落盘到 `REPORT_DIR`（默认 `data/reports/`），一份一个 JSON，可回看、可导出、可打印成 PDF。

### 🧠 教学可视化 —— 把「体内正在发生什么」画出来

`teach.py` 把整个系统摊成五层的静态拓扑（板载固件 / 传输 / 上位机流水线 / 认知与调度 /
应用与教学，39 个盒子、47 条边），每个盒子配一句给小朋友的解释，每条边配一句"这里流的是什么"。
运行时它做三件事：**哪个盒子在动**、**边上有数据在跑**、**每个任务什么时候开始跑了多久**。

**它不产生任何新行为，只重新组织已经发生的事**：薄层本来就在往总线上报
`bus.log(level, source, msg)`，而 `source` 正好就是流程图上的盒子。所以订阅一次总线，
**既有薄层一行代码都不用改**就会在图上亮起来。新写的代码（K 帧、跟踪）再用
`teach.trace()` / `teach.task()` 补更细的粒度。

> 反过来说：**图上不亮不等于功能没接**，也可能是那一层压根不打日志。所以每个节点都带
> `sources`，页面上点开能看到"我在听哪几个来源" —— 排查时第一个要回答的就是这个。

「讲解演练」按钮（听见 / 看见 / 回答 / 动起来 / 学会）会把一条链路当着人的面走一遍，
页面上标着这是演练、不是实时数据。没有硬件时它也是一个自检：五条链路上的节点必须都真实存在。

接口：`GET /api/teach/graph`（静态拓扑）、`/api/teach/snapshot`（当前状态 + 最近时间线）、
`/api/teach/ws`（实时事件流）、`POST /api/teach/walkthrough {name}`。
自检：`uv run python teach_smoke.py`。

### 🎞️ K 帧编排 —— 帧级的动作制作

「动作编排」那页做的是**姿态级**的事（先 capture 存姿态，再把姿态名拼成序列）；这一页做的是
**帧级**的：时间轴上一颗颗关键帧，每颗都能拖时间、改单个关节、复制、插值、删掉，改完立刻
预演和下发。两条路**写的是同一批文件**（`mtw/data/sequences/*.json`），所以 mtw 的 CLI、
动作库、AI 的 `play_sequence` 看到的都是同一份东西。

```
摆关键帧 ──▶ 逐帧校验 ──▶ 存成 MotionSequence ──▶ 线性插值预览
                                  │                    │
                                  ▼                    ▼
                          GPR 拟合平滑（mtw venv）  时间轴曲线（细线=插值，粗线=平滑）
                                  │
                                  ▼
                          mtw 安全校验 ──▶ 回放（干跑 / 真发给板子，逐帧走时间轴）
```

* **校验不过就整段拒绝写**：位置要在**这个关节自己的**安全范围内、帧长在板子能收的区间内、
  关节数和 joint_order 对得上。半段合法的动作文件比没有更糟 —— 放的时候才发现，机器人已经在动了。
* **平滑是拟合，不是画曲线**：GPR 把手摆的关键帧当**带噪观测**重采样出更密的轨迹
  （`mtw/src/motion_token_walker/training/smooth.py`）。前端把平滑前后画在一起，
  让小朋友看见"训练"到底改了什么；返回值里的 `deviation` 是**按时间对齐**算的
  （平滑后帧更密，按下标比没有意义）。
* **干跑（dry-run）一个包都不发**，但时间轴照样走完 —— 没有板子时的演示要的就是这个。

接口：`GET /api/kf/meta|load`、`POST /api/kf/save|delete|capture|preview|smooth|validate|play`、
`GET /api/kf/ws`（回放逐帧推进度）。自检：`uv run python keyframe_smoke.py`。

### 🎯 点选跟踪 —— 点一下，剩下的全自动

```
孩子点一下 ─▶ 分割出物体 ─▶ 起跟踪器 ─┬─▶ 每帧画框，网页看 MJPEG
  (归一化坐标)   SAM2/SAM/OpenCV        ├─▶ 每隔几帧自动存一张 YOLO 样本
                                        └─▶ （可选）机器人转头跟着它
```

* **为什么点一下比拉框好**：拉框要求小朋友知道"框"是什么、还得拖得准；点一下是他本来就会
  做的动作。代价是要一个能从一个点推出整个物体的模型 —— 那正是 SAM 的活。**装不上 SAM 也
  不会没得玩**：退到 OpenCV 的区域生长（mean-shift 平滑 + floodFill，泄漏了再用 grabCut 兜底），
  只是边界糙一些，页面上如实标着用的是哪个后端。
* **网页传的是归一化坐标**：浏览器里那张图的显示尺寸和真实分辨率不一样，传像素必错。
  点偏一点会围着那个点找一圈再试（`info.nudged_px` 会如实标出来）。
* **跟丢要如实报**。判定有三条：跟踪器自己说失败、框跳出自己一个半身位、**框里的东西变了**
  （和选中时的颜色直方图差太远）。第三条是必须的：目标被挡住时 MIL 之类不会报错，只会把框
  **原地钉住**，前两条一点也拦不住。
* **自动攒的数据集就是 YOLO 格式**（`images/` + `labels/` + `classes.txt`，类别名就是孩子起的
  那个），攒够就能到「模型微调」页**真的开训** —— 这条链路上小朋友一行标注也没画过。
* 转头跟随默认**关**（会真的动硬件），用比例控制 + 8% 死区，不然画面一抖就来回甩头。

接口：`GET /api/track/status|dataset`、`POST /api/track/select {x,y,label}|stop|config`、
`GET /track/annotated.mjpg`。自检：`uv run python track_smoke.py`。

### 🎯 模型微调 —— 真的训，训完给得出模型

「点选跟踪」攒的那个目录直接就是这里的输入，一路到底：

```
images/*.jpg + labels/*.txt ──▶ 切 train/val + 写 data.yaml ──▶ ultralytics 在本机
（跟踪自动攒的，没人画过标注）      （固定种子随机划分，不按时间切）      GPU 上真训
                                                                        │
                        网页曲线 ◀── 每轮真实 loss/mAP（trainer 给的） ──┤
                                                                        ▼
                                              best.pt + 在一张训练图上试跑一次
```

* **两个后端，一套事件**：`real`（ultralytics 真训）和 `sim`（造曲线）推的是同一种事件，
  换后端不用改网页。默认 `auto`：数据够、环境齐就真训，否则退回模拟。
* **每条事件都带 `mode`**，页面上标着「真实训练 / 模拟」。分不清这两者的演示比没有演示
  更糟：模拟的曲线永远好看，真训练在 20 张图上该难看就难看 —— 而后者才是这条链路要教的。
* **样本太少直接拒绝**（少于 8 张），并告诉你还差几张。训得出来也没意义，那种模型只会骗人。
* **基础权重从 `vision/weights/` 本地拿**，不让 ultralytics 去网上下 —— 现场可能没网。
* **训完在一张训练图上真预测一次**：「训练完成」四个字太容易糊弄人，能框出来才算数。
* 切分按固定种子随机划分，不按时间取尾巴：跟踪攒的是连续帧，按时间切会让 val 和 train
  几乎一样，mAP 虚高。

接口：`GET /api/finetune/dataset|status`、`POST /api/finetune/start {mode,dataset_dir,epochs,imgsz,batch}|stop`、
`GET /api/finetune/ws`。自检：`uv run python train_smoke.py`（**真训一次**，没有 CUDA 时自动跳过）。

## 架构：薄层，一层一个文件，可替换

```
机器人麦克风 ─TCP 16k─▶ RobotAudioInput ─┐
                                          ├─▶ QwenOmniRealtime ─▶ DownlinkResampler ─▶ RobotAudioOutput ─TCP 16k─▶ 机器人喇叭
局域网摄像头 ─RTSP──▶ CameraProducer ──FrameRateLimiter──JpegEncoder─┘        (24k→16k)
   (1fps 抽帧)          注入流水线         限到 1fps      编码JPEG
                                                                         │
                                                            事件总线(bus) ─▶ Web 仪表盘 (日志+状态)
```

| 薄层 | 文件 | 职责（只做一件事） |
|---|---|---|
| 配置 | `robot_server/config.py` | 全部参数从环境变量集中读取 |
| 接口契约 | `robot_server/interfaces.py` | 可替换层的 Protocol / 自定义帧 |
| 事件总线 | `robot_server/bus.py` | 各层上报日志/状态，仪表盘订阅 |
| **机器人传输** | `robot_server/transports/robot_tcp.py` | min_server 协议：TCP 收/发裸 PCM |
| **摄像头源** | `robot_server/sources/camera_ip.py` | 局域网 RTSP/MJPEG 取流（`camera_base.py` 定接口） |
| 摄像头注入 | `robot_server/processors/camera_producer.py` | 把画面帧注入 pipecat 流 |
| JPEG 编码 | `robot_server/processors/jpeg_encode.py` | 画面→JPEG（≤256KB），并喂帧中转层 |
| 限帧 | `robot_server/processors/frame_rate.py` | 送模型前收口到 1fps |
| **目标检测** | `robot_server/detect/processor.py` + `bvp_detector.py` | 本机 YOLO 框选靶面、取四角做透视矫正 |
| 检测会话 | `robot_server/detect/session.py` | 检测结果的共享态 + "现在要不要换图送模型" |
| **换图送模型** | `robot_server/processors/detect_swap.py` | 检测会话 armed 时，把送基模的那帧换成矫正靶面（当前没有页面入口）|
| **YOLO 部署** | `robot_server/studio/deploy.py` | 挑权重 → 点了才加载 → 实时框 |
| 下行重采样 | `robot_server/processors/resample.py` | 成熟 libsoxr 流式 24kHz→16kHz |
| **回声消除** | `robot_server/processors/aec_webrtc.py` | WebRTC APM：AEC/NS 与双讲全部由成熟引擎处理 |
| 帧中转 | `robot_server/frame_store.py` | 存最新一帧 JPEG，仪表盘由此转发预览 |
| **基模** | `robot_server/services/qwen_omni.py` | DashScope realtime WS（音频+视觉+用户转写） |
| 工具定义 | `robot_server/tools.py` | 机器人动作工具 schema + dispatch 执行 |
| 工具规划 | `robot_server/tool_planner.py` | 用户话→chat 接口带 tools→执行动作 |
| Web 仪表盘 | `robot_server/web/dashboard.py` + `index.html` | 实时日志/状态 |
| **数字孪生** | `robot_server/studio/mujoco_twin.py` | 舵机 raw → MuJoCo 关节角，管渲染子进程与帧流 |
| MuJoCo 渲染器 | `mtw/scripts/mujoco_stream.py` | 常驻离屏渲染（跑在 mtw 的 venv 里） |
| **评价报告** | `robot_server/studio/report.py` | 证据采集（只记录）+ 评价生成（模型/本地兜底） |
| **教学可视化** | `robot_server/teach.py` | 订阅总线 → 五层流程图 + 调度时间线（纯观察，不改行为） |
| **K 帧编排** | `robot_server/studio/keyframe.py` | 关键帧读写/校验/插值/GPR 拟合/回放下发 |
| **点选跟踪** | `robot_server/track/`（segment / tracker / session） | 点 → 框 → 逐帧跟 → 自动攒数据集 |
| 画面分发 | `robot_server/processors/frame_tap.py` | 把画面顺手分给跟踪 / YOLO 部署，帧原样透传 |
| **mock 板子** | `mock_board.py` | 把两块板整个演出来（上行推流 + 下行答话 + 舵机姿态） |
| 总装 | `robot_server/app.py` | 把上面接成流水线并启动 |

要换某一层（比如换成 USB 摄像头、换个基模、换传输协议），**只改对应那一个文件**，
满足 `interfaces.py` 的契约即可，其它层不动。

## 所有中间转换都在薄层里

| 转换 | 在哪 | 为什么 |
|---|---|---|
| 摄像头 → 1fps | `frame_rate.py` | Qwen 视频推荐 1fps |
| 画面 → JPEG ≤256KB | `jpeg_encode.py` | `input_image_buffer.append` 只收 JPEG |
| 上行 PCM → base64 | `qwen_omni.py` | `input_audio_buffer.append` |
| 模型 24kHz → 板子 16kHz | `resample.py` | 板子喇叭固定 16k（min_server 协议） |

上行音频（板子麦克风 16k/mono/pcm16）正好是 Qwen realtime 要求的格式，直接透传。

## 运行（uv）

```bash
cd server
uv sync                         # 建 venv、装依赖
cp .env.example .env            # 填 DASHSCOPE_API_KEY 和 CAMERA_URL
uv run robot-server             # 启动
```

启动后：

* 机器人固件连到 `本机IP:9100`（同 `min_server`，固件不用改）。
* 浏览器打开 `http://本机IP:8081` 看实时日志与状态（默认 8081，避开常被占用的 8080）。
* 摄像头 URL 支持 `rtsp://…` 或 `http://…/mjpeg`。没有摄像头时设 `CAMERA_ENABLED=false`。

### 不接硬件先跑通音频链路

沿用 `../min_server/sim_board.py` 当作机器人模拟器（它就说 min_server 协议）：

```bash
# 终端 1
uv run robot-server
# 终端 2（模拟板子：发 440Hz 当麦克风，收下行当喇叭）
cd ../min_server && uv run sim_board.py --host 127.0.0.1 --port 9100
```

## 工具调用（tool call）的特殊处理

实测发现：**realtime omni 语音链路不支持 function-call**（`session.update` / `response.create`
里的 `tools` 字段被静默忽略）。因此采用**混合架构**：

* 语音+视觉实时对话 → realtime WS（`qwen_omni.py`）
* 动作/工具规划 → **OpenAI 兼容 chat 接口 + `qwen3-omni-flash`**（实测支持 `tool_calls`）

流程：realtime 开启用户语音转写 → 每句用户话转写文本喂给 `tool_planner` → 调 chat 接口带
tools → 命中则 `tools.dispatch` 执行机器人动作。语音链路照常自然口头回应，工具链路并行执行动作，
两者不冲突。要真正驱动硬件，只改 `tools.py::dispatch`。

## 打包

两个脚本，给的是两种人：

```bash
uv run python package.py             # core：给别人（同事/评委/另一台开发机），~0.7 MB
uv run python package.py --tier full # 再加检测权重和孪生模型
uv run python package_data.py        # onsite：给现场那台机器，~1.1 GB
uv run python package_data.py --slim-runs --no-weights   # 想小一点
```

| | `package.py` | `package_data.py` |
|---|---|---|
| `.env` | **不带**，只给 `.env.example` | **带**（真的 API Key） |
| `data/`（孩子存的程序、训练产物、跟踪的图） | 不带 | 带 |
| 打完扫密钥 | 扫，命中就不出包 | 不扫 —— 带密钥正是它的目的 |
| 落地之后 | 要先填 key | 解开 → `uv sync` → 就是打包那台机器的样子 |

所以 **onsite 那个包不能外发**，名字里的 `onsite` 和包内 README 顶上的警告都是为了这个。

两个包都**不含 `.venv`**（本机绝对路径 + 本机架构的二进制，拷过去必坏），目标机
`uv sync` 按 `uv.lock` 重建。打出来的东西在 `server/dist/`（已 gitignore）。

## 测试

**没有 ESP32-S3 也能跑完**：板子被整个演出来了（`mock_board.py`），见
[`../docs/testing-without-hardware.md`](../docs/testing-without-hardware.md)。

```bash
uv run python run_all_tests.py       # 板子侧 + 服务端，22 个用例，约 4 分钟，全绿
uv run python run_all_tests.py --list        # 有哪些、各自覆盖什么
uv run python run_all_tests.py --only track -v
uv run python run_all_tests.py --online      # 再加上要 API key / 真摄像头的
uv run python run_all_tests.py --with-cargo  # 再加上固件编译检查

uv run python offline_demo.py        # 无硬件整机演示：网页那一整套真的跑起来
uv run python mock_board.py          # 只起两块 mock 板子（配合 uv run robot-server）
```

单跑某一份：

```bash
uv run python smoke_test.py        # 离线：薄层组装/重采样/总线/仪表盘
uv run python mock_board_smoke.py  # 离线：两块 mock 板子的协议闭环（上行/下行/回读/工具链）
uv run python teach_smoke.py       # 离线：教学可视化的拓扑、总线映射、调度时间线
uv run python keyframe_smoke.py    # 离线：K 帧全链路（含真跑 GPR 拟合、回放到 mock 板子）
uv run python track_smoke.py       # 离线：点选跟踪（分割、跟住、跟丢、攒数据集、转头）
uv run python blocks_smoke.py      # 离线：积木 ⇄ RobotIR 来回转（Node 里跑真 Blockly，headless）
uv run python full_smoke.py        # 在线：①收音频 ②发音频 ③发图片 ④工具调用（真调基模）
uv run python camera_test.py       # 在线：真实摄像头 → 薄层 → 基模视觉描述
uv run python integration_test.py  # 在线全功能闭环：模拟板子 + 真实摄像头经真实 pipeline 跑通
```

板子侧（不需要板子）：

```bash
python ../tools/host_check.py              # UVC/UAC 协议模块用 x86 rustc 真跑单测
python ../tools/check_protocol_mirror.py   # MR v1 三份定义（Rust/C/Python）逐项对齐
python ../tools/check_pins.py              # GPIO 冲突
```

`full_smoke.py` 会在 `test_assets/` 下缓存一段合成语音与测试图；`camera_test.py` 会把
摄像头真实画面存成 `test_assets/camera_real_*.jpg`，可人工核对模型描述是否属实。

### 摄像头

实际接的是 **Yahboom ESP32-S3 AI 板（GC2145 传感器，固件 AI_V1.5.2）**：
`http://10.39.145.45:81/stream`（`multipart/x-mixed-replace`，320×240 JPEG）。
OpenCV 的 `VideoCapture` 可直接打开，无需额外代码。

⚠️ **分辨率被固件硬锁在 320×240，改不了**（已彻底验证，别再浪费时间试）：
* 网页 `http://<ip>/` 上的 Resolution 下拉框是标准 CameraWebServer 的遗留 UI，**不起作用**。
* `/control?var=framesize&val=N` 对 **0~13 全部值**都返回 200，但 `/capture` 实测**始终 320×240**
  （连 96×96 都不生效）→ GC2145 驱动的 framesize setter 是空实现。
* 同接口设 `special_effect` 直接返回 500，佐证该传感器的 setter 基本没实现。
* 串口（COM7，CH340）命令表（从固件 dump 中提取）只有 WiFi/按键相关，**无分辨率命令**：
  `sta_ssid/sta_pd/sta_ip/ap_ssid/ap_pd/ap_ip/wifi_reset/wifi_ver/key_*`。
* 根因：该固件跑板载 esp-dl AI 模型（颜色识别/人脸/二维码），输出格式硬编码 `$000,000,320,240,#`。
* 提高分辨率只能换固件 —— **用户已明确禁止烧录**。

因此 `CAMERA_JPEG_QUALITY=92`（而非默认省体积的 70）：分辨率既然提不了，就不要再靠二次压缩
丢细节；320×240 下 q92 约 19KB，离 256KB 上限极远。实测模型描述准确。
换摄像头只改 `CAMERA_URL`；换取流方式只改 `sources/camera_ip.py`。

**三级帧率**（满速抓流 → 预览 → 模型）：
* 取流线程**满速排空**（`camera_ip.py` 后台线程持续 `read()`，只留最新帧）——
  消灭 OpenCV/TCP 缓冲积压带来的秒级画面滞后，任何时刻拿到的都是"现在"；
  实际抓帧速率上报在 `camera.grab_fps` 状态里。断流自动重连。
* `CAMERA_PREVIEW_FPS`(默认5)：编码 + 仪表盘预览的节拍；
* `CAMERA_FPS`(默认1)：`FrameRateLimiter` 在送模型前收口到 1fps（Qwen 推荐）。
实测（20fps 本地假摄像头过真实流水线）：抓流 16fps / 预览 5.2fps / 送模型 0.90fps。

**仪表盘预览走后端转发**（不直连摄像头）：`JpegEncoder` 把编码好的帧写入
`frame_store.py`，仪表盘提供 `/frame.jpg`（快照）和 `/stream.mjpg`（MJPEG，预览帧率）。
浏览器只连后端 —— 不占 ESP32-CAM 有限的并发连接，多开页面无压力；预览帧与送模型
帧来自同一条编码流（模型收到的是其中 1fps 的子集）。

## 回声消除（WebRTC APM）

喇叭放模型语音→同板麦克风采回→VAD 误判用户说话→自问自答/工具误触发。
现在唯一实现是 `processors/aec_webrtc.py` 对成熟 WebRTC Audio Processing Module
的薄适配：下行 PCM 直接进入 `ProcessReverseStream`，上行 PCM 直接进入
`ProcessStream`。本项目仅按 WebRTC 要求把裸 PCM 拼成 10ms 帧，并从 TCP 下行
播放计划提供官方定义的 stream delay；不再包含自研自适应滤波、包络互相关、
残余回声能量门、闭麦门控、本地 VAD 或可调过滤阈值。

WebRTC APM 内部负责 AEC、残余回声抑制、噪声抑制和双讲。上行不会在机器人说话时
被闭麦，因此 Qwen 的 `server_vad` 仍可检测用户插话；`speech_started` 继续发送
`StartInterruptionFrame`，冲刷旧回复音频，完整保留原有 **barge-in**。

当前 ESP32-S3 固件已在板端使用官方 ESP-SR，并以最终 TX DMA PCM 作为
reference，因此服务端默认 `AEC_ENABLED=false`，避免对板端 clean PCM 二次处理。
只有旧固件或模拟客户端仍上传 raw mic 时才设置 `AEC_ENABLED=true` 使用 WebRTC APM；
没有实现选择和 DSP 调参入口。

## 机器人身份认知（8083 可配）

机器人以**儿童辅助机器人**身份自我认知（`personalization.py::identity_prompt`）：
名叫「小伴」（可改）、明确自己是实体机器人（摄像头/麦克风/喇叭/可移动）、
不假装人类、身份自称一致、不知道就诚实说、孩子安全情绪第一。
最终 instructions = 【你的身份】 + 基础能力提示词 + 【家长定制】。
家长端 8083「提示词定制」页新增 **机器人身份认知** 卡片：改名字、
自定义身份文本（支持 `{name}` 占位；留空回内置默认），保存即热生效。

## 备注

* Qwen realtime 单会话上限约 120 分钟、会自动断；`qwen_omni.py` 里可加重连。
* 服务端 VAD（`server_vad`/`semantic_vad`）负责断句，本地无需 VAD。
* 送图片前缓冲区需**先有音频**（部署限制：`append image before append audio` 会报错）。
  注意摄像头会先于机器人就绪，此时没有音频 —— `qwen_omni.py` 用 `_audio_sent` 闸门在
  首个音频到达前丢弃画面帧（状态里可看 `camera.skipped_no_audio`），断线重连会重新上闸。
* `resample.py` 直接使用 libsoxr 的流式默认质量；打断时重置其内部历史，旧回复不会泄漏。
