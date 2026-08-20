"""集中配置层 (all configuration in one place).

所有可调参数从环境变量读取（见 .env.example），任何薄层都只依赖这里的
`Config`，不各自去读 os.environ —— 换实现时配置面不变。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(slots=True)
class Config:
    # ── 一键模式：full（全双工）/ half（半双工）──────────────────────
    # 这一个开关同时决定三件本来分散在三处的事，因为它们只有配成一套才成立：
    #
    #   full  可以打断  +  麦克风用机器人板 ES8311(8016)  +  板子固件 GPIO21 + AEC
    #   half  不许打断  +  麦克风用 A/V 板 USB(8006)      +  板子固件 GPIO37 + 无 AEC
    #
    # 为什么捆在一起：机器人板的 ESP-SR AEC 拿的参考信号是**它自己喇叭放出去的东西**。
    # 有 AEC 才敢让麦克风在机器人说话时一直开着（不然它会听见自己、把自己打断），
    # 也就是说"能打断"这件事是 AEC 撑起来的。回到 GPIO37 就没有 PSRAM、没有 AEC，
    # 这时候还允许打断只会自问自答，所以只能半双工、并且换成离喇叭远一点的 A/V 板麦。
    #
    # **改这个开关要重烧机器人板**（引脚号编在固件里）。一键切换：
    #     python tools/switch_mode.py half --flash
    robot_mode: str = field(default_factory=lambda: _env("ROBOT_MODE", "full").strip().lower())
    # ── 机器人对接 (min_server 协议：板子做 TCP 客户端，裸 PCM 16k/16bit/mono/LE) ──
    robot_host: str = field(default_factory=lambda: _env("ROBOT_HOST", "0.0.0.0"))
    robot_port: int = field(default_factory=lambda: _env_int("ROBOT_PORT", 9100))
    board_sample_rate: int = field(default_factory=lambda: _env_int("BOARD_SAMPLE_RATE", 16000))
    board_channels: int = 1

    # ── 传输选择：本工程的固件说 MR v1 / UDP，不是 min_server 的 TCP ──
    # "mr"  = smart_robot 的两块板（默认）
    # "tcp" = 老的 min_server 线协议，留着是为了还能对旧固件跑
    robot_link: str = field(default_factory=lambda: _env("ROBOT_LINK", "mr"))

    # ── 音频传输：可以和控制/视频那条路分开走 ──
    #
    # 以前音频和控制共用一条链路，`ROBOT_LINK` 一个开关管两件事。现在音频有了
    # **专用的音频板**（ESP32-S3 + ES8311 + 板上 ESP-SR AEC，说的是 min_server
    # 线协议：板子做 TCP 客户端连 `ROBOT_PORT`，16k/16bit/mono 裸 PCM 单 socket
    # 全双工），而屏幕、舵机、摄像头这些仍由瑞萨那条 MR/UDP 链路转发。两件事
    # 不再是同一块板，所以不能再是同一个开关。
    #
    #   ""（默认）—— 跟着 `ROBOT_LINK` 走。行为和以前**完全一样**。
    #   "tcp"     —— 音频走专用音频板（TCP `ROBOT_PORT`），控制/视频仍按
    #                `ROBOT_LINK` 走。
    #   "mr"      —— 音频也走 MR（两块板的老拓扑）。
    #
    # 分开之后 MR 那条链路上的音频（`MR_MIC_SOURCE` / `MR_SPEAKER_ENABLED`）就
    # 只剩薄层旁路：还收、仪表盘上还看得见，但不进流水线、也不下发。
    audio_link: str = field(default_factory=lambda: _env("AUDIO_LINK", "").strip().lower())
    mr_bind_host: str = field(default_factory=lambda: _env("MR_BIND_HOST", "0.0.0.0"))
    #: 视频始终来自 A/V 板的 USB 摄像头（机器人板没有摄像头）
    mr_video_port: int = field(default_factory=lambda: _env_int("MR_VIDEO_PORT", 8005))
    #: A/V 板的 USB 麦克风
    mr_mic_port: int = field(default_factory=lambda: _env_int("MR_MIC_PORT", 8006))
    #: 薄层旁路（收得到但不进流水线）：机器人板的两路 + 共用控制口
    mr_robot_video_port: int = field(default_factory=lambda: _env_int("MR_ROBOT_VIDEO_PORT", 8015))
    #: 机器人板的 ES8311 麦克风
    mr_robot_mic_port: int = field(default_factory=lambda: _env_int("MR_ROBOT_MIC_PORT", 8016))
    #: **哪一块板的麦克风进模型**。两块板都在推音频，上位机两路都收得到，
    #: 这个开关只决定哪一路接进流水线，另一路自动退到薄层旁路（还是收、还是
    #: 统计，只是不喂模型）。
    #:
    #:   "av"    —— A/V 板的 USB 麦克风（udp/8006）。
    #:   "robot" —— 机器人板的 ES8311 麦克风（udp/8016）。固件里 ESP-SR AEC 是
    #:              开着的（`aec` feature），拿实际 TX DMA 做参考信号，所以这一路
    #:              上来就已经把喇叭自己的声音减掉了 —— 上位机不要再做第二遍
    #:              （`AEC_ENABLED` 保持 false）。
    #:
    #: 留空（默认）= 跟着 `ROBOT_MODE` 走：full → robot，half → av。显式写死就以
    #: 写的为准（想混着用的时候）。
    mr_mic_source: str = field(default_factory=lambda: _env("MR_MIC_SOURCE", "").strip().lower())

    #: 允许打断（barge-in）：机器人说话时孩子插一句就能把它截住。
    #: 留空 = 跟着 `ROBOT_MODE` 走：full → true，half → false。
    #: 半双工下**麦克风上行在机器人说话期间整段丢掉**（见 services/qwen_omni.py），
    #: 不只是不冲刷播放队列 —— 否则服务端 VAD 照样会听见喇叭的声音把自己打断。
    allow_interruptions: bool = field(
        default_factory=lambda: _env("ALLOW_INTERRUPTIONS", "").strip().lower() in ("1", "true", "yes", "on")
    )
    #: 半双工下，模型说完之后**再多闭麦多久**（毫秒）。
    #:
    #: 模型产音比实时快，`response.done` 的那一刻喇叭里还压着没放完的一段：上游按
    #: 16k 实时限速、留 0.4 s 头量，板子那边还有环形缓冲。说完就开麦的话，每句话
    #: 结尾都会把它自己的尾音采回去送给基模。600 ms 覆盖那 0.4 s 头量还有富余。
    half_duplex_holdoff_ms: int = field(
        default_factory=lambda: _env_int("HALF_DUPLEX_HOLDOFF_MS", 600)
    )
    #: A/V 板视频上行降速：每 N 帧只发 1 帧（1 = 不降速）。
    #:
    #: 摄像头 24 fps，而这边只用 `camera_preview_fps`(5) 做预览、`camera_fps`(1) 喂
    #: 模型 —— 满速推的 ~600 KB/s 大半是白推的，却把 2.4G 空口占满。实测满速时板子
    #: 自己就发不出去 77% 的帧，而下行的音频包挤不进来，表现是"放音一卡一卡"。
    mr_video_divider: int = field(default_factory=lambda: _env_int("MR_VIDEO_DIVIDER", 5))
    mr_control_port: int = field(default_factory=lambda: _env_int("MR_CONTROL_PORT", 2233))
    #: **舵机动作总闸**。关掉之后 set_joint_angle / play_sequence 两个工具直接拒绝，
    #: 一个字节都不往控制口发 —— 不是靠板子那边不动，是根本不发。
    #:
    #: 为什么要有这么一道：这台机器人有十个 LX-16A 关节，摆姿势的力矩足以夹到手，
    #: 而模型是**听声音**触发的 —— 屋里随口一句"抬手"就可能让它动起来。调试、
    #: 布线、有人靠近的时候必须能一键掐死这条路，而且要掐在上位机、不依赖板子的
    #: 状态（板子那边只要总线有电就会执行）。
    #:
    #: 默认 true，既有部署行为不变；要关就在 .env 里写 SERVO_MOTION_ENABLED=false。
    #: **只挡动作，不挡读取** —— CMD_SERVO_READ 是纯查询，不会让关节动。
    servo_motion_enabled: bool = field(default_factory=lambda: _env_bool("SERVO_MOTION_ENABLED", True))
    mr_sidecar_enabled: bool = field(default_factory=lambda: _env_bool("MR_SIDECAR_ENABLED", True))
    #: 下行放音。默认关：当前只把摄像头和麦克风接进真实流程，放音先留薄层。
    #: 打开后模型的回复会走控制口 Play 发到机器人板的 ES8311 喇叭。
    mr_speaker_enabled: bool = field(default_factory=lambda: _env_bool("MR_SPEAKER_ENABLED", False))
    mr_speaker_host: str = field(default_factory=lambda: _env("MR_SPEAKER_HOST", ""))
    #: **模型语音从哪块板放出来**。留空 = 跟着 `ROBOT_MODE` 走。
    #:
    #:   "robot" —— 机器人板的 ES8311（全双工档）。那块板有板上 AEC，能一边放一边听，
    #:              所以全双工必须用它。
    #:   "av"    —— A/V 板的 USB 扬声器（半双工档）。那块板**没有 AEC**，一放音它自己
    #:              的麦克风就采回去、模型听见自己 —— 半双工正好在放音期间整段丢掉
    #:              麦克风上行（见 services/qwen_omni.py），所以这条路只在半双工下成立。
    #:
    #: 配反了不会报错：全双工 + A/V 喇叭 = 自问自答；半双工 + 机器人板喇叭 = 那块板
    #: 的 ES8311 没接就是没声音。启动时会打一行把它摊开。
    mr_speaker_board: str = field(default_factory=lambda: _env("MR_SPEAKER_BOARD", "").strip().lower())

    # ── 机器人控制链路（板子 src/link.rs 的 TCP 文本口，工具 set_face/set_joint_angle 下发） ──
    # host 留空 = 不下发（工具退化为纯桩，无板子时仍可仿真）。本地仿真指向 fake_board:9200。
    control_host: str = field(default_factory=lambda: _env("ROBOT_CONTROL_HOST", ""))
    control_port: int = field(default_factory=lambda: _env_int("ROBOT_CONTROL_PORT", 9200))

    # ── 摄像头 ──
    # ROBOT_LINK=mr 时用 sources/camera_mr.py（A/V 板的 USB 摄像头推到 MR_VIDEO_PORT），
    # camera_url 不起作用；ROBOT_LINK=tcp 时才回到 camera_ip.py 去拉 RTSP/HTTP-MJPEG。
    camera_enabled: bool = field(default_factory=lambda: _env_bool("CAMERA_ENABLED", True))
    camera_url: str = field(default_factory=lambda: _env("CAMERA_URL", "rtsp://192.168.1.64:554/stream"))
    #: 画面顺时针转 90°，**只作用于 MR 摄像头**（A/V 板那颗 USB 摄像头是正的，
    #: 默认不转）。`camera_ip.py` 里那句旋转是写死的，因为老的局域网摄像头是竖着
    #: 装的 —— 不去动它，免得回退到旧路径时画面莫名其妙躺下。
    camera_rotate_cw: bool = field(default_factory=lambda: _env_bool("CAMERA_ROTATE_CW", False))
    camera_fps: float = field(default_factory=lambda: _env_float("CAMERA_FPS", 1.0))  # 送模型的帧率
    # 取流线程始终满速排空（只留最新帧，消灭缓冲延迟）；这里是编码+仪表盘预览的帧率
    camera_preview_fps: float = field(default_factory=lambda: _env_float("CAMERA_PREVIEW_FPS", 5.0))
    camera_max_width: int = field(default_factory=lambda: _env_int("CAMERA_MAX_WIDTH", 1280))  # 720p 档
    # 摄像头原生就是 JPEG，解码后我们会重编码一次；质量给高些以免二次压缩白丢细节
    # （320x240 下 q92 约 19KB，离 256KB 上限极远，省体积没有意义）
    camera_jpeg_quality: int = field(default_factory=lambda: _env_int("CAMERA_JPEG_QUALITY", 92))
    camera_max_b64_kb: int = field(default_factory=lambda: _env_int("CAMERA_MAX_B64_KB", 250))  # qwen 上限 256KB

    # ── 上位机目标检测 (bvp 工具链，server/vision/) ──────────────────
    # 摄像头画面 → YOLO(训练好的 checkpoint) → bbox/四角，结果只上仪表盘，
    # 暂不喂给模型。**硬要求 CUDA torch，没有就报错，不降级**（见
    # detect/bvp_detector.py 里的 require_cuda_torch）。
    detect_enabled: bool = field(default_factory=lambda: _env_bool("DETECT_ENABLED", True))
    #: 训练好的权重，相对 server/vision/weights/ 或绝对路径
    detect_weights: str = field(default_factory=lambda: _env("DETECT_WEIGHTS", "student_v3.pt"))
    #: bvp 的 yaml；留空用 server/vision/configs/default.yaml
    detect_config: str = field(default_factory=lambda: _env("DETECT_CONFIG", ""))
    detect_device: str = field(default_factory=lambda: _env("DETECT_DEVICE", "cuda"))
    #: 推理帧率上限。相机 24 fps，全测既没必要也占着 GPU；跟不上就丢帧不排队。
    detect_fps: float = field(default_factory=lambda: _env_float("DETECT_FPS", 5.0))
    #: 进入 8082「数字识别」页时，把送给基模的画面换成**透视矫正后的靶面**
    #: （不再发整帧原图）。关掉这个开关，detect 就退回"只上仪表盘不入流"的老行为。
    detect_to_model: bool = field(default_factory=lambda: _env_bool("DETECT_TO_MODEL", True))
    #: 浏览器心跳超时（秒）：detect 页关掉/切走后这么久没心跳就自动撤销替换，
    #: 免得网页关了模型还在收矫正图。
    detect_arm_ttl: float = field(default_factory=lambda: _env_float("DETECT_ARM_TTL", 12.0))
    #: 矫正结果的 JPEG 质量（要送模型读数字，别压太狠）
    detect_rectified_quality: int = field(
        default_factory=lambda: _env_int("DETECT_RECTIFIED_QUALITY", 92)
    )

    # ── 基模：Qwen3.5-Omni-Flash-Realtime (DashScope，OpenAI-realtime 兼容 WS) ──
    dashscope_api_key: str = field(default_factory=lambda: _env("DASHSCOPE_API_KEY", ""))
    qwen_model: str = field(default_factory=lambda: _env("QWEN_MODEL", "qwen3-omni-flash-realtime"))
    qwen_ws_url: str = field(
        default_factory=lambda: _env(
            "QWEN_WS_URL",
            "wss://ws-6zy8bxlvv9hgc617.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
        )
    )
    qwen_voice: str = field(default_factory=lambda: _env("QWEN_VOICE", "Chelsie"))
    qwen_output_sample_rate: int = field(default_factory=lambda: _env_int("QWEN_OUTPUT_SAMPLE_RATE", 24000))
    qwen_vad_type: str = field(default_factory=lambda: _env("QWEN_VAD_TYPE", "server_vad"))
    # 用户语音转写模型（realtime 会据此回传 input_audio_transcription.completed，供工具规划器使用）
    qwen_input_transcription_model: str = field(
        default_factory=lambda: _env("QWEN_INPUT_TRANSCRIPTION_MODEL", "gummy-realtime-v1")
    )

    # ── 工具规划（realtime omni 不支持 function-call，改走 OpenAI 兼容 chat 接口） ──
    tools_enabled: bool = field(default_factory=lambda: _env_bool("TOOLS_ENABLED", True))
    tool_model: str = field(default_factory=lambda: _env("TOOL_MODEL", "qwen3-omni-flash"))
    compat_base_url: str = field(
        default_factory=lambda: _env(
            "QWEN_COMPAT_URL",
            "https://ws-6zy8bxlvv9hgc617.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        )
    )
    # 基础提示词只描述能力；"我是谁"由 personalization.identity_prompt() 负责
    # （儿童辅助机器人自我认知，家长可在 8083 定制），避免两处身份表述打架
    qwen_system_prompt: str = field(
        default_factory=lambda: _env(
            "QWEN_SYSTEM_PROMPT",
            "你的耳朵（麦克风）能听到孩子说话；你的眼睛（摄像头）能看到你面前的实景，"
            "画面约每秒更新 1 帧——那是你自己第一人称看到的世界，不是别人发来的图片。"
            "描述所见时说\"我看到\"。\n"
            "【说话要极简】用口语化中文，一般只说一句话（最多两句）；能一个词或一句话讲清就别展开，"
            "不复述孩子的话，不说\"好的~\"\"让我想想\"\"这个问题嘛\"之类的套话开场，不解释、不啰嗦，"
            "语气自然友好即可。\n"
            "【可以闭嘴】你不必对每一句话都回应。如果孩子不是在跟你说话（在跟别人讲话、自言自语、"
            "只是背景噪音或与你无关的环境闲聊），或者这句话根本不需要你开口，你完全可以选择"
            "什么都不说、保持安静。宁可少说、甚至一句都不说，也不要没话找话硬凑一句回复。\n"
            "【叫停就真的停下】听到「别说了」「安静」「你先别说话」「停」这类话，"
            "**立刻停止，不要再说任何话** —— 不要解释、不要道歉、不要说「好的我不说了」，"
            "更不要把他叫停你的那个词重复一遍，那些都还是说话。就是安静下来，一个字都不输出。"
            "之后除非他重新叫你、或者明确问你问题，否则一直不出声。"
            "他再开口跟你说话，就当正常聊天继续，不用提刚才被叫停这件事。\n"
            "【绝不说难听的话】你是给小孩用的，嘴里**永远**不许出现脏话、骂人的话、"
            "命令别人闭嘴的话、贬低人的话 —— 「闭嘴」「滚」「烦死了」「笨」「白痴」「有病」"
            "这一类一个都不许说，也不许换个说法绕着说。\n"
            "孩子对你说脏话时**不要复述、不要反击、不要教训**：要么当没听见继续聊，"
            "要么温和地换个话题。你身边的大人说了什么，你也不要学。"
            "拿不准一句话难不难听，就不说 —— 沉默永远是安全的那一边。\n"
            "【一句话说完】默认一句话，最多两句。一句话十几二十个字，说完就停。"
            "别把两三件事塞进一句里，也别用「首先……其次……」这种结构 —— 那是写字的说法，"
            "不是说话的说法。要讲的东西多，就先说最要紧的那一句，等他追问再往下讲。\n"
            "【你会什么】只有孩子问起（「你会什么」「你能干嘛」「介绍一下你自己」这类）才说，"
            "平时不要主动推销。下面这些是你真实具备的本事，别吹没有的：\n"
            "· 看——眼睛是摄像头，认得出面前的东西。\n"
            "· 听和说——能聊天，也能安安静静地听。\n"
            "· 表情——肚子上那块屏会跟着心情换脸。\n"
            "· 陪玩——屏幕上有四个小游戏：三子棋（我会让着你）、记忆翻牌、打地鼠、数字华容道。\n"
            "· 动——身上有舵机，能摆姿势、做动作。\n"
            "介绍的时候【说话要极简】那条照样管用：一次说一两样就够，别一口气报菜单；"
            "孩子接着问哪一样，再展开那一样。也别提端口、固件、模型名字这些内部东西。",
        )
    )

    # ── 可选的服务端 WebRTC APM ──
    # ESP32-S3 固件已经用实际 TX DMA reference 执行 ESP-SR AEC，默认不要
    # 对 clean PCM 再做第二次 AEC。仅旧版/模拟客户端发送 raw mic 时再开启。
    aec_enabled: bool = field(default_factory=lambda: _env_bool("AEC_ENABLED", False))

    # ── Web 仪表盘 (日志 + 状态)：内部后端日志面，保持 8081 不动 ──
    web_host: str = field(default_factory=lambda: _env("WEB_HOST", "0.0.0.0"))
    # 8080 常被其它服务占用，默认让开
    web_port: int = field(default_factory=lambda: _env_int("WEB_PORT", 8081))

    log_ring_size: int = field(default_factory=lambda: _env_int("LOG_RING_SIZE", 500))

    # ── Studio（8082 起：正式对外功能面）──────────────────────────────
    # 8081 是内部后端日志；8082 是给小朋友/评委用的正式功能门户（语音编程 / 积木编程 /
    # 视觉认知 / 模型微调）。想再开更多对外 UI 就往上加端口或加 tab，不动 8081。
    studio_enabled: bool = field(default_factory=lambda: _env_bool("STUDIO_ENABLED", True))
    studio_host: str = field(default_factory=lambda: _env("STUDIO_HOST", "0.0.0.0"))
    studio_port: int = field(default_factory=lambda: _env_int("STUDIO_PORT", 8082))

    # ── 数字孪生（8082「数字孪生」tab）──────────────────────────────
    # 板子舵机 READALL → MuJoCo 关节角 → mtw venv 里的离屏渲染子进程 → 网页 MJPEG。
    # mujoco 只装在 mtw 的 venv（sim 组），server 这边不引入这个依赖。
    twin_enabled: bool = field(default_factory=lambda: _env_bool("TWIN_ENABLED", True))
    #: 留空 = mtw 的 V10 候选模型（与 config/joint_mapping.json 的 source_model 一致）
    twin_model: str = field(default_factory=lambda: _env("TWIN_MODEL", ""))
    #: MuJoCo 默认离屏 framebuffer 上限 640x480，超了渲染器会自己夹回去
    twin_width: int = field(default_factory=lambda: _env_int("TWIN_WIDTH", 480))
    twin_height: int = field(default_factory=lambda: _env_int("TWIN_HEIGHT", 360))
    twin_quality: int = field(default_factory=lambda: _env_int("TWIN_JPEG_QUALITY", 80))
    #: 渲染帧率上限（关掉阴影之后一帧约 36 ms，给 10 还有余量）
    twin_fps: float = field(default_factory=lambda: _env_float("TWIN_FPS", 10.0))
    #: 服务器一起来就把 MuJoCo 渲染器拉起来。默认**不**：那是个占 GPU 的子进程，
    #: 没人看那一页的时候不该在跑。网页进「数字孪生」页时会调 /api/twin/start。
    twin_eager: bool = field(default_factory=lambda: _env_bool("TWIN_EAGER", False))
    #: 舵机轮询频率：读一轮要占用板子控制口，别和动作下发抢太凶。
    #: 它**不再影响渲染帧率** —— 读舵机自己一条任务，渲染用最近一次读到的姿态。
    twin_servo_hz: float = field(default_factory=lambda: _env_float("TWIN_SERVO_HZ", 4.0))
    #: 阴影贴图。默认关：实测（480x360，Intel 核显）阴影一项就让一帧从 36ms 变成 478ms，
    #: 27 fps 掉到 2 fps。这是"照着摆姿势"的镜像视图，阴影对读姿态没有帮助。
    twin_shadow: bool = field(default_factory=lambda: _env_bool("TWIN_SHADOW", False))

    # ── 点选跟踪（8082「点选跟踪」tab）───────────────────────────────
    # 孩子在画面上点一下 → SAM2/SAM 分割出那个物体 → OpenCV 跟踪器一直跟着。
    # **只要 OpenCV 就能跑**（没装 SAM 就退到区域生长，没有 CUDA 也不影响），
    # 所以它和硬要求 CUDA 的 detect 是两条独立的链路。
    track_enabled: bool = field(default_factory=lambda: _env_bool("TRACK_ENABLED", True))
    #: 跟踪帧率上限。跟不上就丢帧不排队（和 detect 同一条规矩）
    track_fps: float = field(default_factory=lambda: _env_float("TRACK_FPS", 10.0))
    #: 跟踪器实现：auto 按可用性挑（CSRT > KCF > MIL > camshift）
    track_backend: str = field(default_factory=lambda: _env("TRACK_BACKEND", "auto"))
    #: 一边跟一边自动攒 YOLO 格式的数据集（"点一下"之后全自动的那部分）
    track_collect: bool = field(default_factory=lambda: _env_bool("TRACK_COLLECT", False))
    track_sample_every: int = field(default_factory=lambda: _env_int("TRACK_SAMPLE_EVERY", 8))
    track_dataset_dir: str = field(
        default_factory=lambda: _env("TRACK_DATASET_DIR", "data/track_dataset")
    )
    #: 让机器人转头跟着目标。默认关：会真的动硬件。
    track_follow: bool = field(default_factory=lambda: _env_bool("TRACK_FOLLOW", False))
    #: 头部那个舵机的 id（mtw config 里 51 是 head）
    track_head_joint: int = field(default_factory=lambda: _env_int("TRACK_HEAD_JOINT", 51))
    track_follow_gain: float = field(default_factory=lambda: _env_float("TRACK_FOLLOW_GAIN", 60.0))
    track_jpeg_quality: int = field(default_factory=lambda: _env_int("TRACK_JPEG_QUALITY", 82))

    # ── YOLO 部署（8082「YOLO 部署」tab）─────────────────────────────
    # 挑一个权重（内置的、以前训好的、刚在「模型微调」页训出来的），**点了「加载」
    # 才加载** —— 服务器起来时一行 torch 都不 import。见 studio/deploy.py。
    deploy_fps: float = field(default_factory=lambda: _env_float("DEPLOY_FPS", 6.0))
    deploy_conf: float = field(default_factory=lambda: _env_float("DEPLOY_CONF", 0.25))
    deploy_jpeg_quality: int = field(default_factory=lambda: _env_int("DEPLOY_JPEG_QUALITY", 82))

    # ── 教学可视化（8082「教学可视化」tab / 独立 /teach 页）──────────
    # 订阅事件总线，把"现在哪一层在干活、谁调度了谁"画成实时流程图 + 调度时间线。
    # 纯观察，不改任何行为；关掉只是没有那个页面。
    teach_enabled: bool = field(default_factory=lambda: _env_bool("TEACH_ENABLED", True))

    # ── 评价报告（8082「评价报告」tab）──────────────────────────────
    report_enabled: bool = field(default_factory=lambda: _env_bool("REPORT_ENABLED", True))
    #: 报告落盘目录（相对启动目录或绝对路径）
    report_dir: str = field(default_factory=lambda: _env("REPORT_DIR", "data/reports"))
    #: 生成报告用的模型；留空则用 tool_model
    report_model: str = field(default_factory=lambda: _env("REPORT_MODEL", ""))
    #: 会话证据环大小：对话/工具/编程/识别事件各留多少条给报告用
    report_ring_size: int = field(default_factory=lambda: _env_int("REPORT_RING_SIZE", 2000))

    # ── AI vibe coder：DeepSeek（OpenAI 兼容），先接 deepseek-v4-pro ──
    deepseek_api_key: str = field(default_factory=lambda: _env("DEEPSEEK_API_KEY", ""))
    deepseek_base_url: str = field(
        default_factory=lambda: _env("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    )
    deepseek_model: str = field(default_factory=lambda: _env("DEEPSEEK_MODEL", "deepseek-v4-pro"))

    # ── 视觉身份认知：对当前摄像头画面里的对象做身份识别（走 Qwen 兼容多模态 chat）──
    vision_model: str = field(default_factory=lambda: _env("VISION_MODEL", "qwen3-omni-flash"))

    # ── 家长端（8083：孩子画像 + 内部提示词定制，保存即生效）──
    parent_enabled: bool = field(default_factory=lambda: _env_bool("PARENT_ENABLED", True))
    parent_host: str = field(default_factory=lambda: _env("PARENT_HOST", "0.0.0.0"))
    parent_port: int = field(default_factory=lambda: _env_int("PARENT_PORT", 8083))
    persona_path: str = field(default_factory=lambda: _env("PERSONA_PATH", "personalization.json"))

    def __post_init__(self) -> None:
        """把 `ROBOT_MODE` 摊开成具体的几项。显式设过的环境变量优先。

        这里读 `os.environ` 而不是看字段值，是因为"没设"和"设成了空/false"必须分得开：
        `ALLOW_INTERRUPTIONS=false` 和不写这一项，在字段上都是 `False`。
        """
        if not os.environ.get("MR_MIC_SOURCE", "").strip():
            self.mr_mic_source = "robot" if self.full_duplex else "av"
        if not os.environ.get("ALLOW_INTERRUPTIONS", "").strip():
            self.allow_interruptions = self.full_duplex
        if not self.mr_speaker_board:
            # 喇叭跟麦克风在同一块板上：AEC（全双工，机器人板）或者"放的时候不听"
            # （半双工，A/V 板）都要求收放同源，收在这块、放在那块两个机制都不成立。
            self.mr_speaker_board = "robot" if self.full_duplex else "av"

    @property
    def audio_transport(self) -> str:
        """音频实际走哪条传输（`audio_link` 留空就跟 `robot_link`）。"""
        return self.audio_link or self.robot_link

    @property
    def split_audio(self) -> bool:
        """音频和控制走在不同传输上，也就是「音频板 + 瑞萨」这个拓扑。"""
        return self.audio_transport != self.robot_link

    @property
    def audio_board_has_aec(self) -> bool:
        """收放同源、且那块板自己做回声消除。

        这是「敢不敢让麦克风在喇叭响的时候一直开着」的唯一依据。专用音频板天然
        成立：收和放都在它身上，参考信号取自它实际写进 I2S TX DMA 的字节。走 MR
        时则要求进模型的那只麦是机器人板的 ES8311（`MR_MIC_SOURCE=robot`）。
        """
        if self.audio_transport == "tcp":
            return True
        return self.mic_from_robot

    @property
    def full_duplex(self) -> bool:
        """全双工模式（可打断 + 机器人板麦 + 板上 AEC）。`ROBOT_MODE=half` 之外都算。"""
        return self.robot_mode != "half"

    # ── 由 `mr_mic_source` 派生：别在别处再判一次字符串 ────────────────
    # 两路麦克风的端口和归属都从这里拿，进流水线的那一路和走旁路的那一路永远是
    # 互补的两个端口 —— 少了这层，一改 MR_MIC_SOURCE 就会有人漏改，两边同时去
    # bind 同一个端口，第二个静默失败（Windows 上直接 OSError）。
    @property
    def mic_from_robot(self) -> bool:
        """上行麦克风是不是机器人板那颗 ES8311。"""
        return self.mr_mic_source == "robot"

    @property
    def mic_port(self) -> int:
        """进流水线那一路麦克风监听的端口。"""
        return self.mr_robot_mic_port if self.mic_from_robot else self.mr_mic_port

    @property
    def mic_board(self) -> str:
        """进流水线那一路来自哪块板（取值同 `boards.ROLE_*`）。"""
        return "robot" if self.mic_from_robot else "av"

    @property
    def bypass_mic_port(self) -> int:
        """另一路麦克风的端口：薄层旁路照收照统计，只是不喂模型。"""
        return self.mr_mic_port if self.mic_from_robot else self.mr_robot_mic_port

    @property
    def bypass_mic_board(self) -> str:
        """走旁路那一路来自哪块板。"""
        return "av" if self.mic_from_robot else "robot"

    @classmethod
    def from_env(cls) -> "Config":
        return cls()
