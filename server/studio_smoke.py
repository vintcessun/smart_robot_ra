"""Studio (8082) 离线冒烟测试：不连硬件、不调云端模型。

覆盖：中间码 RobotIR 校验/规范化、本机解释器执行、启发式代码生成、
微调模拟器出曲线、Studio HTTP 路由（/api/config、/api/run、/api/finetune/*）、
数字识别会话（矫正图顶替原图送模型的开关与超时）、评价报告（本地兜底评分）、
数字孪生的舵机 raw ↔ MuJoCo 弧度换算（渲染子进程可选，缺 mujoco 自动跳过）。
"""

import asyncio

import testkit
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.studio import codegen, ir
from robot_server.studio.finetune import FinetuneManager

# 中文 Windows 控制台默认 GBK，打不出 ✓ 会直接 UnicodeEncodeError ——
# 测试因为输出编码而失败，是最没有信息量的失败。
testkit.force_utf8()


def test_ir_validate():
    good = {"version": 1, "program": [
        {"op": "say", "text": "hi"},
        {"op": "repeat", "times": 2, "body": [{"op": "led", "color": "red"}]},
    ]}
    ok, errs = ir.validate(good)
    assert ok, errs
    bad = {"program": [{"op": "move"}, {"op": "nope"}]}
    ok, errs = ir.validate(bad)
    assert not ok and len(errs) == 2, errs
    print("✓ IR 校验：合法通过、非法能报错", errs)


async def test_interpret():
    steps = []

    async def dispatch(name, args):
        return {"ok": True, "message": f"{name}:{args}"}

    async def on_step(e):
        steps.append(e["op"])

    doc = {"program": [
        {"op": "say", "text": "hi"},
        {"op": "repeat", "times": 3, "body": [{"op": "led", "color": "red"}]},
        {"op": "if_sees", "object": "cat", "body": [{"op": "say", "text": "seen"}]},
    ]}
    interp = ir.Interpreter(dispatch, vision=lambda t: _false(), on_step=on_step, speed=50)
    res = await interp.run(doc)
    assert res.ok, res.error
    # say + repeat头 + 3*led + if_sees头（未看到，body 不进） = 6 步
    assert steps.count("led") == 3, steps
    assert "say" in steps and "if_sees" in steps
    print("✓ 解释器：控制流展开正确，steps =", res.steps, steps)


async def _false():
    return False


def test_heuristic():
    doc = codegen._heuristic("向前走然后变红灯转个圈")
    ok, errs = ir.validate(doc)
    assert ok, errs
    ops = [s["op"] for s in doc["program"]]
    assert "move" in ops and "led" in ops
    print("✓ 启发式生成：", ops)


async def test_finetune():
    bus = EventBus()
    mgr = FinetuneManager(bus)
    got = []
    q = mgr.subscribe()
    mgr.start(model="yolov8n", epochs=6, dataset_size=50, speed=50)

    async def drain():
        while True:
            evt = await asyncio.wait_for(q.get(), timeout=5)
            got.append(evt)
            if evt.get("type") in ("done", "error", "stopped"):
                return

    await drain()
    epochs = [e for e in got if e["type"] == "epoch"]
    assert len(epochs) == 6, len(epochs)
    assert epochs[-1]["metrics"]["map50"] > epochs[0]["metrics"]["map50"], "mAP 应上升"
    assert epochs[-1]["loss"]["total"] < epochs[0]["loss"]["total"], "loss 应下降"
    print("✓ 微调模拟：mAP 升 / loss 降，best =", got[-1]["job"]["best_map"])


async def test_http():
    """真起 Studio 在随机端口，打几个只走本机的路由。"""
    import aiohttp
    from robot_server.studio.server import Studio

    cfg = Config()
    cfg.studio_port = testkit.free_port()
    cfg.studio_host = "127.0.0.1"
    cfg.camera_enabled = False
    cfg.twin_enabled = False  # 这条用例不测孪生，别去起 MuJoCo 子进程拖慢冒烟
    bus = EventBus()
    studio = Studio(cfg, bus, frames=None)
    await studio.start()
    try:
        async with aiohttp.ClientSession() as s:
            base = f"http://127.0.0.1:{cfg.studio_port}"
            cfg_r = await (await s.get(f"{base}/api/config")).json()
            assert "say" in cfg_r["ops"], cfg_r
            run_r = await (await s.post(f"{base}/api/run", json={
                "ir": {"program": [{"op": "say", "text": "hi"}, {"op": "led", "color": "red"}]},
                "speed": 50})).json()
            assert run_r["ok"] and run_r["steps"] == 2, run_r
            ft = await (await s.post(f"{base}/api/finetune/start",
                                     json={"epochs": 3, "speed": 50})).json()
            assert ft["ok"], ft
        print("✓ HTTP 路由：/api/config、/api/run、/api/finetune/start 均 OK")
    finally:
        await studio.stop()


async def test_persona():
    """个性化：读写落盘、提示词合成、变更热更新回调。"""
    import tempfile
    from pathlib import Path
    from robot_server.personalization import Personalization

    tmp = Path(tempfile.gettempdir()) / "persona_smoke.json"
    tmp.unlink(missing_ok=True)
    p = Personalization(tmp)
    fired = []
    async def hook(profile):
        fired.append(profile["child_age"])
    p.subscribe(hook)
    p.update({"child_name": "糖糖", "child_age": 6, "interests": "恐龙, 画画",
              "forbidden_topics": ["恐怖故事"], "custom_prompt": "睡前轻声说话"})
    await asyncio.sleep(0)  # 让热更新回调跑完
    prompt = p.voice_prompt("基础提示词")
    assert "糖糖" in prompt and "6 岁" in prompt and "恐龙" in prompt \
        and "恐怖故事" in prompt and "睡前轻声说话" in prompt, prompt
    assert "5 块" in p.codegen_hint(), p.codegen_hint()  # 6 岁 → easy 档
    assert fired == [6], fired
    # 重新加载 → 持久化生效
    p2 = Personalization(tmp)
    assert p2.profile()["child_name"] == "糖糖"
    tmp.unlink(missing_ok=True)
    print("✓ 个性化：落盘/合成/热更新回调 OK")


async def test_parent_http():
    """真起家长端在随机端口，验证画像保存与预览路由。"""
    import aiohttp
    import tempfile
    from pathlib import Path
    from robot_server.parent.server import ParentPortal
    from robot_server.personalization import Personalization

    tmp = Path(tempfile.gettempdir()) / "persona_smoke2.json"
    tmp.unlink(missing_ok=True)
    cfg = Config()
    cfg.parent_host = "127.0.0.1"
    cfg.parent_port = testkit.free_port()
    bus = EventBus()
    portal = ParentPortal(cfg, bus, Personalization(tmp, bus=bus))
    await portal.start()
    try:
        async with aiohttp.ClientSession() as s:
            base = f"http://127.0.0.1:{cfg.parent_port}"
            r = await s.post(f"{base}/api/profile",
                             json={"child_name": "小北", "child_age": 10})
            data = await r.json()
            assert data["ok"] and data["profile"]["child_name"] == "小北", data
            pv = await (await s.get(f"{base}/api/prompt/preview")).json()
            assert "小北" in pv["voice_prompt"] and "10 岁" in pv["codegen_hint"], pv
            page = await (await s.get(base)).text()
            assert "家长中心" in page
        print("✓ 家长端 HTTP：/api/profile、/api/prompt/preview、页面 UTF-8 均 OK")
    finally:
        await portal.stop()
        tmp.unlink(missing_ok=True)


async def test_contract():
    """对齐契约：JSON 里声明的每条路由在真实服务器上都得存在（Android APP 同源引用）。"""
    import aiohttp
    from robot_server import contract
    from robot_server.parent.server import ParentPortal
    from robot_server.personalization import Personalization
    from robot_server.studio.server import Studio

    doc = contract.load()
    assert doc["ir_version"] == ir.IR_VERSION, "契约 ir_version 与 ir.py 不一致"

    cfg = Config()
    cfg.camera_enabled = False
    cfg.twin_enabled = False  # 只验路由存在，不需要真渲染
    cfg.studio_host = cfg.parent_host = "127.0.0.1"
    # 端口动态取：8094/8095 落在 Windows 的 excluded port range 里时，bind 会直接
    # PermissionError(10013)，而那和"路由不存在"看起来完全是两回事。
    cfg.studio_port, cfg.parent_port = testkit.free_port(), testkit.free_port()
    assert doc["portals"]["studio"]["default_port"] == Config().studio_port
    assert doc["portals"]["parent"]["default_port"] == Config().parent_port

    bus = EventBus()
    studio = Studio(cfg, bus, frames=None)
    portal = ParentPortal(cfg, bus, Personalization("personalization.json", bus=bus))
    await studio.start()
    await portal.start()
    try:
        async with aiohttp.ClientSession() as s:
            for name, port in (("studio", cfg.studio_port), ("parent", cfg.parent_port)):
                spec = doc["portals"][name]
                base = f"http://127.0.0.1:{port}"
                # /api/contract 必须回同一份契约
                served = await (await s.get(base + spec["contract"])).json()
                assert served["contract_version"] == doc["contract_version"]
                # 声明的路由不能 404（GET 探测；POST-only 路由回 405 也算存在）
                for route in [spec["entry"], spec["health"], *spec["routes"]]:
                    if (route.endswith("/ws") or "stream" in route
                            or route.endswith((".jpg", ".mjpg"))):
                        # WS/图像路由不用 GET 探测：没帧的时候本来就该回 404
                        continue
                    r = await s.get(base + route)
                    assert r.status != 404, f"{name}{route} 在服务器上不存在(404)"
    finally:
        await studio.stop()
        await portal.stop()
    print("✓ 对齐契约：ir_version/端口/全部声明路由 与真实服务器一致")


async def test_detect_session():
    """数字识别会话：进页面才替换、离开就恢复、锁定不受心跳约束、过期不硬发。"""
    from robot_server.detect.session import DetectSession

    cfg = Config()
    cfg.detect_arm_ttl = 2.0
    bus = EventBus()
    s = DetectSession(cfg, bus)
    assert not s.armed and not s.wants_rectified, "没人进页面时不该替换，也不该算矫正"

    s.heartbeat(armed=True)
    assert s.armed and s.wants_rectified
    s.release()
    assert not s.armed, "离开页面必须立刻恢复原图"

    # 锁定：不靠心跳也保持替换
    s.set_locked(True)
    assert s.armed
    s.set_locked(False)

    # 只看不替换：仍要算矫正（页面右边那路要显示），但不动送模型的画面
    s.heartbeat(armed=False)
    assert s.wants_rectified and not s.armed

    s.heartbeat(armed=True)
    await s.publish({"ok": True, "score": 0.9}, annotated_jpeg=b"a",
                    rectified_jpeg=b"rect", rectified_size=(120, 90))
    assert s.take_rectified(max_age_s=5.0) == b"rect" and s.swapped == 1
    s.rectified_ts -= 10.0  # 把这张矫正图放旧：镜头移开、几秒没检到的情形
    assert s.take_rectified(max_age_s=3.0) is None, "过期的矫正图不能顶替原图"
    assert s.swap_missed == 1
    st = s.status()
    assert st["armed"] and st["rectified_size"] == [120, 90], st

    # 总开关关掉后，无论页面怎么点都不替换
    cfg.detect_to_model = False
    s.heartbeat(armed=True)
    assert not s.armed, "DETECT_TO_MODEL=false 时必须完全退回原图链路"
    print("✓ 数字识别：进/出页面切换替换、锁定、过期回退、总开关 均正确")


async def test_report():
    """评价报告：证据采集 + 无 key 时的本地确定性评分。"""
    from robot_server.studio.report import DIMENSIONS, ReportBuilder, SessionRecorder

    cfg = Config()
    cfg.dashscope_api_key = ""          # 强制走本地兜底
    cfg.report_dir = "data/reports_smoke"
    bus = EventBus()
    rec = SessionRecorder(cfg, bus)
    await rec.start()
    try:
        bus.log("info", "用户", "🧑 为什么天会下雨呀？")
        bus.log("info", "机器人", "🤖 云里的小水滴变重了就掉下来。")
        bus.log("info", "用户", "🧑 那我们来编个程序好不好")
        bus.log("info", "vibe", "语音编程需求：向前走然后招手")
        bus.log("info", "tool", "已执行 play_sequence({'name': 'wave'})")
        bus.log("info", "camera", "这条不该进证据（内部日志）")
        await asyncio.sleep(0.2)

        ev = rec.collect()
        kinds = {e["kind"] for e in ev.entries}
        assert kinds == {"child", "robot", "program", "action"}, kinds
        assert ev.metrics["child_turns"] == 2 and ev.metrics["questions"] >= 1, ev.metrics
        assert ev.metrics["programs"] == 1 and ev.metrics["actions"] == 1

        report = await ReportBuilder(cfg, bus, rec).generate(note="冒烟")
        assert report["engine"] == "local", report["engine"]
        assert set(report["scores"]) == {k for k, _ in DIMENSIONS}, report["scores"]
        assert 0 <= report["overall"] <= 100 and report["highlights"], report
        assert report["metrics"]["child_turns"] == 2
    finally:
        await rec.stop()
    print("✓ 评价报告：证据分类/指标统计正确，无 key 时本地评分可用")


def test_twin_map():
    """数字孪生的换算：raw 0..1000（1 raw = 0.24°）按零位/方向折成 MuJoCo 弧度。"""
    import math

    from robot_server.studio.mujoco_twin import JointMap, _mtw_root

    bus = EventBus()
    jm = JointMap(_mtw_root(), bus)
    if jm.error:
        print("⚠ 跳过数字孪生换算：", jm.error)
        return
    assert len(jm.joints) >= 15, f"共享配置只读到 {len(jm.joints)} 个关节"

    j = jm.joints[0]
    name, rad = jm.radians(j["servo_id"], j["neutral"])
    assert name == j["name"] and abs(rad) < 1e-9, "零位必须对应 0 弧度"

    name, rad = jm.radians(j["servo_id"], j["neutral"] + 100)
    expect = math.radians(100 * 0.24) * j["direction"]
    assert abs(rad - expect) < 1e-9, (rad, expect)
    assert jm.radians(9999, 500) is None, "未知舵机 ID 不该映射到任何关节"
    assert abs(jm.raw_of(j["name"], expect) - (j["neutral"] + 100)) <= 1, "反算 raw 应能回到原值"
    print(f"✓ 数字孪生换算：{len(jm.joints)} 路关节，零位/方向/反算 均一致")


async def test_twin_http():
    """真起一次 MuJoCo 渲染子进程（没装 mujoco 的机器上自动跳过）。"""
    import aiohttp
    from robot_server.studio.server import Studio

    cfg = Config()
    cfg.camera_enabled = False
    cfg.studio_host, cfg.studio_port = "127.0.0.1", testkit.free_port()
    cfg.twin_width, cfg.twin_height = 320, 240
    bus = EventBus()
    studio = Studio(cfg, bus, frames=None)
    await studio.start()
    try:
        async with aiohttp.ClientSession() as s:
            base = f"http://127.0.0.1:{cfg.studio_port}"
            for _ in range(60):
                meta = await (await s.get(f"{base}/api/twin/meta")).json()
                if meta["state"] in ("ready", "failed"):
                    break
                await asyncio.sleep(1.0)
            if meta["state"] != "ready":
                print("⚠ 跳过数字孪生渲染：", meta.get("error") or meta["state"])
                return
            assert meta["joints"], "渲染器就绪却没有关节"
            await s.post(f"{base}/api/twin/source", json={"source": "manual"})
            r = await (await s.post(f"{base}/api/twin/joints",
                                    json={"deg": {meta["joints"][0]["name"]: 30.0}})).json()
            assert r["applied"] == 1, r
            await asyncio.sleep(1.0)
            img = await (await s.get(f"{base}/twin.jpg")).read()
            assert img[:3] == b"\xff\xd8\xff" and len(img) > 2000, len(img)
            meta = await (await s.get(f"{base}/api/twin/meta")).json()
            moved = [j for j in meta["joints"] if j["name"] == meta["joints"][0]["name"]][0]
            assert abs(moved["deg"] - 30.0) < 0.01, moved
            assert meta["frames"] > 1, meta
        print(f"✓ 数字孪生渲染：{meta['model']} 出帧 {meta['frames']} 张 @ {meta['fps']} fps")
    finally:
        await studio.stop()


async def main():
    test_ir_validate()
    await test_interpret()
    test_heuristic()
    await test_finetune()
    await test_http()
    await test_persona()
    await test_parent_http()
    await test_contract()
    await test_detect_session()
    await test_report()
    test_twin_map()
    await test_twin_http()
    print("\n🎉 Studio + 家长端 + 契约 + 数字识别/孪生/评价报告 冒烟全部通过")


if __name__ == "__main__":
    asyncio.run(main())
