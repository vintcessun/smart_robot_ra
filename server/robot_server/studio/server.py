"""Studio 服务器（8082 正式对外功能门户）。

与 8081 后端日志仪表盘并列、独立一个 aiohttp app，共享同一个事件总线与 FrameStore
（所以视觉认知复用后端正在抓的实时画面，所有动作也照样打到 8081 的日志里）。

路由分区：
  GET  /                       单页 SPA（概览 / 语音编程 / 积木编程 / 视觉认知 / 模型微调 …）
  GET  /api/config             对外配置（能力开关、模型名）
  GET  /healthz
  POST /api/vibe               {text} 语音/文字 → RobotIR（Qwen）
  POST /api/ai                 {text, ir?} AI vibe → RobotIR（DeepSeek）
  POST /api/run                {ir, speed?} 本机解释执行，返回整段轨迹（非流式）
  GET  /api/run/ws             流式执行：客户端发 {ir, speed}，逐步回推高亮
  GET  /api/studio/ws          **机器人 -> 网页**：模型调 show_page 时推 {page, reason}
  POST /api/vision/identify    识别当前画面主体身份
  GET  /frame.jpg              当前帧快照（与 8081 同一份）
  GET  /stream.mjpg            MJPEG 预览
  POST /api/finetune/start|stop|ingest, GET /api/finetune/status, GET /api/finetune/ws
  ── 数字孪生（舵机 → MuJoCo → 网页）──
  GET  /api/twin/meta          模型/关节/舵机映射/当前姿态
  GET  /twin.mjpg /twin.jpg    MuJoCo 实时渲染
  POST /api/twin/source|camera|joints|restart
  POST /api/twin/start|stop    **按需拉起/停掉渲染器**（默认不在服务器启动时跑）
  ── YOLO 部署（挑权重 → 点了才加载 → 实时框）──
  GET  /api/deploy/list        能挑哪些权重（内置 / 以前训好的 / 刚训出来的）
  GET  /api/deploy/status      现在加载着谁、跑得怎么样
  POST /api/deploy/load        {path} **这里才第一次碰 torch**
  POST /api/deploy/unload|config
  GET  /deploy/annotated.mjpg  画好框的实时画面
  ── 数字识别（YOLO 框选矫正 → 顶替原图送基模）──
  GET  /api/detect/status      检测状态 + 是否正在替换送模型的画面
  POST /api/detect/heartbeat   {armed, locked} 页面心跳（进入该页即开始替换）
  POST /api/detect/release     离开该页，立刻恢复原图
  POST /api/detect/read        让基模读一次矫正靶面上的数字
  GET  /detect/annotated.mjpg /detect/rectified.mjpg /detect/rectified.jpg
  ── 评价报告 ──
  POST /api/report/generate    {window_minutes?, note?} 生成一份并落盘
  GET  /api/report/list        历史报告
  GET  /api/report/get?id=     回看某一份
  ── 使用说明书 ──
  GET  /guide                  纯静态一页（tab 里用 iframe 嵌），不请求任何接口
  ── 教学可视化（实时流程图 + 调度时间线）──
  GET  /teach                  独立页（tab 里也是它，用 iframe 嵌）
  GET  /api/teach/graph        静态拓扑：五层、节点、边
  GET  /api/teach/snapshot     当前每个节点的状态 + 最近的时间线
  GET  /api/teach/ws           实时事件流
  POST /api/teach/walkthrough  {name} 把一条链路当面走一遍（无硬件也能看）
  ── K 帧编排 ──
  GET  /keyframe               独立页
  GET  /api/kf/meta            关节表 + 现有动作 + 限位
  GET  /api/kf/load?name=      读成时间轴上的关键帧
  POST /api/kf/save|delete|capture|preview|smooth|validate|play
  GET  /api/kf/ws              回放时逐帧推进度
  ── 点选跟踪 ──
  GET  /track                  独立页
  GET  /api/track/status       状态 + 框 + 轨迹
  POST /api/track/select       {x, y} 归一化坐标，点一下就框选并开始跟
  POST /api/track/stop|config
  GET  /api/track/dataset      自动攒的数据集有多少张
  GET  /track/annotated.mjpg   带框和轨迹的实时画面
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
from pathlib import Path
from typing import Any, Dict

from aiohttp import WSMsgType, web

from .. import contract, faces as robot_faces, teach as robot_teach, tools as robot_tools
from ..bus import EventBus
from ..config import Config
from ..detect.session import DetectSession
from . import control as studio_control
from ..frame_store import FrameStore
from . import codegen, ir, llm
from .finetune import FinetuneManager
from .keyframe import KeyframeError, KeyframeStudio
from .mtw_studio import MtwStudio
from . import programs as programs_mod
from .mujoco_twin import MujocoTwin
from .report import DIMENSIONS, ReportBuilder, SessionRecorder
from .vision_id import VisionIdentifier

_WEB = Path(__file__).parent / "web"
_INDEX = _WEB / "index.html"

#: 让基模读矫正靶面上的数字。刻意要求纯 JSON，页面直接渲染，不做二次解析。
_READ_PROMPT = (
    "这是一块已经做过透视矫正、正对镜头的靶面。读出上面显示的数字。"
    "只输出一个 JSON：{\"digits\":\"读到的数字字符串，没有就空串\","
    "\"confidence\":0-1的小数,\"note\":\"看不清/有遮挡等情况的一句话说明\"}。不要多余文字。"
)


class Studio:
    def __init__(self, cfg: Config, bus: EventBus, frames: FrameStore | None = None,
                 persona=None, detect: DetectSession | None = None, track=None,
                 deploy=None) -> None:
        self._cfg = cfg
        self._bus = bus
        self._frames = frames
        self._persona = persona  # 家长端画像：codegen 按孩子年龄调难度
        self._runner: web.AppRunner | None = None
        self._vision = VisionIdentifier(cfg, bus, frames)
        self._finetune = FinetuneManager(bus)
        self._pos = MtwStudio(cfg)  # 「动作编排」tab: mtw CLI 网关 + 整机快照 + 板子下发
        self._kf = KeyframeStudio(cfg, bus, self._pos)  # 「K 帧编排」tab
        self._detect = detect       # 「数字识别」tab: 检测会话（可能为 None = 检测未启用）
        self._track = track         # 「点选跟踪」tab: 跟踪会话（可能为 None = 未启用）
        self._deploy = deploy       # 「YOLO 部署」tab: 按需加载的推理会话
        # 「数字孪生」tab: 舵机 → MuJoCo → 网页
        self._twin = MujocoTwin(cfg, bus) if cfg.twin_enabled else None
        self._twin_boot: asyncio.Task | None = None  # 后台起渲染器的那个任务
        # 「评价报告」tab: 证据采集 + 报告生成
        self._recorder = SessionRecorder(cfg, bus) if cfg.report_enabled else None
        self._report = (ReportBuilder(cfg, bus, self._recorder, persona=persona)
                        if self._recorder is not None else None)

    # ── 生命周期 ─────────────────────────────────────────────────────
    async def start(self) -> None:
        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.add_routes(
            [
                web.get("/", self._index),
                web.get("/healthz", self._healthz),
                web.get("/api/contract", self._contract),
                web.get("/api/config", self._config),
                web.get("/api/faces", self._faces),
                web.get("/api/sequences", self._sequences),
                web.post("/api/play", self._play),
                # 「动作编排」: mtw CLI 网关 + 整机快照 + 序列构建 + 板子下发
                web.get("/api/mtw/meta", self._pos_meta),
                web.get("/api/mtw/pose", self._pos_pose),
                web.get("/api/mtw/sequence", self._pos_sequence),
                web.post("/api/mtw/screenshot", self._pos_screenshot),
                web.post("/api/mtw/token", self._pos_token),
                web.post("/api/mtw/sequence/build", self._pos_seq_build),
                web.post("/api/mtw/sequence/validate", self._pos_seq_validate),
                web.post("/api/mtw/play", self._pos_play),
                web.post("/api/mtw/board", self._pos_board),
                web.post("/api/mtw/cli", self._pos_cli),
                web.post("/api/vibe", self._vibe),
                web.post("/api/ai", self._ai),
                web.post("/api/run", self._run),
                web.get("/api/run/ws", self._run_ws),
                web.get("/api/studio/ws", self._studio_ws),
                web.post("/api/vision/identify", self._identify),
                web.get("/frame.jpg", self._frame),
                web.get("/stream.mjpg", self._stream),
                web.post("/api/finetune/start", self._ft_start),
                web.post("/api/finetune/stop", self._ft_stop),
                web.post("/api/finetune/ingest", self._ft_ingest),
                web.get("/api/finetune/status", self._ft_status),
                web.get("/api/finetune/dataset", self._ft_dataset),
                web.get("/api/finetune/ws", self._ft_ws),
                # 「数字孪生」: 舵机 → MuJoCo → 网页实时渲染
                web.get("/api/twin/meta", self._twin_meta),
                web.post("/api/twin/source", self._twin_source),
                web.post("/api/twin/camera", self._twin_camera),
                web.post("/api/twin/joints", self._twin_joints),
                web.post("/api/twin/start", self._twin_start),
                web.post("/api/twin/stop", self._twin_stop),
                web.post("/api/twin/restart", self._twin_restart),
                web.get("/twin.jpg", self._twin_jpg),
                web.get("/twin.mjpg", self._twin_stream),
                # 「数字识别」: YOLO 框选 + 透视矫正 → 顶替原图送基模
                web.get("/api/detect/status", self._detect_status),
                web.post("/api/detect/heartbeat", self._detect_heartbeat),
                web.post("/api/detect/release", self._detect_release),
                web.post("/api/detect/read", self._detect_read),
                web.get("/detect/annotated.mjpg", self._detect_annotated),
                web.get("/detect/rectified.mjpg", self._detect_rectified),
                web.get("/detect/rectified.jpg", self._detect_rectified_jpg),
                # 「评价报告」
                web.post("/api/report/generate", self._report_generate),
                web.get("/api/report/list", self._report_list),
                web.get("/api/report/get", self._report_get),
                # 「教学可视化」: 实时流程图 + 调度时间线
                web.get("/teach", self._page_teach),
                web.get("/api/teach/graph", self._teach_graph),
                web.get("/api/teach/snapshot", self._teach_snapshot),
                web.get("/api/teach/ws", self._teach_ws),
                web.post("/api/teach/walkthrough", self._teach_walkthrough),
                # 「K 帧编排」: 时间轴上一颗一颗关键帧
                # 「积木编程」: Blockly 画布 → RobotIR（执行仍然全在本机）
                # 「使用说明书」: 纯静态一页，不请求任何接口
                web.get("/guide", self._page_guide),
                web.get("/blocks", self._page_blocks),
                # 转换那一份单独发：它同时被 blocks_smoke.py 拿去 Node 里跑
                web.get("/blocks_ir.js", self._blocks_ir_js),
                # Blockly 自托管（1.1 MB）：现场很可能没网，而积木编程是要当着人演的
                web.get("/vendor/{path:.*}", self._vendor),
                web.get("/api/blocks/meta", self._blocks_meta),
                web.get("/api/programs/list", self._programs_list),
                web.get("/api/programs/load", self._programs_load),
                web.post("/api/programs/save", self._programs_save),
                web.post("/api/programs/delete", self._programs_delete),
                web.get("/keyframe", self._page_keyframe),
                web.get("/api/kf/meta", self._kf_meta),
                web.get("/api/kf/load", self._kf_load),
                web.post("/api/kf/save", self._kf_save),
                web.post("/api/kf/delete", self._kf_delete),
                web.post("/api/kf/capture", self._kf_capture),
                web.post("/api/kf/preview", self._kf_preview),
                web.post("/api/kf/smooth", self._kf_smooth),
                web.post("/api/kf/validate", self._kf_validate),
                web.post("/api/kf/play", self._kf_play),
                web.get("/api/kf/ws", self._kf_ws),
                # 「点选跟踪」: 点一下 → 框选 → 一直跟
                web.get("/track", self._page_track),
                web.get("/api/track/status", self._track_status),
                web.post("/api/track/select", self._track_select),
                web.post("/api/track/stop", self._track_stop),
                web.post("/api/track/config", self._track_config),
                web.get("/api/track/dataset", self._track_dataset),
                web.get("/track/annotated.mjpg", self._track_annotated),
                # 「YOLO 部署」: 挑一个权重，点了「加载」才加载
                web.get("/api/deploy/list", self._deploy_list),
                web.get("/api/deploy/status", self._deploy_status),
                web.post("/api/deploy/load", self._deploy_load),
                web.post("/api/deploy/unload", self._deploy_unload),
                web.post("/api/deploy/config", self._deploy_config),
                web.get("/deploy/annotated.mjpg", self._deploy_annotated),
            ]
        )
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._cfg.studio_host, self._cfg.studio_port)
        await site.start()
        self._bus.log("info", "studio",
                      f"对外门户 http://{self._cfg.studio_host}:{self._cfg.studio_port}")
        if self._recorder is not None:
            await self._recorder.start()
        if self._twin is not None and self._cfg.twin_eager:
            # 默认**不**在这里起：那是个占 GPU 的子进程，没人看那一页时不该在跑。
            # 网页进「数字孪生」页会调 POST /api/twin/start（见 _twin_start）。
            # TWIN_EAGER=true 恢复开机就拉起来的老行为。
            self._twin_boot = asyncio.create_task(self._twin.start())

    async def stop(self) -> None:
        self._finetune.stop()
        if self._recorder is not None:
            await self._recorder.stop()
        if self._twin is not None:
            # 可能停在"渲染器还没起完"的当口：先把那个后台任务收掉再关子进程，
            # 否则 stop() 跑完它才把 _proc 填上，进程就漏在外面了。
            if self._twin_boot is not None and not self._twin_boot.done():
                self._twin_boot.cancel()
                try:
                    await self._twin_boot
                except asyncio.CancelledError:
                    pass
            await self._twin.stop()
        if self._runner is not None:
            await self._runner.cleanup()

    # ── 静态 / 配置 ──────────────────────────────────────────────────
    def _html(self, filename: str) -> web.Response:
        """回一个 web/ 下的页面。显式声明 UTF-8 —— 中文 Windows 上浏览器缺省按
        GBK 解码，不声明就是整页乱码。"""
        path = _WEB / filename
        if not path.is_file():
            return web.Response(text=f"studio {filename} missing", status=500)
        return web.Response(text=path.read_text(encoding="utf-8"),
                            content_type="text/html", charset="utf-8")

    async def _index(self, _req: web.Request) -> web.Response:
        return self._html("index.html")

    async def _page_teach(self, _req: web.Request) -> web.Response:
        return self._html("teach.html")

    async def _page_guide(self, _req: web.Request) -> web.Response:
        return self._html("guide.html")

    async def _page_blocks(self, _req: web.Request) -> web.Response:
        return self._html("blocks.html")

    async def _blocks_ir_js(self, _req: web.Request) -> web.Response:
        """积木 ⇄ RobotIR 的转换。单独一个文件（不内联进页面）是为了能单独测：
        `blocks_smoke.py` 在 Node 里 require 的就是它。"""
        path = _WEB / "blocks_ir.js"
        if not path.is_file():
            return web.Response(text="// blocks_ir.js missing", status=500,
                                content_type="application/javascript")
        return web.Response(text=path.read_text(encoding="utf-8"),
                            content_type="application/javascript", charset="utf-8")

    async def _vendor(self, req: web.Request) -> web.Response:
        """发 `web/vendor/` 下的第三方静态文件（目前只有 Blockly）。

        自己解析路径而不是 `web.static`：这个 app 是手工列路由的，加一棵静态目录树
        会把"这个服务对外开了哪些口"这件事变模糊。同时**把路径钉死在 vendor 里** ——
        `..` 拼出来的路径解析完必须还在那个目录下，否则就是任意文件读取。
        """
        vendor = (_WEB / "vendor").resolve()
        target = (vendor / req.match_info["path"]).resolve()
        if not target.is_file() or vendor not in target.parents:
            raise web.HTTPNotFound(text="没有这个文件")
        ctype = {".js": "application/javascript", ".css": "text/css",
                 ".json": "application/json", ".map": "application/json"}.get(
                     target.suffix, "application/octet-stream")
        return web.Response(body=target.read_bytes(), content_type=ctype,
                            charset="utf-8" if ctype != "application/octet-stream" else None,
                            headers={"Cache-Control": "public, max-age=86400"})

    async def _page_keyframe(self, _req: web.Request) -> web.Response:
        return self._html("keyframe.html")

    async def _page_track(self, _req: web.Request) -> web.Response:
        return self._html("track.html")

    async def _healthz(self, _req: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _faces(self, _req: web.Request) -> web.Response:
        """脸部 LCD 的 22 个表情(名称 + 描述),供前端做表情积木选择。"""
        return web.json_response({"faces": robot_faces.load()})

    async def _sequences(self, _req: web.Request) -> web.Response:
        """动作库: pos/data/sequences(+poses)里的可执行动作, 供网页动态选择。"""
        from .. import sequences as seqs
        out = []
        for nm in seqs.list_all():
            try:
                frames: int | None = len(seqs.load_tokens(nm))
            except (ValueError, OSError):
                frames = None
            out.append({"name": nm, "frames": frames})
        return web.json_response({"sequences": out,
                                  "control_ready": bool(self._cfg.control_host),
                                  "board_ready": _board_ready()})

    async def _play(self, req: web.Request) -> web.Response:
        """触发一段动作 —— 复用 play_sequence 工具(与 AI 同一下发链路)。

        可选 ``time_scale`` 倍速(时间缩放,与 pos --time-scale 同义,>1 更慢):服务端
        据此把每帧 dt_ms 算好再下发,板子只按最终 dt 执行。
        """
        body = await _json_body(req)
        name = str(body.get("name", "")).strip()
        args: Dict[str, Any] = {"name": name}
        if body.get("time_scale") not in (None, ""):
            args["time_scale"] = body["time_scale"]
        self._bus.log("info", "actions",
                      f"网页触发动作:{name}(×{args.get('time_scale', 1.0)})")
        res = await robot_tools.dispatch("play_sequence", args, self._bus)
        return web.json_response(res)

    # ── 动作编排(pos)──────────────────────────────────────────────
    async def _pos_meta(self, _req: web.Request) -> web.Response:
        """快照/构建页初始化数据: 关节元数据 + 姿态库 + 序列库 + 是否连板子。"""
        cfg_json = await self._pos.config_json()
        return web.json_response({
            "config": cfg_json,
            "poses": self._pos.list_poses(),
            "sequences": self._pos.list_sequences(),
            "control_ready": bool(self._cfg.control_host),
            "board_ready": _board_ready(),
        })

    async def _pos_pose(self, req: web.Request) -> web.Response:
        name = req.query.get("name", "")
        try:
            return web.json_response({"ok": True, "pose": self._pos.load_pose(name)})
        except (FileNotFoundError, ValueError, OSError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _pos_sequence(self, req: web.Request) -> web.Response:
        name = req.query.get("name", "")
        try:
            return web.json_response({"ok": True, "sequence": self._pos.load_sequence(name)})
        except (FileNotFoundError, ValueError, OSError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _pos_screenshot(self, req: web.Request) -> web.Response:
        """截取板子当前整机舵机状态 → 存成 pos Pose JSON。"""
        body = await _json_body(req)
        name = str(body.get("name", "")).strip()
        if not name:
            return web.json_response({"ok": False, "error": "缺少姿态名"}, status=400)
        self._bus.log("info", "pos", f"整机快照:{name}")
        try:
            res = await self._pos.screenshot(
                name,
                samples=int(body.get("samples", 5) or 5),
                notes=(str(body["notes"]).strip() or None) if body.get("notes") else None,
                overwrite=bool(body.get("overwrite", False)),
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _pos_token(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._pos.build_token(
                str(body.get("from_pose", "")), str(body.get("to_pose", "")),
                dt_ms=int(body.get("dt_ms", 800) or 800),
                label=(str(body["label"]).strip() or None) if body.get("label") else None,
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _pos_seq_build(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        poses = body.get("poses") or []
        if not isinstance(poses, list):
            return web.json_response({"ok": False, "error": "poses 必须是数组"}, status=400)
        self._bus.log("info", "pos", f"构建序列:{body.get('name')}({len(poses)} 姿态)")
        try:
            res = await self._pos.build_sequence(
                str(body.get("name", "")), [str(p) for p in poses],
                dt_ms=int(body.get("dt_ms", 800) or 800),
                constant_speed=bool(body.get("constant_speed", False)),
                max_dt_ms=int(body.get("max_dt_ms", 100) or 100),
                min_dt_ms=int(body.get("min_dt_ms", 10) or 10),
                description=(str(body["description"]).strip() or None)
                if body.get("description") else None,
                overwrite=bool(body.get("overwrite", False)),
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _pos_seq_validate(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._pos.validate_sequence(str(body.get("name", "")))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _pos_play(self, req: web.Request) -> web.Response:
        """把构建好的姿态/序列转成网络包下发板子执行。"""
        body = await _json_body(req)
        name = str(body.get("name", "")).strip()
        self._bus.log("info", "pos", f"下发板子执行:{name}")
        try:
            res = await self._pos.play_on_board(name)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _pos_board(self, req: web.Request) -> web.Response:
        """把板子文本协议命令(MOVE/RELAX/ENGAGE…)作为网络包下发。"""
        body = await _json_body(req)
        lines = body.get("lines") or []
        if not isinstance(lines, list):
            return web.json_response({"ok": False, "error": "lines 必须是数组"}, status=400)
        res = await self._pos.board_send([str(x) for x in lines])
        return web.json_response(res)

    async def _pos_cli(self, req: web.Request) -> web.Response:
        """通用 pos CLI 透传: {args:[...]} → 运行并返回 stdout/stderr。"""
        body = await _json_body(req)
        args = body.get("args") or []
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            return web.json_response({"ok": False, "error": "args 必须是字符串数组"}, status=400)
        self._bus.log("info", "pos", f"CLI:{' '.join(args)[:80]}")
        res = await self._pos.run_cli([str(a) for a in args])
        return web.json_response(res)

    async def _contract(self, _req: web.Request) -> web.Response:
        """对齐契约：Android APP 连接时比对 contract_version，防止两端漂移。"""
        return web.json_response(contract.load())

    async def _config(self, _req: web.Request) -> web.Response:
        c = self._cfg
        return web.json_response({
            "camera_enabled": c.camera_enabled,
            "vision_model": c.vision_model,
            "vibe_model": c.tool_model,
            "ai_model": c.deepseek_model,
            "ai_ready": bool(c.deepseek_api_key),
            "vibe_ready": bool(c.dashscope_api_key),
            "ops": list(ir.LEAF_OPS.keys()) + list(ir.BLOCK_OPS.keys()),
            "twin_enabled": bool(self._twin is not None),
            "detect_enabled": bool(self._detect is not None),
            "detect_to_model": bool(self._detect is not None and c.detect_to_model),
            "report_enabled": bool(self._report is not None),
            "report_model": self._report.model if self._report else "",
            "dimensions": [{"key": k, "label": label} for k, label in DIMENSIONS],
            "teach_enabled": bool(c.teach_enabled),
            "deploy_enabled": bool(self._deploy is not None),
            "twin_lazy": bool(self._twin is not None and not c.twin_eager),
            "track_enabled": bool(self._track is not None),
            "keyframe_enabled": True,
        })

    # ── 代码生成：语音编程 / AI 编程 ─────────────────────────────────
    async def _vibe(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        text = str(body.get("text", ""))
        self._bus.log("info", "vibe", f"语音编程需求：{text[:60]}")
        res = await codegen.from_speech(self._cfg, text, persona=self._persona)
        return web.json_response(res)

    async def _ai(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        text = str(body.get("text", ""))
        current = body.get("ir") if isinstance(body.get("ir"), dict) else None
        self._bus.log("info", "ai", f"AI 编程指令：{text[:60]}")
        res = await codegen.from_prompt(self._cfg, text, current, persona=self._persona)
        return web.json_response(res)

    # ── 本机解释执行 ─────────────────────────────────────────────────
    def _make_interpreter(self, speed: float, on_step=None) -> ir.Interpreter:
        async def dispatch(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
            return await robot_tools.dispatch(name, args, self._bus)
        return ir.Interpreter(dispatch, vision=self._vision.sees,
                              on_step=on_step, speed=speed)

    async def _run(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        doc = body.get("ir", body)
        speed = float(body.get("speed", 4.0) or 4.0)
        interp = self._make_interpreter(speed)
        res = await interp.run(doc)
        return web.json_response({
            "ok": res.ok, "steps": res.steps, "error": res.error, "trace": res.trace,
        })

    async def _studio_ws(self, req: web.Request) -> web.WebSocketResponse:
        """机器人 -> 网页的控制通道。模型调 `show_page` 之后从这里推出去。

        连上先补一条当前状态（刷新之后还停在机器人指定的那页），之后一直转发。
        """
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        queue = studio_control.subscribe()

        async def pump() -> None:
            """广播 -> 这条 socket。单独一个任务，见下面为什么。"""
            try:
                while not ws.closed:
                    event = await queue.get()
                    await ws.send_str(json.dumps(event))
            except (ConnectionResetError, asyncio.CancelledError):
                pass

        task = asyncio.create_task(pump())
        try:
            snapshot = studio_control.current()
            if snapshot is not None:
                await ws.send_str(json.dumps(snapshot))
            # **靠这个循环发现客户端关掉了**，而不是靠 `queue.get()` 超时。
            # 一开始是在一个循环里 `wait_for(queue.get(), 25)`，结果是网页关掉之后
            # 这条订阅最长要留 25 秒才被清掉 —— `viewers()` 于是多报，模型被告知
            # "有人在看"，其实屏幕前没人。`async for` 在对端关闭时立刻结束。
            async for _ in ws:
                pass
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            task.cancel()
            studio_control.unsubscribe(queue)
        return ws

    async def _run_ws(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                body = json.loads(msg.data)
                doc = body.get("ir", body)
                speed = float(body.get("speed", 2.0) or 2.0)

                async def on_step(entry: Dict[str, Any]) -> None:
                    if not ws.closed:
                        await ws.send_str(json.dumps({"type": "step", **entry}))

                interp = self._make_interpreter(speed, on_step=on_step)
                await ws.send_str(json.dumps({"type": "run_start"}))
                res = await interp.run(doc)
                await ws.send_str(json.dumps(
                    {"type": "run_done", "ok": res.ok, "steps": res.steps, "error": res.error}))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return ws

    # ── 视觉认知 ─────────────────────────────────────────────────────
    async def _identify(self, _req: web.Request) -> web.Response:
        card = await self._vision.identify()
        return web.json_response(card)

    async def _frame(self, _req: web.Request) -> web.Response:
        jpeg, _ = self._frames.snapshot() if self._frames else (None, 0)
        if not jpeg:
            raise web.HTTPNotFound(text="no frame yet")
        return web.Response(body=jpeg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    async def _stream(self, req: web.Request) -> web.StreamResponse:
        if self._frames is None:
            raise web.HTTPNotFound(text="camera disabled")
        return await _mjpeg(req, self._frames)

    # ── 模型微调 ─────────────────────────────────────────────────────
    async def _ft_start(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        # 没显式给数据集目录就用「点选跟踪」正在攒的那个 —— 这就是两页之间的交接：
        # 孩子点一下跟出来的样本，直接成为这次训练的输入。
        dataset_dir = str(body.get("dataset_dir", "") or "")
        if not dataset_dir and self._track is not None:
            dataset_dir = self._track.dataset_stats()["dir"]
        res = self._finetune.start(
            model=str(body.get("model", "yolov8n")),
            epochs=int(body.get("epochs", 30) or 30),
            dataset_size=int(body.get("dataset_size", 240) or 240),
            classes=body.get("classes") or None,
            speed=float(body.get("speed", 1.0) or 1.0),
            mode=str(body.get("mode", "auto") or "auto"),
            dataset_dir=dataset_dir,
            imgsz=int(body.get("imgsz", 320) or 320),
            batch=int(body.get("batch", 8) or 8),
        )
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _ft_dataset(self, req: web.Request) -> web.Response:
        """这次能不能真训：数据集够不够、环境齐不齐、本地有哪些基础权重。"""
        dataset_dir = req.query.get("dir", "").strip()
        if not dataset_dir and self._track is not None:
            dataset_dir = self._track.dataset_stats()["dir"]
        return web.json_response(self._finetune.dataset_status(dataset_dir))

    async def _ft_stop(self, _req: web.Request) -> web.Response:
        return web.json_response(self._finetune.stop())

    async def _ft_ingest(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        return web.json_response(self._finetune.ingest_dataset(
            int(body.get("count", 0) or 0), body.get("classes")))

    async def _ft_status(self, _req: web.Request) -> web.Response:
        return web.json_response({"job": self._finetune.current()})

    async def _ft_ws(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        cur = self._finetune.current()
        if cur:
            await ws.send_str(json.dumps({"type": "snapshot", "job": cur}))
        q = self._finetune.subscribe()
        try:
            while not ws.closed:
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                await ws.send_str(json.dumps(evt))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._finetune.unsubscribe(q)
        return ws


    # ── 数字孪生（舵机 → MuJoCo → 网页）─────────────────────────────
    def _need_twin(self) -> MujocoTwin:
        if self._twin is None:
            raise web.HTTPNotFound(text="数字孪生未启用 (TWIN_ENABLED=false)")
        return self._twin

    async def _twin_meta(self, _req: web.Request) -> web.Response:
        if self._twin is None:
            return web.json_response({"state": "disabled",
                                      "error": "TWIN_ENABLED=false", "joints": []})
        return web.json_response({**self._twin.snapshot(), "board_ready": _board_ready()})

    async def _twin_source(self, req: web.Request) -> web.Response:
        twin = self._need_twin()
        body = await _json_body(req)
        try:
            source = twin.set_source(str(body.get("source", "")))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "source": source})

    async def _twin_camera(self, req: web.Request) -> web.Response:
        twin = self._need_twin()
        body = await _json_body(req)
        try:
            twin.set_camera({k: body[k] for k in
                             ("azimuth", "elevation", "distance", "lookat") if k in body})
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "camera": twin.camera})

    async def _twin_joints(self, req: web.Request) -> web.Response:
        """手动摆姿势：``{"deg": {关节名: 角度}}`` 或 ``{"rad": {...}}``。"""
        twin = self._need_twin()
        body = await _json_body(req)
        values: Dict[str, float] = {}
        for name, value in (body.get("rad") or {}).items():
            values[str(name)] = float(value)
        for name, value in (body.get("deg") or {}).items():
            values[str(name)] = math.radians(float(value))
        if not values:
            return web.json_response({"ok": False, "error": "缺少 deg / rad"}, status=400)
        return web.json_response({"ok": True, "applied": twin.set_angles(values),
                                  "source": twin.source})

    async def _twin_start(self, _req: web.Request) -> web.Response:
        """按需拉起渲染器。**幂等** —— 网页每次进这一页都会调，已经在跑就直接返回。

        默认不在服务器启动时拉：那是个占 GPU 的子进程（一帧要几十毫秒），没人看
        这一页的时候不该在跑，训练和别的活儿正好要那块卡。
        """
        twin = self._need_twin()
        if twin.state in ("ready", "starting"):
            return web.json_response({"ok": True, "state": twin.state, "already": True})
        if self._twin_boot is not None and not self._twin_boot.done():
            return web.json_response({"ok": True, "state": twin.state, "already": True})
        self._twin_boot = asyncio.create_task(twin.start())
        self._bus.log("info", "twin", "网页进入数字孪生页，拉起渲染器")
        return web.json_response({"ok": True, "state": "starting", "already": False})

    async def _twin_stop(self, _req: web.Request) -> web.Response:
        """手动把渲染器停掉，把显存和 CPU 还回去。"""
        twin = self._need_twin()
        if self._twin_boot is not None and not self._twin_boot.done():
            self._twin_boot.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._twin_boot
        self._twin_boot = None
        await twin.stop()
        self._bus.log("info", "twin", "渲染器已停")
        return web.json_response({"ok": True, "state": twin.state})

    async def _twin_restart(self, _req: web.Request) -> web.Response:
        twin = self._need_twin()
        await twin.stop()
        await twin.start()
        return web.json_response({"ok": twin.state == "ready", "state": twin.state,
                                  "error": twin.error})

    # ── YOLO 部署（挑一个权重，点了「加载」才加载）────────────────────
    def _need_deploy(self):
        if self._deploy is None:
            raise web.HTTPServiceUnavailable(text="YOLO 部署未启用（摄像头关闭）")
        return self._deploy

    async def _deploy_list(self, _req: web.Request) -> web.Response:
        """能挑哪些权重。**只读文件名和 manifest，不碰 torch。**"""
        from . import deploy as deploy_mod

        return web.json_response({
            "weights": deploy_mod.list_weights(),
            "enabled": self._deploy is not None,
            "status": self._deploy.status() if self._deploy is not None else None,
        })

    async def _deploy_status(self, _req: web.Request) -> web.Response:
        if self._deploy is None:
            return web.json_response({"enabled": False, "loaded": False,
                                      "error": "摄像头关闭时没有这条链路"})
        return web.json_response({"enabled": True, **self._deploy.status()})

    async def _deploy_load(self, req: web.Request) -> web.Response:
        """真加载。几秒起步，所以丢线程里，别把事件循环卡住。"""
        session = self._need_deploy()
        body = await _json_body(req)
        path = str(body.get("path", "")).strip()
        if not path:
            return web.json_response({"ok": False, "error": "缺少 path（要加载哪个权重）"},
                                     status=400)
        res = await asyncio.to_thread(session.load, path)
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _deploy_unload(self, _req: web.Request) -> web.Response:
        return web.json_response(self._need_deploy().unload())

    async def _deploy_config(self, req: web.Request) -> web.Response:
        session = self._need_deploy()
        body = await _json_body(req)
        return web.json_response(session.configure(
            conf=body.get("conf"), fps=body.get("fps")))

    async def _deploy_annotated(self, req: web.Request) -> web.StreamResponse:
        return await _mjpeg(req, self._need_deploy().annotated)

    async def _twin_jpg(self, _req: web.Request) -> web.Response:
        twin = self._need_twin()
        jpeg, _ = twin.frames.snapshot()
        if not jpeg:
            raise web.HTTPNotFound(text="渲染器还没出帧")
        return web.Response(body=jpeg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    async def _twin_stream(self, req: web.Request) -> web.StreamResponse:
        return await _mjpeg(req, self._need_twin().frames)

    # ── 数字识别（YOLO 框选矫正 → 顶替原图送基模）───────────────────
    def _need_detect(self) -> DetectSession:
        if self._detect is None:
            raise web.HTTPNotFound(text="检测未启用 (DETECT_ENABLED=false 或摄像头关闭)")
        return self._detect

    async def _detect_status(self, _req: web.Request) -> web.Response:
        if self._detect is None:
            return web.json_response({"enabled": False, "armed": False,
                                      "error": "DETECT_ENABLED=false 或摄像头关闭"})
        return web.json_response(self._detect.status())

    async def _detect_heartbeat(self, req: web.Request) -> web.Response:
        """页面每几秒来一次：`armed` 为真就把矫正结果顶替原图送基模。"""
        session = self._need_detect()
        body = await _json_body(req)
        if "locked" in body:
            session.set_locked(bool(body["locked"]))
        return web.json_response(session.heartbeat(armed=bool(body.get("armed", True))))

    async def _detect_release(self, _req: web.Request) -> web.Response:
        session = self._need_detect()
        session.release()
        return web.json_response(session.status())

    async def _detect_read(self, _req: web.Request) -> web.Response:
        """把当前矫正靶面交给基模读数字（页面上"读数字"按钮）。"""
        session = self._need_detect()
        jpeg, _seq = session.rectified.snapshot()
        if not jpeg:
            return web.json_response({"ok": False, "error": "还没有矫正结果（没检到靶面）"},
                                     status=409)
        b64 = base64.b64encode(jpeg).decode()
        messages = [{"role": "user", "content": [
            {"type": "text", "text": _READ_PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]}]
        try:
            reply = await llm.chat(self._cfg.compat_base_url, self._cfg.dashscope_api_key,
                                   self._cfg.vision_model, messages,
                                   force_json=True, temperature=0.1)
        except llm.LLMError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=502)
        parsed = llm.extract_json(reply)
        if not isinstance(parsed, dict):
            return web.json_response({"ok": False, "error": f"模型未产出 JSON：{reply[:80]}"},
                                     status=502)
        result = {"ok": True, "model": self._cfg.vision_model,
                  "digits": str(parsed.get("digits", "")).strip(),
                  "confidence": parsed.get("confidence"),
                  "note": str(parsed.get("note", "")).strip()}
        session.reading = result
        self._bus.log("info", "detect", f"读数字：{result['digits'] or '(空)'}")
        return web.json_response(result)

    async def _detect_annotated(self, req: web.Request) -> web.StreamResponse:
        return await _mjpeg(req, self._need_detect().annotated)

    async def _detect_rectified(self, req: web.Request) -> web.StreamResponse:
        return await _mjpeg(req, self._need_detect().rectified)

    async def _detect_rectified_jpg(self, _req: web.Request) -> web.Response:
        jpeg, _ = self._need_detect().rectified.snapshot()
        if not jpeg:
            raise web.HTTPNotFound(text="还没有矫正结果")
        return web.Response(body=jpeg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    # ── 评价报告 ─────────────────────────────────────────────────────
    async def _report_generate(self, req: web.Request) -> web.Response:
        if self._report is None:
            return web.json_response({"ok": False, "error": "评价报告未启用"}, status=404)
        body = await _json_body(req)
        window = body.get("window_minutes")
        try:
            minutes = float(window) if window not in (None, "", 0) else None
        except (TypeError, ValueError):
            minutes = None
        report = await self._report.generate(window_minutes=minutes,
                                             note=str(body.get("note", "")))
        return web.json_response({"ok": True, "report": report})

    async def _report_list(self, _req: web.Request) -> web.Response:
        if self._report is None:
            return web.json_response({"reports": []})
        return web.json_response({"reports": self._report.list_reports()})

    async def _report_get(self, req: web.Request) -> web.Response:
        if self._report is None:
            return web.json_response({"ok": False, "error": "评价报告未启用"}, status=404)
        report_id = req.query.get("id", "").strip()
        if not report_id:
            return web.json_response({"ok": False, "error": "缺少 id"}, status=400)
        doc = self._report.load(report_id)
        if doc is None:
            return web.json_response({"ok": False, "error": "报告不存在"}, status=404)
        return web.json_response({"ok": True, "report": doc})



    # ── 积木编程（Blockly → RobotIR）───────────────────────────────────
    async def _blocks_meta(self, _req: web.Request) -> web.Response:
        """积木上那些下拉框的选项 —— **全部来自真实能力，不在前端写死**。

        写死的下拉框是这类页面最容易腐烂的地方：动作库里加了一段新动作、脸上多了
        一个表情，积木还是老三样，孩子拼出来的程序跑起来才发现"没有这个动作"。
        """
        from .. import faces as robot_faces
        from .. import sequences as seqs
        from ..transports import mr_protocol as mr

        joints = []
        try:
            joints = await self._kf.joints()
        except Exception:  # noqa: BLE001 —— 读不到关节表不该让整页起不来
            joints = []
        return web.json_response({
            "faces": robot_faces.load(),
            "sequences": seqs.list_all(),
            "joints": [{"id": j["servo_id"], "name": j["name"],
                        "min": j["min"], "max": j["max"]} for j in joints],
            "games": [*mr.GAMES, "menu"],
            "pages": [{"id": k, "what": v} for k, v in studio_control.PAGES.items()],
            "ir_version": ir.IR_VERSION,
            "board_ready": _board_ready(),
        })

    async def _programs_list(self, _req: web.Request) -> web.Response:
        return web.json_response({"programs": programs_mod.list_programs()})

    async def _programs_load(self, req: web.Request) -> web.Response:
        name = req.query.get("name", "").strip()
        if not name:
            return web.json_response({"ok": False, "error": "缺少 name"}, status=400)
        try:
            return web.json_response({"ok": True, **programs_mod.load(name)})
        except (FileNotFoundError, programs_mod.ProgramError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _programs_save(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = programs_mod.save(str(body.get("name", "")), body.get("ir"),
                                    body.get("blocks"), str(body.get("note", "")))
        except programs_mod.ProgramError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except OSError as exc:
            return web.json_response({"ok": False, "error": f"写文件失败：{exc}"}, status=500)
        self._bus.log("info", "blocks", f"保存程序「{res['name']}」（{res['blocks']} 个积木）")
        return web.json_response(res)

    async def _programs_delete(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            return web.json_response(programs_mod.delete(str(body.get("name", ""))))
        except (FileNotFoundError, programs_mod.ProgramError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    # ── 教学可视化 ───────────────────────────────────────────────────
    async def _teach_graph(self, _req: web.Request) -> web.Response:
        return web.json_response(robot_teach.graph())

    async def _teach_snapshot(self, _req: web.Request) -> web.Response:
        return web.json_response(robot_teach.snapshot())

    async def _teach_walkthrough(self, req: web.Request) -> web.Response:
        """把一条链路当着人的面走一遍。页面上标着「讲解演练」，不是真实数据。"""
        body = await _json_body(req)
        name = str(body.get("name", "listen")).strip() or "listen"
        step_ms = int(body.get("step_ms", 420) or 420)
        res = await robot_teach.walkthrough(name, step_ms=max(60, min(step_ms, 3000)))
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _teach_ws(self, req: web.Request) -> web.WebSocketResponse:
        """流程图的实时事件流。连上先给一份快照，之后只推增量。"""
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        queue = robot_teach.subscribe()

        async def pump() -> None:
            try:
                while not ws.closed:
                    await ws.send_str(json.dumps(await queue.get()))
            except (ConnectionResetError, asyncio.CancelledError):
                pass

        task = asyncio.create_task(pump())
        try:
            await ws.send_str(json.dumps({"type": "snapshot", **robot_teach.snapshot()}))
            # 靠这个循环发现浏览器关掉了（和 _studio_ws 同一个理由）
            async for _ in ws:
                pass
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            task.cancel()
            robot_teach.unsubscribe(queue)
        return ws

    # ── K 帧编排 ─────────────────────────────────────────────────────
    async def _kf_meta(self, _req: web.Request) -> web.Response:
        return web.json_response(await self._kf.meta())

    async def _kf_load(self, req: web.Request) -> web.Response:
        # 没给名字是**请求不对**（400），给了但没有才是**东西不在**（404）。
        # 两者都回 404 的话，契约测试那种"GET 一下看路由在不在"分不清是路由没接
        # 还是参数没带。
        name = req.query.get("name", "").strip()
        if not name:
            return web.json_response(
                {"ok": False, "error": "缺少 name（要读哪个动作）",
                 "sequences": self._pos.list_sequences()}, status=400)
        try:
            return web.json_response({"ok": True, **self._kf.load(name)})
        except (FileNotFoundError, KeyframeError, OSError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _kf_save(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._kf.save(
                str(body.get("name", "")), body.get("keyframes") or [],
                joint_order=body.get("joint_order"),
                description=str(body.get("description", "")),
                overwrite=bool(body.get("overwrite", False)),
                tags=body.get("tags"),
            )
        except (KeyframeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except OSError as exc:
            return web.json_response({"ok": False, "error": f"写文件失败：{exc}"}, status=500)
        return web.json_response(res)

    async def _kf_delete(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            return web.json_response(await self._kf.delete(str(body.get("name", ""))))
        except (FileNotFoundError, KeyframeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _kf_capture(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        return web.json_response(await self._kf.capture(samples=int(body.get("samples", 3) or 3)))

    async def _kf_preview(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._kf.preview(body.get("keyframes") or [],
                                         joint_order=body.get("joint_order"),
                                         step_ms=int(body.get("step_ms", 30) or 30))
        except (KeyframeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _kf_smooth(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._kf.smooth(
                str(body.get("name", "")), output=str(body.get("output", "")),
                step_ms=int(body.get("step_ms", 30) or 30),
                noise=float(body.get("noise", 8.0) or 8.0),
                length_scale_ms=float(body.get("length_scale_ms", 60.0) or 60.0),
                overwrite=bool(body.get("overwrite", True)),
            )
        except (FileNotFoundError, KeyframeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response(res)

    async def _kf_validate(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            return web.json_response(await self._kf.validate(str(body.get("name", ""))))
        except (FileNotFoundError, KeyframeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def _kf_play(self, req: web.Request) -> web.Response:
        body = await _json_body(req)
        try:
            res = await self._kf.play(
                name=str(body.get("name", "")), keyframes=body.get("keyframes"),
                joint_order=body.get("joint_order"),
                time_scale=float(body.get("time_scale", 1.0) or 1.0),
                dry_run=bool(body.get("dry_run", False)),
            )
        except (FileNotFoundError, KeyframeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res)

    async def _kf_ws(self, req: web.Request) -> web.WebSocketResponse:
        """流式回放：客户端发一次 `{name|keyframes, time_scale, dry_run}`，
        每放一帧回一条，前端据此挪时间轴光标、让数字孪生摆同一个姿势。"""
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                body = json.loads(msg.data)

                async def on_frame(entry: Dict[str, Any]) -> None:
                    if not ws.closed:
                        await ws.send_str(json.dumps({"type": "frame", **entry}))

                await ws.send_str(json.dumps({"type": "play_start"}))
                try:
                    res = await self._kf.play(
                        name=str(body.get("name", "")), keyframes=body.get("keyframes"),
                        joint_order=body.get("joint_order"),
                        time_scale=float(body.get("time_scale", 1.0) or 1.0),
                        dry_run=bool(body.get("dry_run", False)),
                        on_frame=on_frame,
                    )
                except (FileNotFoundError, KeyframeError) as exc:
                    res = {"ok": False, "error": str(exc)}
                await ws.send_str(json.dumps({"type": "play_done", **res}))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return ws

    # ── 点选跟踪 ─────────────────────────────────────────────────────
    def _need_track(self):
        if self._track is None:
            # 503 而不是 404：路由**是在的**，只是这个能力没开。404 会让契约检查和
            # 前端都以为"这个接口根本没接"，那是两码事。
            raise web.HTTPServiceUnavailable(
                text="点选跟踪未启用 (TRACK_ENABLED=false 或摄像头关闭)")
        return self._track

    async def _track_status(self, _req: web.Request) -> web.Response:
        if self._track is None:
            return web.json_response({"enabled": False, "state": "disabled",
                                      "error": "TRACK_ENABLED=false 或摄像头关闭"})
        return web.json_response({"enabled": True, **self._track.status()})

    async def _track_select(self, req: web.Request) -> web.Response:
        """网页传的是**归一化坐标**：浏览器里那张图的显示尺寸和真实分辨率不一样，
        传像素必错。"""
        session = self._need_track()
        body = await _json_body(req)
        try:
            x = float(body.get("x"))
            y = float(body.get("y"))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "缺少 x / y（0..1 归一化）"},
                                     status=400)
        res = await session.select(x, y, label=str(body.get("label", "")),
                                   negatives=body.get("negatives") or [])
        return web.json_response(res, status=200 if res.get("ok") else 409)

    async def _track_stop(self, _req: web.Request) -> web.Response:
        return web.json_response(self._need_track().stop())

    async def _track_config(self, req: web.Request) -> web.Response:
        session = self._need_track()
        body = await _json_body(req)
        return web.json_response(session.configure(
            follow=body["follow"] if "follow" in body else None,
            collect=body["collect"] if "collect" in body else None,
            label=body.get("label"),
        ))

    async def _track_dataset(self, _req: web.Request) -> web.Response:
        if self._track is None:
            return web.json_response({"enabled": False, "images": 0, "ready": False,
                                      "error": "TRACK_ENABLED=false 或摄像头关闭"})
        return web.json_response({"enabled": True, **self._track.dataset_stats()})

    async def _track_annotated(self, req: web.Request) -> web.StreamResponse:
        return await _mjpeg(req, self._need_track().annotated)


def _board_ready() -> bool:
    """机器人板现在是不是在线（**按 MR 地址簿判**，不是按 `ROBOT_CONTROL_HOST`）。

    `control_host` 说的是老的 TCP 文本口（`src/link.rs`），本工程的固件里没有那个口 ——
    拿它当"有没有板子"的判据，会在板子明明在线、动作也真发下去了的时候，页面上写着
    "未连板子，点击为仿真桩"。见 `robot_link.py` 顶部和 `mujoco_twin` 里同一个坑。
    """
    from .. import boards as _boards

    return _boards.address(_boards.ROLE_ROBOT) is not None


async def _mjpeg(req: web.Request, store: FrameStore) -> web.StreamResponse:
    """把一个 FrameStore 按到达节奏转成 multipart MJPEG 推给浏览器。"""
    resp = web.StreamResponse(headers={
        "Content-Type": "multipart/x-mixed-replace; boundary=frame",
        "Cache-Control": "no-store",
    })
    await resp.prepare(req)
    seq = 0
    try:
        while True:
            jpeg, new_seq = await store.wait_newer(seq)
            if jpeg is None or new_seq == seq:
                continue  # 还没有帧（源未就绪），继续等
            seq = new_seq
            await resp.write(
                b"--frame\r\nContent-Type: image/jpeg\r\n"
                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
                + jpeg + b"\r\n"
            )
    except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
        pass  # 浏览器关掉预览即断开，正常
    return resp


async def _json_body(req: web.Request) -> Dict[str, Any]:
    try:
        data = await req.json()
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}
