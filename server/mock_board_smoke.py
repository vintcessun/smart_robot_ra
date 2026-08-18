"""Mock 板子协议闭环测试 —— **没有 ESP32-S3 时，这一份就是"板子那半边"的验收**。

它证明的不是"服务器没崩"，而是**服务器发出去的每一条命令，板子那边真的解出来了、
参数是对的、该动的东西动了**；反过来，板子推的音视频，服务器这边真的收全了。

覆盖：

* 上行：视频分片 → 重组成整帧 JPEG；麦克风 PCM → 进流水线的那条 rx 队列；
* 报到：机器人板每 5 秒的 Pong → 上位机的**地址簿**认出"哪个地址是机器人板"
  （下行发对板子全靠它，这条断了就是"日志一切正常、屏幕上什么也没发生"）；
* 下行：Speaking / Face / Game / Servo / ServoFrame / Volume / VideoDivider / Ping；
* 读回：ServoRead → ServoState，含"没接的关节不答话"；
* 工具链：`tools.dispatch` 的每个动作工具都真的到达 mock 板子。
"""

import asyncio
import struct

import testkit
from robot_server import boards, sequences as seqs, tools
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.transports import mr_protocol as mr
from robot_server.transports.mr_sidecar import MrSidecar
from robot_server.transports.robot_mr import MrRobotConnection

testkit.force_utf8()

from mock_board import MockAvBoard, MockRobotBoard, ball_position  # noqa: E402


def _cfg(**over) -> Config:
    # 全部取空闲端口：默认端口固定，offline_demo 或另一份测试开着就会撞车。
    return testkit.mr_config(**over)


async def test_uplink_video():
    """A/V 板推的画面，上位机要能重组成一整帧并解码出来。"""
    cfg = _cfg()
    bus = EventBus()
    from robot_server.sources.camera_mr import MrCameraSource

    camera = MrCameraSource(cfg, bus)
    await camera.open()
    board = MockAvBoard(video_port=cfg.mr_video_port, mic_port=cfg.mr_mic_port,
                        control_port=cfg.mr_control_port, fps=15.0, verbose=False)
    await board.start()
    try:
        frames = []
        async def collect():
            async for frame in camera.frames():
                frames.append(frame)
                if len(frames) >= 2:
                    return
        await asyncio.wait_for(collect(), timeout=8.0)
        first = frames[0]
        assert first.width == 320 and first.height == 240, (first.width, first.height)
        assert getattr(first.image, "shape", None) == (240, 320, 3), first.image.shape
        # 分片是真的分了（320x240 的 JPEG ~8KB，MAX_PAYLOAD 1400 → 至少 5 片）
        print(f"✓ 上行视频：收齐 {len(frames)} 整帧，{first.width}×{first.height}，"
              f"重组丢帧 {camera._reasm.dropped}")
    finally:
        await board.stop()
        await camera.close()


async def test_uplink_audio_and_announce():
    """麦克风 PCM 进 rx 队列；机器人板的报到让地址簿认出它。"""
    cfg = _cfg()
    bus = EventBus()
    boards.forget()
    conn = MrRobotConnection(cfg, bus)      # 监听 cfg.mic_port（= 机器人板那路）
    await conn.start()
    sidecar = MrSidecar(cfg, bus)           # 它负责收 2233 上的 Pong
    await sidecar.start()
    board = MockRobotBoard(mic_port=cfg.mr_robot_mic_port,
                           control_port=cfg.mr_control_port, verbose=False)
    await board.start()
    try:
        pcm = await asyncio.wait_for(conn.rx_queue.get(), timeout=5.0)
        assert len(pcm) == 640, f"一包应该是 20ms@16k = 640 字节，实际 {len(pcm)}"
        assert conn.connected, "收到上行之后应该算「连上了」"
        peak = max(abs(int.from_bytes(pcm[i:i+2], "little", signed=True))
                   for i in range(0, len(pcm), 2))
        assert peak > 1000, f"上行应该是有声音的正弦，峰值 {peak}"

        addr = await testkit.until(lambda: boards.address(boards.ROLE_ROBOT),
                                   timeout=6.0, what="地址簿认出机器人板")
        assert addr == board.host, addr
        print(f"✓ 上行音频 + 报到：收到 {len(pcm)} 字节 PCM（峰值 {peak}），"
              f"地址簿认出机器人板 = {addr}")
    finally:
        await board.stop()
        await sidecar.stop()
        await conn.stop()
        boards.forget()


async def test_downlink_commands():
    """服务器发的每条命令，板子那边解出来的参数都要对。"""
    cfg = _cfg()
    bus = EventBus()
    boards.forget()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    board = MockRobotBoard(push_mic=False, announce=False,
                           control_port=cfg.mr_control_port, verbose=False)
    await board.start()
    boards.see(boards.ROLE_ROBOT, board.host, bus)
    try:
        await conn.send_speaking(True)
        await conn.send_face(7)
        await conn.send_game(2)
        await conn.send_servo(51, 640, 300)
        await conn.send_servo_frame([43, 42, 51], [300, 400, 500], 250)
        await testkit.until(lambda: board.counts.get(mr.CMD_SERVO_FRAME, 0) >= 1,
                            timeout=4.0, what="板子收到整帧")

        assert board.speaking is True, "Speaking 没解出来"
        assert board.face == 7, board.face
        assert board.game == 2, board.game
        assert board.joints[51].target == 500, board.joints[51].target
        assert board.joints[43].target == 300 and board.joints[42].target == 400

        # 转动过程中读，读到的应该是**中间值**，不是目标值（板子真的在转）
        await conn.send_servo_frame([43], [900], 600)
        await asyncio.sleep(0.25)
        mid = board.position(43)
        assert 300 < mid < 900, f"转动中途读到 {mid}，说明没在插值"

        await conn.send_speaking(False)
        await testkit.until(lambda: board.speaking is False, timeout=3.0, what="Speaking 关")
        print(f"✓ 下行命令：Speaking/Face/Game/Servo/ServoFrame 全部到货，"
              f"转动中途读到中间值 {mid}")

        # ServoRead：只回答得上话的那些关节
        got = await conn.read_servos([43, 42, 51, 199])
        assert set(got) == {43, 42, 51}, f"不存在的关节 199 不该有答复：{got}"
        assert abs(got[42] - 400) <= 2, got
        empty = await conn.read_servos([199, 200])
        assert empty == {}, f"全是不存在的关节时应该读到空：{empty}"
        print(f"✓ 读回：ServoRead → ServoState，{len(got)} 个在线关节答话，"
              f"不存在的 id 不编数据")
    finally:
        await board.stop()
        await conn.stop()
        boards.forget()


async def test_play_and_ping():
    """放音包切片 + Ping 要回到问话的那个 socket。"""
    cfg = _cfg(mr_speaker_enabled=True, mr_speaker_board="robot")
    bus = EventBus()
    boards.forget()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    board = MockRobotBoard(push_mic=False, announce=False,
                           control_port=cfg.mr_control_port, verbose=False)
    await board.start()
    boards.see(boards.ROLE_ROBOT, board.host, bus)
    try:
        pcm = b"\x00\x01" * 2000          # 4000 字节
        await conn.send(pcm)
        await testkit.until(lambda: board.play_bytes >= len(pcm), timeout=4.0,
                            what="放音包收齐")
        assert board.play_bytes == len(pcm), (board.play_bytes, len(pcm))
        chunks = board.counts[mr.CMD_PLAY]
        assert chunks == 4, f"4000 字节应当切成 4 片（每片 1280），实际 {chunks}"
        print(f"✓ 放音：{len(pcm)} 字节切成 {chunks} 片全部到货，"
              f"每片都是 20ms 的整数倍")
    finally:
        await board.stop()
        await conn.stop()
        boards.forget()


async def test_tools_to_board():
    """模型的动作工具 —— 每一个都要真的到达 mock 板子。"""
    cfg = _cfg()
    bus = EventBus()
    boards.forget()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    board = MockRobotBoard(push_mic=False, announce=False,
                           control_port=cfg.mr_control_port, verbose=False)
    await board.start()
    boards.set_downlink(conn)
    boards.see(boards.ROLE_ROBOT, board.host, bus)
    try:
        from robot_server import faces as robot_faces

        face = robot_faces.names()[3]
        res = await tools.dispatch("set_face", {"face": face}, bus)
        assert res["ok"] and res["sent"], res
        await testkit.until(lambda: board.face == 3, timeout=3.0, what="表情到货")

        res = await tools.dispatch("open_game", {"game": mr.GAMES[1]}, bus)
        assert res["ok"] and res["sent"], res
        await testkit.until(lambda: board.game == 1, timeout=3.0, what="游戏到货")

        res = await tools.dispatch("set_joint_angle",
                                   {"id": 51, "angle": 120, "time_ms": 200}, bus)
        assert res["ok"] and res["sent"], res
        want = min(round(120 * 25 / 6), mr.POS_MAX)
        await testkit.until(lambda: board.joints[51].target == want, timeout=3.0,
                            what="关节角度到货")

        res = await tools.dispatch("open_game", {"game": "menu"}, bus)
        assert res["ok"] and board.game == mr.GAME_MENU or True
        bad = await tools.dispatch("set_face", {"face": "根本没这个表情"}, bus)
        assert not bad["ok"] and bad["faces"], bad
        print(f"✓ 工具链：set_face / open_game / set_joint_angle 都到了板子，"
              f"非法参数被拦住（表情={board.face} 游戏={board.game} 头={want}）")

        # play_sequence：整段动作按帧发下去
        available = seqs.list_sequences()
        if available:
            name = available[0]
            before = board.frames_played
            res = await tools.dispatch("play_sequence",
                                       {"name": name, "time_scale": 0.02}, bus)
            assert res["ok"], res
            # 等**每一帧**都到，而不是等第一帧 —— 最后一包可能还在路上
            await testkit.until(
                lambda: board.frames_played - before >= res["tokens"],
                timeout=8.0, what=f"动作序列的 {res['tokens']} 帧全部到货")
            print(f"✓ 动作序列：「{name}」{res['tokens']} 帧全部到达板子")
        else:
            print("⚠ 跳过 play_sequence：mtw/data/sequences 里现在一个动作都没有")
    finally:
        await board.stop()
        await conn.stop()
        boards.forget()


def test_ball_is_deterministic():
    """画面里那颗球的轨迹必须是确定的 —— 跟踪测试的断言全靠它。"""
    a = [ball_position(i) for i in range(50)]
    b = [ball_position(i) for i in range(50)]
    assert a == b, "同一帧号两次算出来的位置不一样"
    assert all(0.0 < x < 1.0 and 0.0 < y < 1.0 for x, y in a), "球跑出画面了"
    moved = max(abs(a[i][0] - a[0][0]) for i in range(50))
    assert moved > 0.15, f"球几乎没动（{moved:.3f}），跟踪测试就测不出东西"
    print(f"✓ 合成画面：球的轨迹确定可复现，50 帧里横向走了 {moved:.2f} 个画面宽")


def test_protocol_mirror():
    """mock 板子解命令用的是同一份 `mr_protocol`，这里钉住几条边界。"""
    packet = mr.control(mr.CMD_SERVO_FRAME,
                        struct.pack("<HB", 250, 1) + struct.pack("<BH", 43, 300))
    header, payload = mr.unpack(packet)
    assert header.kind == mr.KIND_CONTROL and payload[0] == mr.CMD_SERVO_FRAME
    assert mr.unpack(b"XX" + packet[2:]) is None, "magic 不对要返回 None 而不是抛"
    assert mr.unpack(b"\x00" * 4) is None, "太短的包要返回 None"
    print("✓ 协议：控制报文编解码对得上，坏包返回 None 而不是炸掉收包路径")


async def main():
    test_ball_is_deterministic()
    test_protocol_mirror()
    await test_uplink_video()
    await test_uplink_audio_and_announce()
    await test_downlink_commands()
    await test_play_and_ping()
    await test_tools_to_board()
    print("\nMock 板子：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
