"""真实 YOLO 微调冒烟测试 —— **真的训一次**，不是模拟。

跑的是「点选跟踪 → 攒数据集 → 移交训练 → 出模型」这条完整链路：数据集是跟踪会话
在 mock 板子的合成画面上真跟出来的（`track_smoke.py` 里那颗球），训练是 ultralytics
在本机 GPU 上真跑，最后拿训好的 best.pt 在一张图上真预测一次。

覆盖：

* 数据集准备 —— train/val 切分、data.yaml、类别名跟着孩子起的名字走；
* 不够训的时候**明确拒绝**，而不是训出一个没意义的模型；
* 真训练 —— 每个 epoch 的 loss/mAP 来自 trainer，`mode == "real"`；
* 产物 —— best.pt 真的落盘、能加载、能预测；
* 退化 —— 没数据集/环境不齐时退回模拟，并且事件里 `mode == "sim"`、写明原因。

没有 CUDA torch / ultralytics 时整份自动跳过（不算失败）——那属于环境，不属于这条链路。
"""

import asyncio
import shutil
import tempfile
from pathlib import Path

import testkit
from robot_server.bus import EventBus
from robot_server.config import Config
from robot_server.studio import train_yolo
from robot_server.studio.finetune import FinetuneManager
from robot_server.track.session import TrackSession

testkit.force_utf8()

# 20 轮是实测的分水岭：3 轮跑得通但 mAP50 只有 0.06、一个框也预测不出来，
# 20 轮就到 0.84 并且能框出来。测「链路通」不够，要测**真的学会了** ——
# 「训练完成」四个字太容易糊弄人。小图（160）把这 20 轮压到十几秒。
EPOCHS = 20
IMGSZ = 160


def _frames(n: int):
    """mock 板子的合成画面（跟 track_smoke 用的是同一颗球）。"""
    import cv2
    import numpy as np

    from mock_board import render_frame

    for i in range(n):
        jpeg, ball = render_frame(i * 3, (320, 240))
        yield cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR), ball


async def build_dataset(tmp: Path, want: int = 24) -> dict:
    """用真的跟踪会话攒一份数据集 —— 和孩子在网页上点一下之后发生的事一模一样。"""
    cfg = Config.from_env()
    cfg.track_dataset_dir = str(tmp)
    cfg.track_fps = 200.0
    cfg.track_sample_every = 1          # 每帧都存，测试里别等
    session = TrackSession(cfg, EventBus())

    frames = list(_frames(want + 6))
    session.feed(frames[0][0])
    res = await session.select(*frames[0][1], label="小黄球")
    assert res["ok"], res
    session.configure(collect=True)
    for img, _ in frames[1:]:
        if session.state != "tracking":
            break
        before = session.updates
        session.feed(img)
        await testkit.until(lambda: session.updates > before or _refeed(session, img),
                            timeout=4.0, interval=0.01, what="这一帧跟完")
    await testkit.until(lambda: session.samples >= 12, timeout=10.0, what="攒够样本")
    stats = session.dataset_stats()
    session.stop()
    print(f"✓ 攒数据集：跟了 {session.updates} 帧，落盘 {stats['images']} 张，"
          f"类别「{stats['label']}」")
    return stats


def _refeed(session, frame) -> bool:
    session.feed(frame)
    return False


def test_inspect_and_prepare(src: Path, tmp: Path):
    info = train_yolo.inspect_dataset(src)
    assert info["ready"] and info["labeled"] >= train_yolo.MIN_IMAGES, info
    assert info["classes"] == ["小黄球"], info

    prepared = train_yolo.prepare_dataset(src, tmp / "prepared", val_frac=0.25)
    assert prepared.train_images and prepared.val_images, prepared
    assert prepared.train_images + prepared.val_images == info["labeled"]
    assert prepared.classes == ["小黄球"]
    # 图和标注必须一一对应，否则 ultralytics 会静默把没标注的当负样本
    for split in ("train", "val"):
        imgs = sorted((prepared.root / "images" / split).glob("*.jpg"))
        lbls = sorted((prepared.root / "labels" / split).glob("*.txt"))
        assert len(imgs) == len(lbls) > 0, (split, len(imgs), len(lbls))
        assert {p.stem for p in imgs} == {p.stem for p in lbls}
    yaml_text = prepared.yaml_path.read_text(encoding="utf-8")
    assert "nc: 1" in yaml_text and "小黄球" in yaml_text, yaml_text
    print(f"✓ 数据集准备：train {prepared.train_images} / val {prepared.val_images}，"
          f"data.yaml 里 nc=1、类别名就是孩子起的那个")
    return prepared


def test_rejects_tiny(tmp: Path):
    """样本太少要**明确拒绝**。训出来也没意义，那种模型只会骗人。"""
    tiny = tmp / "tiny"
    (tiny / "images").mkdir(parents=True)
    (tiny / "labels").mkdir(parents=True)
    (tiny / "classes.txt").write_text("球\n", encoding="utf-8")
    for i in range(3):
        (tiny / "images" / f"{i}.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (tiny / "labels" / f"{i}.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")
    info = train_yolo.inspect_dataset(tiny)
    assert not info["ready"] and "还差" in info["hint"], info
    try:
        train_yolo.prepare_dataset(tiny, tmp / "nope")
    except train_yolo.TrainError as exc:
        assert "不够训" in str(exc), exc
    else:
        raise AssertionError("3 张图也放行了，应该拒绝")
    print(f"✓ 太少就拒绝：{info['labeled']} 张 < {train_yolo.MIN_IMAGES} 张，"
          f"并且告诉你还差几张")


async def test_real_training(src: Path):
    """经 FinetuneManager 真训一次，核对事件流和产物。"""
    bus = EventBus()
    mgr = FinetuneManager(bus)
    q = mgr.subscribe()

    status = mgr.dataset_status(str(src))
    assert status["dataset"]["ready"] and status["env"]["ready"], status
    print(f"✓ 交接：微调页问到了跟踪攒的数据集 —— {status['dataset']['labeled']} 张、"
          f"类别 {status['dataset']['classes']}、{status['env'].get('gpu') or status['env']['device']}")

    res = mgr.start(model="yolov8n", epochs=EPOCHS, mode="real",
                    dataset_dir=str(src), imgsz=IMGSZ, batch=4)
    assert res["ok"] and res["job"]["mode"] == "real", res

    events, deadline = [], asyncio.get_running_loop().time() + 600
    while asyncio.get_running_loop().time() < deadline:
        evt = await asyncio.wait_for(q.get(), timeout=600)
        events.append(evt)
        if evt["type"] in ("done", "error", "stopped"):
            break
    mgr.unsubscribe(q)

    kinds = [e["type"] for e in events]
    assert kinds[-1] == "done", f"训练没跑完：{events[-1]}"
    assert all(e.get("mode") == "real" for e in events), "真训练的事件必须标 mode=real"
    assert "dataset" in kinds, kinds

    epochs = [e for e in events if e["type"] == "epoch"]
    assert len(epochs) == EPOCHS, f"应该有 {EPOCHS} 轮，实际 {len(epochs)}"
    for e in epochs:
        m = e["metrics"]
        assert all(0.0 <= m[k] <= 1.0 for k in ("precision", "recall", "map50", "map5095")), m
        assert e["lr"] > 0, e
    # 真训练的数不该是同一个常数复读 —— 那说明回调没拿到 trainer 的东西
    assert len({e["metrics"]["map50"] for e in epochs}) > 1 or EPOCHS == 1, \
        "每轮 mAP 一模一样，回调多半没读到真指标"

    # 真的学会了才算数：mAP50 要明显起来，不能只是"跑完了"
    assert job_map(events) > 0.30, (
        f"训完 mAP50 只有 {job_map(events):.3f} —— 跑通了但没学会，这种结果不能算通过")

    job = events[-1]["job"]
    result = job["result"]
    best = Path(result["best_weights"])
    assert best.is_file() and best.stat().st_size > 100_000, result
    assert result["base_model"] == "yolov8n.pt", result
    assert (Path(result["save_dir"]) / "manifest.json").is_file(), "该留一份来龙去脉"
    print(f"✓ 真实训练：{len(epochs)} 轮，best mAP50={job['best_map']}，"
          f"权重 {best.name}（{best.stat().st_size // 1024} KB）")

    preview = result.get("preview") or {}
    assert "error" not in preview, preview
    assert preview.get("n", 0) >= 1, (
        "训好的权重在训练图上一个框都预测不出来 —— 那这个模型没有用")
    print(f"✓ 试跑：拿训好的权重在一张训练图上框出 {preview.get('n')} 个目标"
          + (f"（{preview['boxes'][0]['name']} {preview['boxes'][0]['conf']}）"
             if preview.get("boxes") else ""))
    return Path(result["save_dir"])


async def test_falls_back_to_sim():
    """没给数据集就退回模拟，而且**事件里必须标着 sim**、说明原因。"""
    mgr = FinetuneManager(EventBus())
    q = mgr.subscribe()
    res = mgr.start(model="yolov8n", epochs=3, speed=50, mode="auto", dataset_dir="")
    assert res["ok"] and res["job"]["mode"] == "sim", res
    assert "没有给数据集" in res["job"]["note"], res["job"]["note"]
    got = []
    while True:
        evt = await asyncio.wait_for(q.get(), timeout=10)
        got.append(evt)
        if evt["type"] in ("done", "error", "stopped"):
            break
    mgr.unsubscribe(q)
    assert all(e.get("mode") == "sim" for e in got), "模拟的事件必须标 mode=sim"
    print("✓ 退回模拟：没有数据集时如实标 sim 并写明原因，事件协议和真训练一样")

    # 显式要真训却没数据集 → 直接拒绝，不偷偷给个模拟
    bad = FinetuneManager(EventBus()).start(mode="real", dataset_dir="")
    assert not bad["ok"] and "dataset_dir" in bad["error"], bad
    print("✓ 显式要真训却没数据集：直接拒绝，不拿模拟顶替")


def job_map(events) -> float:
    """这次训练拿到的最好 mAP50。"""
    return max((e["metrics"]["map50"] for e in events if e["type"] == "epoch"), default=0.0)


async def main():
    env = train_yolo.availability()
    if not env["ready"]:
        print(f"⚠ 跳过真实训练冒烟：{env['reason']}")
        await test_falls_back_to_sim()
        return
    print(f"环境：torch {env['torch']} · ultralytics {env['ultralytics']} · "
          f"{env.get('gpu') or env['device']}\n")

    tmp = Path(tempfile.mkdtemp(prefix="train_smoke_"))
    runs = None
    try:
        src = tmp / "dataset"
        await build_dataset(src)
        test_inspect_and_prepare(src, tmp)
        test_rejects_tiny(tmp)
        runs = await test_real_training(src)
        await test_falls_back_to_sim()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if runs is not None:
            shutil.rmtree(runs.parent, ignore_errors=True)   # data/finetune_runs/<job>
    print("\n真实微调：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
