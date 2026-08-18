"""点选跟踪离线冒烟测试（**画面来自 mock 板子，不需要摄像头**）。

被跟的东西是 mock 板子合成画面里那颗球，它的轨迹是确定的（`mock_board.ball_position`），
所以这里能断言的不只是"没崩"，而是**跟踪框的中心确实跟着球走**。

覆盖：

* 点一下 → 分割 → 框（SAM 没装时走 OpenCV 区域生长，两种都要给出合理的框）；
* 跟踪器在球移动时一直咬住它，跟丢要如实报"跟丢"而不是跟着背景乱跑；
* 自动攒数据集：YOLO 格式的图 + 标注，框回算得回来；
* 转头跟随：真发到 mock 机器人板的舵机；
* HTTP 路由 + 归一化坐标（网页传 0..1，因为浏览器里的显示尺寸不是真分辨率）。
"""

import asyncio
import shutil
import tempfile
from pathlib import Path

import testkit
from robot_server import boards, teach
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.track import ObjectTracker, available_backends, segment_at_point
from robot_server.track.session import TrackSession
from robot_server.transports.robot_mr import MrRobotConnection

testkit.force_utf8()


def _frame(index: int):
    """mock 板子的合成画面解码成 BGR。"""
    import cv2
    import numpy as np

    from mock_board import render_frame

    jpeg, ball = render_frame(index, (320, 240))
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    return img, ball


def test_segment():
    img, (bx, by) = _frame(0)
    h, w = img.shape[:2]
    res = segment_at_point(img, bx, by)          # 归一化坐标
    assert res.ok, res.reason
    x, y, bw, bh = res.bbox
    cx, cy = (x + bw / 2) / w, (y + bh / 2) / h
    assert abs(cx - bx) < 0.06 and abs(cy - by) < 0.06, \
        f"框中心 ({cx:.3f},{cy:.3f}) 离点的位置 ({bx:.3f},{by:.3f}) 太远"
    # 球的半径是 min(w,h)//9 ≈ 26px，直径 ~53px；框不该框住半张图
    assert 20 < bw < w * 0.5 and 20 < bh < h * 0.5, f"框的尺寸不合理：{bw}×{bh}"
    assert res.polygon, "应该给出轮廓点供网页描边"
    assert all(0 <= px <= 1 and 0 <= py <= 1 for px, py in res.polygon), "轮廓点没归一化"

    miss = segment_at_point(img, 1.4, 0.5)
    assert not miss.ok and "画面外" in miss.reason, miss.reason
    print(f"✓ 点选分割：后端 {res.backend}，框 {res.bbox}，中心误差 "
          f"{abs(cx-bx):.3f}/{abs(cy-by):.3f}，画面外的点被拒绝")


def test_tracker():
    """球在动，框要跟着动。"""
    img, ball = _frame(0)
    seg = segment_at_point(img, *ball)
    assert seg.ok
    tracker = ObjectTracker("auto")
    assert tracker.init(img, seg.bbox), "跟踪器起不来"

    errors = []
    for i in range(1, 26):
        frame, (bx, by) = _frame(i * 2)
        upd = tracker.update(frame)
        assert upd.ok, f"第 {i} 帧就跟丢了：{upd.reason}"
        x, y, w, h = upd.bbox
        errors.append(abs((x + w / 2) / 320 - bx) + abs((y + h / 2) / 240 - by))
    worst = max(errors)
    assert worst < 0.12, f"跟踪偏差太大（最差 {worst:.3f}），框没咬住球"
    print(f"✓ 跟踪：{tracker.backend} 跟了 25 帧，最差中心偏差 {worst:.3f}"
          f"（可用后端：{'/'.join(available_backends())}）")


async def _pump(session, indices, *, expect_update: bool = True) -> None:
    """一帧一帧喂，**每帧都等它真的跑完**再喂下一帧。

    直接连着 feed 再 sleep 是不稳的：`feed()` 忙的时候会丢帧（那是对的，跟旧画面
    没有意义），于是"喂了 30 帧"不等于"跟了 30 次"，测试就会随机地少几次。
    """
    for i in indices:
        if session.state != "tracking":
            break  # 跟丢之后 feed() 直接返回，再等更新就是等超时
        before = session.updates
        frame = _frame(i)[0] if isinstance(i, int) else i
        session.feed(frame)
        if not expect_update:
            continue
        # 重复喂**同一帧**直到它真的被处理：`feed()` 会按 track_fps 节流，也会在忙的
        # 时候丢帧 —— 那是生产环境要的行为，测试这边只能重试，不能假设喂一次必跑一次。
        await testkit.until(lambda: session.updates > before or _refeed(session, frame),
                            timeout=4.0, interval=0.01, what="这一帧跟踪跑完")


def _refeed(session, frame) -> bool:
    session.feed(frame)
    return False


async def test_session_loop():
    tmp = Path(tempfile.mkdtemp(prefix="track_smoke_"))
    cfg = Config.from_env()
    cfg.track_dataset_dir = str(tmp)
    cfg.track_fps = 60.0          # 测试里不要丢帧，每一帧都跟
    cfg.track_sample_every = 3
    bus = EventBus()
    session = TrackSession(cfg, bus)
    try:
        img, ball = _frame(0)
        session.feed(img)
        res = await session.select(*ball, label="小黄球")
        assert res["ok"], res
        assert session.state == "tracking"

        await _pump(session, [i * 2 for i in range(1, 31)])
        assert session.updates == 30, session.updates
        assert session.state == "tracking", f"中途跟丢了：{session.last_error}"
        assert len(session.trail) >= 20, len(session.trail)
        jpeg, seq = session.annotated.snapshot()
        assert jpeg and jpeg[:2] == b"\xff\xd8" and seq > 0, "应该有画好框的 JPEG 给网页"
        st = session.status()
        assert st["bbox_norm"] and st["label"] == "小黄球"
        print(f"✓ 会话：跟了 {session.updates} 帧，轨迹 {len(session.trail)} 个点，"
              f"标注图 {len(jpeg) // 1024} KB")

        # 自动攒数据集：默认是关的，打开之后才存
        assert session.samples == 0, "默认不该偷偷往磁盘写东西"
        session.configure(collect=True)
        await _pump(session, [i * 2 for i in range(31, 61)])
        await testkit.until(lambda: session.samples >= 3, timeout=5.0, what="攒够 3 张样本")
        # 按 stem 取交集，不比两次 glob 的条数：存样本跑在线程里，图先落盘、标注后
        # 落盘，两次 glob 之间正好插进一次写入的话条数就差 1 —— 那是测试自己的竞态。
        images = sorted((tmp / "images").glob("*.jpg"))
        labels = sorted((tmp / "labels").glob("*.txt"))
        paired = {p.stem for p in images} & {p.stem for p in labels}
        assert len(paired) >= 3, (len(images), len(labels), len(paired))
        labels = [p for p in labels if p.stem in paired]
        cls, cx, cy, bw, bh = labels[0].read_text(encoding="utf-8").split()
        assert cls == "0" and all(0 <= float(v) <= 1 for v in (cx, cy, bw, bh)), \
            labels[0].read_text(encoding="utf-8")
        assert (tmp / "classes.txt").read_text(encoding="utf-8").strip() == "小黄球"
        stats = session.dataset_stats()
        # 存样本跑在线程里，可能比上面那次 glob 又多出来几张 —— 只要不少就行
        assert stats["images"] >= len(images), (stats, len(images))
        assert stats["label"] == "小黄球", stats
        print(f"✓ 自动攒数据集：{len(images)} 张图 + {len(labels)} 行 YOLO 标注，"
              f"类别名就是孩子起的那个")

        # 跟丢：喂一张完全空白的画面，必须如实报丢，而不是跟着背景乱跑
        import numpy as np
        blank = np.full((240, 320, 3), 24, np.uint8)
        await _pump(session, [blank] * 6)
        await testkit.until(lambda: session.state == "lost", timeout=4.0, what="判定跟丢")
        assert session.lost_count >= 1 and session.last_error
        print(f"✓ 跟丢：画面里没东西了就报「{session.last_error}」，不假装还跟着")

        session.stop()
        assert session.state == "idle" and session.bbox is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def test_follow_to_board():
    """转头跟随：真发到 mock 机器人板的头部舵机。"""
    cfg = testkit.mr_config()
    cfg.track_fps = 60.0
    cfg.track_follow = True
    bus = EventBus()
    session = TrackSession(cfg, bus)

    async with testkit.boards(robot=True, cfg=cfg) as (rb, _):
        conn = MrRobotConnection(cfg, bus)
        await conn.start()
        boards.set_downlink(conn)
        boards.see(boards.ROLE_ROBOT, rb.host, bus)
        try:
            # 挑一帧球明显偏一边的（死区是 8%，正中间时不该动）
            index = next(i for i in range(200) if _frame(i)[1][0] > 0.72)
            img, ball = _frame(index)
            session.feed(img)
            assert (await session.select(*ball, label="球"))["ok"]
            before = rb.position(cfg.track_head_joint)
            await _pump(session, list(range(index, index + 14)))
            await testkit.until(
                lambda: rb.counts.get(0x0A, 0) >= 1, timeout=5.0, what="板子收到转头命令")
            after = rb.joints[cfg.track_head_joint].target
            assert after != before, f"头部舵机没动：{before} → {after}"
            assert after < before, "球在右边，头应该往那个方向转（目标值变小）"
            print(f"✓ 转头跟随：头部舵机 {cfg.track_head_joint} 收到 "
                  f"{rb.counts.get(0x0A)} 条命令，{before} → {after}")
        finally:
            session.stop()
            await conn.stop()
            boards.forget()


async def test_http():
    import aiohttp
    from robot_server.studio.server import Studio

    cfg = Config.from_env()
    cfg.studio_port = testkit.free_port()
    cfg.studio_host = "127.0.0.1"
    cfg.twin_enabled = False
    cfg.report_enabled = False
    cfg.track_fps = 60.0
    bus = EventBus()
    session = TrackSession(cfg, bus)
    studio = Studio(cfg, bus, track=session)
    await studio.start()
    base = f"http://127.0.0.1:{cfg.studio_port}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/track") as r:
                assert r.status == 200 and "点选跟踪" in await r.text()
            async with s.get(f"{base}/api/track/status") as r:
                st = await r.json()
                assert st["enabled"] and st["state"] == "idle", st
            # 还没有画面时点选：要如实说没画面，而不是 500
            async with s.post(f"{base}/api/track/select", json={"x": .5, "y": .5}) as r:
                assert r.status == 409, r.status
                assert "画面" in (await r.json())["error"]
            async with s.post(f"{base}/api/track/select", json={"y": .5}) as r:
                assert r.status == 400, "缺坐标应该 400"

            img, ball = _frame(0)
            session.feed(img)
            async with s.post(f"{base}/api/track/select",
                              json={"x": ball[0], "y": ball[1], "label": "球"}) as r:
                sel = await r.json()
                assert sel["ok"] and sel["bbox_norm"], sel
                assert all(0 <= v <= 1 for v in sel["bbox_norm"]), sel["bbox_norm"]
            async with s.post(f"{base}/api/track/config", json={"collect": True}) as r:
                assert (await r.json())["collect"] is True
            async with s.get(f"{base}/api/track/dataset") as r:
                assert "images" in await r.json()
            async with s.post(f"{base}/api/track/stop", json={}) as r:
                assert (await r.json())["state"] == "idle"
        print("✓ HTTP：/track 页面、状态、归一化点选、开关、数据集、停止都通了")
    finally:
        await studio.stop()


async def main():
    teach.reset()
    test_segment()
    test_tracker()
    await test_session_loop()
    await test_follow_to_board()
    await test_http()
    hits = teach.snapshot()["nodes"]["a.track"]["count"]
    assert hits > 0, "跟踪应该在教学流程图上点亮「点选跟踪」那个盒子"
    print(f"✓ 教学可视化：跟踪节点亮了 {hits} 次")
    print("\n点选跟踪：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
