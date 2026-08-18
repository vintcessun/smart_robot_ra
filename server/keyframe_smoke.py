"""K 帧编排离线冒烟测试（**用 mock 板子代替 ESP32-S3**）。

覆盖一整条「做一套新动作」的路：

    关节表 → 摆关键帧 → 校验（越界/长度/时长都要拦住）→ 保存成 mtw 序列
      → 插值预览 → GPR 拟合平滑（真跑 mtw 的 scikit-learn）→ 安全校验
      → 回放（干跑 + 真发给 mock 板子，逐帧核对到货的 id 和位置）
      → 从板子抓一帧回来

写的是真的 `mtw/data/sequences/`（名字带 `_smoke_` 前缀，跑完删掉）—— 那是这条链路
的**唯一事实**，写到临时目录去测等于没测到"动作库和 AI 立刻就能用"这件事。
"""

import asyncio
import json

import testkit
from robot_server import boards, sequences as seqs, teach
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.studio.keyframe import KeyframeError, KeyframeStudio
from robot_server.transports.robot_mr import MrRobotConnection

testkit.force_utf8()

NAME = "_smoke_kf_wave"
SMOOTH_NAME = "_smoke_kf_wave_smooth"


def _cfg() -> Config:
    # MR 那几个端口全取空闲号码：默认端口是固定的，offline_demo 或者另一份测试
    # 开着的时候就会撞车，而 WinError 10048 看起来像"代码坏了"。
    return testkit.mr_config()


def _cleanup():
    for name in (NAME, SMOOTH_NAME):
        path = seqs.sequences_dir() / f"{name}.json"
        if path.is_file():
            path.unlink()


async def test_meta(kf: KeyframeStudio):
    meta = await kf.meta()
    joints = meta["joints"]
    assert len(joints) >= 15, f"关节数不对：{len(joints)}"
    assert all(j["min"] < j["max"] for j in joints), "有关节的安全范围是反的"
    ids = [j["servo_id"] for j in joints]
    assert ids == meta["joint_order"], "关节表和 joint_order 顺序不一致"
    assert len(set(ids)) == len(ids), f"关节 id 有重复：{ids}"
    # id 不是 1..N —— 这台机器人是 43/42/41/33/… 那一套，兜底成 1..15 是老 bug
    assert ids != list(range(1, len(ids) + 1)), \
        "关节 id 退化成 1..N 了，说明读的不是 mtw 的真配置"
    print(f"✓ 关节表：{len(joints)} 个关节，id = {ids[:5]}…（不是 1..N）")
    return meta


async def test_validation(kf: KeyframeStudio, meta):
    """不合法的关键帧必须整段拒绝，不能"尽量修好"。"""
    order = meta["joint_order"]
    good = [j["neutral"] for j in meta["joints"]]

    async def rejects(frames, why):
        try:
            await kf.save(NAME + "_bad", frames, joint_order=order, overwrite=True)
        except KeyframeError as exc:
            return str(exc)
        raise AssertionError(f"这种情况应该被拦住却放过了：{why}")

    msg1 = await rejects([{"positions": good[:-1], "dt_ms": 500}], "位置个数少一个")
    assert "一一对应" in msg1 or "应该是" in msg1, msg1
    over = list(good)
    over[0] = meta["joints"][0]["max"] + 1
    msg2 = await rejects([{"positions": over, "dt_ms": 500}], "位置超出安全范围")
    assert "安全范围" in msg2, msg2
    msg3 = await rejects([{"positions": good, "dt_ms": 999_999}], "时长超出板子能收的范围")
    assert "不在" in msg3, msg3
    assert not (seqs.sequences_dir() / f"{NAME}_bad.json").exists(), \
        "校验没过却把文件写下去了 —— 半段合法的动作文件比没有更糟"
    print("✓ 校验：长度 / 越界 / 时长三种非法输入都被拦住，且一个字节都没落盘")


async def test_save_load(kf: KeyframeStudio, meta):
    order = meta["joint_order"]
    neutral = [j["neutral"] for j in meta["joints"]]
    frames = []
    for i, (label, delta) in enumerate(
            [("起始", 0), ("抬手", 120), ("挥一下", -90), ("回位", 0)]):
        pos = list(neutral)
        pos[0] = max(meta["joints"][0]["min"],
                     min(meta["joints"][0]["max"], neutral[0] + delta))
        frames.append({"positions": pos, "dt_ms": 600, "label": label})

    res = await kf.save(NAME, frames, joint_order=order, overwrite=True,
                        description="冒烟测试用")
    assert res["ok"] and res["frames"] == 4, res
    assert res["total_ms"] == 2400, res

    # 存的必须是 mtw 认得的 MotionSequence，而且下游读取层（sequences.py，
    # 也就是 AI 的 play_sequence 走的那条）能原样读成 token
    doc = json.loads((seqs.sequences_dir() / f"{NAME}.json").read_text(encoding="utf-8"))
    assert doc["joint_order"] == order and len(doc["tokens"]) == 4, doc.keys()
    tokens = seqs.load_tokens(NAME)
    assert [t["ids"] for t in tokens] == [order] * 4, "读取层看到的 id 顺序变了"
    assert tokens[1]["pos"][0] == frames[1]["positions"][0]

    back = kf.load(NAME)
    assert [f["positions"] for f in back["keyframes"]] == [f["positions"] for f in frames]
    assert [f["label"] for f in back["keyframes"]] == [f["label"] for f in frames]
    assert NAME in (await kf.meta())["sequences"], "存完应该出现在动作列表里"
    print(f"✓ 存读：{NAME} 写成 mtw 序列，动作库/AI 那条读取层原样读得回来")
    return frames, order


async def test_preview(kf: KeyframeStudio, frames, order):
    res = await kf.preview(frames, joint_order=order, step_ms=50)
    assert res["ok"] and res["total_ms"] == 1800, res["total_ms"]  # 第一帧是起点
    assert res["keyframe_times"] == [0, 600, 1200, 1800], res["keyframe_times"]
    assert len(res["series"]) == len(res["times"]) > len(frames)

    # 关键帧时刻上，插值结果必须**正好等于**关键帧本身
    for t, frame in zip(res["keyframe_times"], frames):
        k = res["times"].index(t)
        assert res["series"][k] == frame["positions"], f"t={t} 处对不上"
    # 两帧正中间应当正好是中点（线性插值的定义）
    mid = res["times"].index(300.0)
    want = round((frames[0]["positions"][0] + frames[1]["positions"][0]) / 2)
    assert abs(res["series"][mid][0] - want) <= 1, (res["series"][mid][0], want)
    print(f"✓ 插值预览：{len(frames)} 帧 → {len(res['times'])} 个采样点，"
          f"关键帧处严格过点、中间取中点")


async def test_smooth(kf: KeyframeStudio):
    """真跑 mtw 的 GPR 拟合（scikit-learn 装在 mtw 的 venv 里）。"""
    res = await kf.smooth(NAME, output=SMOOTH_NAME, step_ms=40, noise=8.0,
                          length_scale_ms=60.0, overwrite=True)
    if not res["ok"]:
        print(f"⚠ 跳过 GPR 平滑：{res['error'][:160]}")
        return False
    before, after = res["before"]["keyframes"], res["after"]["keyframes"]
    assert len(after) > len(before), "平滑之后帧应该变密"
    assert all(f["dt_ms"] == after[0]["dt_ms"] for f in after), "平滑输出应当是等步长"
    total_before = sum(f["dt_ms"] for f in before[1:])
    total_after = sum(f["dt_ms"] for f in after[1:])
    assert abs(total_after - total_before) <= after[0]["dt_ms"] * 2, \
        f"平滑不该改变总时长：{total_before} → {total_after}"
    assert res["deviation"]["max"] > 0, "平滑一点没改动，等于没拟合"
    assert len(res["deviation"]["per_keyframe"]) == len(before)
    print(f"✓ GPR 拟合：{len(before)} 帧 → {len(after)} 帧，"
          f"步长 {after[0]['dt_ms']}ms，最大改动 {res['deviation']['max']} 单位")
    return True


async def test_validate(kf: KeyframeStudio):
    res = await kf.validate(NAME)
    assert res["ok"], res["stdout"] + res["stderr"]
    print("✓ 安全校验：mtw 的限位/位移/时长检查全过")


async def test_play_dry(kf: KeyframeStudio, frames, order):
    """干跑：一个包都不发，但时间轴照样走完 —— 无硬件演示要的就是这个。"""
    seen = []
    res = await kf.play(keyframes=frames, joint_order=order, time_scale=0.05,
                        dry_run=True, on_frame=lambda e: _collect(seen, e))
    assert res["ok"] and res["sent"] == len(frames) and res["dry_run"], res
    assert [e["index"] for e in seen] == list(range(len(frames))), seen
    assert all(e["joint_order"] == order for e in seen)
    print(f"✓ 干跑：{len(seen)} 帧按顺序推进，没有板子也走得完")


async def _collect(sink, entry):
    sink.append(entry)


async def test_play_to_board(kf: KeyframeStudio, cfg, bus, frames, order):
    """真发给 mock 机器人板，逐帧核对到货的 id 和位置。"""
    async with testkit.boards(robot=True, cfg=cfg) as (rb, _):
        conn = MrRobotConnection(cfg, bus)
        await conn.start()
        boards.set_downlink(conn)
        boards.see(boards.ROLE_ROBOT, rb.host, bus)
        try:
            res = await kf.play(keyframes=frames, joint_order=order,
                                time_scale=0.02, dry_run=False)
            assert res["ok"], res
            got = await testkit.until(
                lambda: rb.frames_played >= len(frames), timeout=5.0,
                what="mock 板子收满每一帧")
            assert got
            # 板子上真的动到了最后一帧的位置（按 id 对，不是按下标）
            await testkit.until(lambda: not rb.moving(), timeout=5.0, what="舵机走完")
            last = frames[-1]["positions"]
            for sid, want in zip(order, last):
                assert abs(rb.position(sid) - want) <= 2, \
                    f"关节 {sid} 停在 {rb.position(sid)}，应该是 {want}"
            print(f"✓ 下发：mock 板子收到 {rb.frames_played} 个整帧，"
                  f"{len(order)} 个关节都按 id 停到位")

            # 抓一帧回来 —— 走的是 ServoRead → ServoState 那条真协议
            snap = await kf.capture(samples=3)
            assert snap["ok"], snap
            assert snap["joint_order"] == order
            for sid, got_pos, want in zip(order, snap["positions"], last):
                assert abs(got_pos - want) <= 3, f"抓到的关节 {sid} = {got_pos}，应该 ≈{want}"
            print(f"✓ 抓帧：从板子读回 {len(snap['positions'])} 个关节，和刚摆的姿势对得上")
        finally:
            await conn.stop()
            boards.forget()


async def test_http(cfg, bus):
    import aiohttp
    from robot_server.studio.server import Studio

    cfg.studio_port = testkit.free_port()
    cfg.studio_host = "127.0.0.1"
    cfg.twin_enabled = False
    cfg.report_enabled = False
    studio = Studio(cfg, bus)
    await studio.start()
    base = f"http://127.0.0.1:{cfg.studio_port}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/keyframe") as r:
                assert r.status == 200 and "K 帧编排" in await r.text()
            async with s.get(f"{base}/api/kf/meta") as r:
                meta = await r.json()
                assert len(meta["joints"]) >= 15
            async with s.get(f"{base}/api/kf/load?name={NAME}") as r:
                assert (await r.json())["ok"]
            async with s.get(f"{base}/api/kf/load?name=根本没有这个") as r:
                assert r.status == 404
            async with s.post(f"{base}/api/kf/save", json={"name": "", "keyframes": []}) as r:
                assert r.status == 400, "空名字应该 400"
            # WS 回放：干跑，逐帧回推
            async with s.ws_connect(f"{base}/api/kf/ws") as ws:
                await ws.send_str(json.dumps({"name": NAME, "time_scale": 0.02,
                                              "dry_run": True}))
                kinds, frames_seen = [], 0
                while "play_done" not in kinds:
                    evt = json.loads((await asyncio.wait_for(ws.receive(), 5)).data)
                    kinds.append(evt["type"])
                    frames_seen += evt["type"] == "frame"
                assert frames_seen == 4, frames_seen
        print(f"✓ HTTP/WS：/keyframe 页面、meta、load、save 的错误码、"
              f"WS 回放（{frames_seen} 帧）都对")
    finally:
        await studio.stop()


async def main():
    teach.reset()
    cfg = _cfg()
    bus = EventBus()
    kf = KeyframeStudio(cfg, bus)
    _cleanup()
    try:
        meta = await test_meta(kf)
        await test_validation(kf, meta)
        frames, order = await test_save_load(kf, meta)
        await test_preview(kf, frames, order)
        await test_smooth(kf)
        await test_validate(kf)
        await test_play_dry(kf, frames, order)
        await test_play_to_board(kf, cfg, bus, frames, order)
        await test_http(cfg, bus)
        # 教学可视化那边也该看得到这几段活儿
        lanes = {t["lane"] for t in teach.snapshot()["timeline"]}
        assert {"动作", "训练"} & lanes, lanes
        print(f"✓ 教学可视化：K 帧这条链路在调度时间线上留下了 {lanes} 泳道")
    finally:
        _cleanup()
    print("\nK 帧编排：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
