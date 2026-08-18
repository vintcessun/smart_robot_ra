"""YOLO 部署冒烟测试 —— 挑权重、**点了才加载**、在实时画面上真跑。

这一页要守住的第一条规矩是**懒加载**：服务器起来、页面列权重、看状态，全程一行
torch 都不该被 import。只有 `load()` 那一下才碰。这条规矩很容易在改代码时被无意
打破（顶上加一句 `import torch` 就破了），所以这里用 `sys.modules` 直接钉住。

覆盖：

* 列权重 —— 内置的（vision/weights）和刚训出来的（finetune_runs，带 manifest）；
* **懒加载** —— 列表/状态阶段 torch 没被 import；
* 加载 —— 类别表、设备、耗时都对；只允许加载列表里的路径；
* 推理 —— 喂 mock 板子的合成画面，真出框，标注图能出；
* 卸载 —— 卸完不再推理；
* 数字孪生**也是进去才加载** —— 服务器起来时渲染器不该在跑。
"""

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

import testkit
from robot_server.bus import EventBus
from robot_server.studio import deploy as deploy_mod
from robot_server.studio.deploy import DeploySession

testkit.force_utf8()


def _frame(index: int = 0):
    import cv2
    import numpy as np

    from mock_board import render_frame

    jpeg, ball = render_frame(index, (320, 240))
    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR), ball


def test_lists_without_touching_torch():
    """列权重、看状态都不该把 torch 拉进来。"""
    weights = deploy_mod.list_weights()
    assert weights, "vision/weights 里一个权重都没有？"
    builtin = [w for w in weights if w["source"] == "builtin"]
    assert any(w["name"] == "yolov8n" for w in builtin), [w["name"] for w in builtin]
    assert all(Path(w["path"]).is_file() for w in weights)

    cfg = testkit.mr_config()
    session = DeploySession(cfg, EventBus())
    st = session.status()
    assert st["loaded"] is False and st["model"] is None, st
    session.feed(_frame()[0])          # 没加载模型时喂帧应当什么都不做
    assert session.frames == 0, "没加载模型却在数帧"

    # 这份测试是**单独一个进程**跑的，所以这条断言才有意义
    assert "torch" not in sys.modules and "ultralytics" not in sys.modules, \
        "还没点「加载」，torch/ultralytics 就已经被 import 了 —— 懒加载破了"
    print(f"✓ 懒加载：列出 {len(weights)} 个权重、看了状态、喂了一帧，"
          f"torch 依然没被 import")
    return session


def test_lists_finetune_runs(tmp: Path):
    """训练产物要能被列出来，而且带着"训得怎么样"。"""
    import json

    run = tmp / "ft-testrun" / "train"
    (run / "weights").mkdir(parents=True)
    (run / "weights" / "best.pt").write_bytes(b"not a real model")
    (run / "manifest.json").write_text(json.dumps({
        "job": {"job_id": "ft-testrun", "classes": ["小黄球"], "best_map": 0.87,
                "epochs": 20, "result": {"base_model": "yolov8n.pt",
                                         "dataset": {"images": 61}}},
        "source_dataset": "data/track_dataset",
    }, ensure_ascii=False), encoding="utf-8")

    old = deploy_mod.RUNS_DIR
    deploy_mod.RUNS_DIR = tmp
    try:
        entries = [w for w in deploy_mod.list_weights() if w["source"] == "finetune"]
    finally:
        deploy_mod.RUNS_DIR = old
    assert len(entries) == 1, entries
    e = entries[0]
    assert "小黄球" in e["name"], e["name"]
    assert e["meta"]["best_map"] == 0.87 and e["meta"]["images"] == 61, e["meta"]
    print(f"✓ 列训练产物：「{e['name']}」带着 mAP50 {e['meta']['best_map']}、"
          f"{e['meta']['images']} 张、{e['meta']['epochs']} 轮")


async def test_load_and_infer(session: DeploySession):
    """点「加载」之后才真加载，然后在画面上真跑。"""
    bad = await asyncio.to_thread(session.load, str(Path("C:/windows/system32/notepad.exe")))
    assert not bad["ok"] and "列表里" in bad["error"], bad
    print("✓ 只让加载列表里的权重（网页调的接口，不该变成任意路径加载文件）")

    weights = str(deploy_mod.WEIGHTS_DIR / "yolov8n.pt")
    res = await asyncio.to_thread(session.load, weights)
    assert res["ok"], res
    m = res["model"]
    assert len(m["classes"]) == 80 and "person" in m["classes"], m["classes"][:5]
    assert m["load_ms"] > 0
    assert "torch" in sys.modules, "加载完 torch 总该在了吧"
    print(f"✓ 加载：yolov8n，{len(m['classes'])} 类，{m['device']}，{m['load_ms']:.0f} ms")

    # 真跑：喂合成画面，等它出结果。反复喂是必须的 —— `feed()` 会按 fps 节流、
    # 忙的时候丢帧，那是生产环境要的行为。
    img, _ = _frame(0)
    await testkit.until(lambda: session.inferences >= 1 or (session.feed(img) or False),
                        timeout=20.0, interval=0.2, what="第一次推理跑完")
    assert session.inferences >= 1, "喂了帧却一次推理都没跑"
    jpeg, seq = session.annotated.snapshot()
    assert jpeg and jpeg[:2] == b"\xff\xd8" and seq > 0, "该有画好框的 JPEG 给网页"
    st = session.status()
    assert st["last_ms"] > 0 and st["frames"] > 0
    print(f"✓ 推理：跑了 {session.inferences} 次，单帧 {st['last_ms']:.0f} ms，"
          f"标注图 {len(jpeg) // 1024} KB（合成画面里没有 COCO 的类别，"
          f"框到 {st['last'].get('n', 0)} 个是正常的）")

    session.unload()
    assert session.status()["loaded"] is False
    before = session.inferences
    session.feed(img)
    await asyncio.sleep(0.2)
    assert session.inferences == before, "卸载之后还在推理"
    print("✓ 卸载：显存还回去，之后喂帧不再推理")


async def test_http_and_lazy_twin():
    """路由通不通 + 孪生**没人看的时候不该在跑**。"""
    import aiohttp
    from robot_server.config import Config
    from robot_server.studio.server import Studio

    cfg = Config.from_env()
    cfg.studio_port = testkit.free_port()
    cfg.studio_host = "127.0.0.1"
    cfg.camera_enabled = False
    cfg.report_enabled = False
    cfg.twin_enabled = True
    cfg.twin_eager = False          # 默认就是它：进页面才拉起来
    bus = EventBus()
    session = DeploySession(cfg, bus)
    studio = Studio(cfg, bus, deploy=session)
    await studio.start()
    base = f"http://127.0.0.1:{cfg.studio_port}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/api/deploy/list") as r:
                data = await r.json()
                assert data["weights"] and data["enabled"], data.keys()
            async with s.get(f"{base}/api/deploy/status") as r:
                assert (await r.json())["loaded"] is False
            async with s.post(f"{base}/api/deploy/load", json={}) as r:
                assert r.status == 400, "没给 path 应该 400"

            # 孪生：起服务器之后**不该**已经在渲染
            async with s.get(f"{base}/api/twin/meta") as r:
                meta = await r.json()
                assert meta["state"] == "stopped", \
                    f"没人进那一页，渲染器却是 {meta['state']} —— 白占着 GPU"
            print("✓ 懒加载（孪生）：服务器起来了，渲染器还没跑")

            async with s.post(f"{base}/api/twin/start") as r:
                first = await r.json()
                assert first["ok"] and first["already"] is False, first
            async with s.post(f"{base}/api/twin/start") as r:
                again = await r.json()
                assert again["already"] is True, "重复进页面不该重复起渲染器"
            async with s.post(f"{base}/api/twin/stop") as r:
                assert (await r.json())["ok"]
            print("✓ 按需拉起：/api/twin/start 幂等，stop 能把它收掉")

            page = await (await s.get(f"{base}/")).text()
            assert "YOLO 部署" in page and 'data-p="deploy"' in page, "导航里没有这一页"
            assert 'id="p-detect"' not in page, "数字识别那一页应该已经被换掉了"
        print("✓ HTTP：/api/deploy/list|status|load 的错误码、导航项都对")
    finally:
        await studio.stop()


async def main():
    session = test_lists_without_touching_torch()
    tmp = Path(tempfile.mkdtemp(prefix="deploy_smoke_"))
    try:
        test_lists_finetune_runs(tmp)
        await test_http_and_lazy_twin()
        try:
            import ultralytics  # noqa: F401
        except ImportError as exc:
            print(f"⚠ 跳过真加载：{exc}")
        else:
            await test_load_and_infer(session)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nYOLO 部署：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
