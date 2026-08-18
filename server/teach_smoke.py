"""教学可视化（实时流程图 + 调度时间线）离线冒烟测试。

不连硬件、不调云端。覆盖：

* 静态拓扑自洽 —— 没有悬空的边、没有重名节点、每个节点都在图上连得到；
* **总线 → 节点的映射** —— 这是整页的地基：既有薄层一行代码没改就能亮，
  靠的就是"日志的 source 就是流程图上的盒子"这个约定。约定断了页面会一片死寂，
  而那种失败非常安静，所以这里逐个来源钉住；
* 讲解演练 —— 五条链路都走得通，每一步的节点都真实存在；
* 调度时间线 —— 任务有开始、有结束、有耗时；
* HTTP / WS 路由 —— 页面拿得到图、拿得到快照、收得到实时事件。
"""

import asyncio
import json

import testkit
from robot_server import teach
from robot_server.bus import EventBus

testkit.force_utf8()


def test_graph():
    g = teach.graph()
    ids = [n["id"] for n in g["nodes"]]
    assert len(ids) == len(set(ids)), "节点 id 有重复"
    known = set(ids)
    layers = {l["id"] for l in g["layers"]}
    for n in g["nodes"]:
        assert n["layer"] in layers, f"{n['id']} 的层次 {n['layer']} 不存在"
        assert n["what"], f"{n['id']} 没写「这是干什么的」，页面上点开是空的"
    for e in g["edges"]:
        assert e["src"] in known and e["dst"] in known, f"悬空的边 {e}"
    linked = {e["src"] for e in g["edges"]} | {e["dst"] for e in g["edges"]}
    orphans = known - linked
    assert not orphans, f"这些节点一条边都没有，画出来是孤岛：{orphans}"
    print(f"✓ 拓扑自洽：{len(g['layers'])} 层 / {len(ids)} 个节点 / {len(g['edges'])} 条边")


def test_source_mapping():
    """每个真实在用的日志来源都要能点亮某个节点。"""
    # 来源清单来自 `grep -r 'bus.log(' robot_server`，新增薄层时这里要跟着加一行
    live_sources = ["qwen", "camera", "twin", "robot", "演示", "tool", "finetune",
                    "detect", "parent", "游戏", "vision", "sidecar", "report",
                    "用户", "vibe", "studio", "boards", "ai", "aec", "actions",
                    "kf", "track"]
    missing = [s for s in live_sources if not teach.nodes_for_log(s, "")]
    assert not missing, f"这些来源在流程图上没有对应的盒子，页面会一片死寂：{missing}"

    # 关键词细分：一条 tool 日志同时点亮"工具执行"和具体那个硬件盒子
    hits = teach.nodes_for_log("tool", "调用 set_face({'face': '开心'})")
    assert "n.tools" in hits and "b.face" in hits, hits
    hits = teach.nodes_for_log("tool", "调用 play_sequence({'name': 'wave'})")
    assert "a.actions" in hits, hits
    assert teach.node_for_status("qwen.state") == "p.qwen"
    assert teach.node_for_status("detect.hit_rate") == "p.detect"
    assert teach.node_for_status("没有这个键") == ""
    print(f"✓ 总线映射：{len(live_sources)} 个来源都有归属，关键词细分生效")


async def test_ingest_from_bus():
    """真的挂到一条总线上，日志和状态都要变成流程图上的动作。"""
    teach.reset()
    bus = EventBus()
    teach.attach(bus)
    try:
        q = teach.subscribe()
        bus.log("info", "qwen", "模型开始出话")
        bus.status("qwen.state", "speaking")
        bus.log("error", "detect", "推理异常")
        got = []
        for _ in range(6):
            try:
                got.append(await asyncio.wait_for(q.get(), timeout=1.5))
            except asyncio.TimeoutError:
                break
        teach.unsubscribe(q)
    finally:
        await teach.detach()

    kinds = [e["type"] for e in got]
    nodes = {e.get("node") for e in got}
    assert "node" in kinds and "metric" in kinds, kinds
    assert "p.qwen" in nodes and "p.detect" in nodes, nodes
    assert any(e["type"] == "note" and e["level"] == "error" for e in got), \
        "error 级别的日志应当同时进讲解栏"
    snap = teach.snapshot()
    assert snap["nodes"]["p.qwen"]["count"] >= 1
    assert snap["nodes"]["p.qwen"]["metrics"].get("qwen.state") == "speaking"
    print(f"✓ 挂总线：收到 {len(got)} 条事件，节点计数和指标都跟上了")


async def test_walkthrough():
    teach.reset()
    known = {n["id"] for n in teach.graph()["nodes"]}
    for name, (title, steps) in teach.WALKTHROUGHS.items():
        bad = [n for n, _ in steps if n not in known]
        assert not bad, f"讲解链路 {name} 里有不存在的节点：{bad}"
        res = await teach.walkthrough(name, step_ms=60)
        assert res["ok"] and res["steps"] == len(steps), res
    bad = await teach.walkthrough("不存在的链路")
    assert not bad["ok"] and bad["available"], bad

    snap = teach.snapshot()
    assert len(snap["timeline"]) == len(teach.WALKTHROUGHS), snap["timeline"]
    assert all(t["state"] == "ok" and t["dur_ms"] > 0 for t in snap["timeline"])
    print(f"✓ 讲解演练：{len(teach.WALKTHROUGHS)} 条链路都走通，"
          f"时间线上留下 {len(snap['timeline'])} 条任务")


async def test_task_timeline():
    teach.reset()
    with teach.task("动作", "回放 wave", node="a.kf") as t:
        t.step("第 1 帧")
        t.step("第 2 帧")
        await asyncio.sleep(0.02)
    # 失败的任务也要如实记成 fail，不能因为抛异常就没了
    try:
        with teach.task("动作", "会炸的那个", node="a.kf"):
            raise RuntimeError("演示用的错误")
    except RuntimeError:
        pass
    line = teach.snapshot()["timeline"]
    assert len(line) == 2, line
    assert line[0]["steps"] == 2 and line[0]["state"] == "ok", line[0]
    assert line[1]["state"] == "fail" and "演示用的错误" in line[1]["detail"], line[1]
    assert not teach.snapshot()["running"], "任务结束后不该还挂在 running 里"
    print(f"✓ 调度时间线：成功 {line[0]['dur_ms']}ms / 失败那条如实标 fail")


async def test_http():
    """真起一个 Studio，把教学那几个路由打一遍。"""
    import aiohttp
    from robot_server.config import Config
    from robot_server.studio.server import Studio

    teach.reset()
    cfg = Config.from_env()
    cfg.studio_port = testkit.free_port()
    cfg.studio_host = "127.0.0.1"
    cfg.twin_enabled = False
    cfg.report_enabled = False
    bus = EventBus()
    studio = Studio(cfg, bus)
    await studio.start()
    base = f"http://127.0.0.1:{cfg.studio_port}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/teach") as r:
                page = await r.text()
                assert r.status == 200 and "教学可视化" in page, r.status
            async with s.get(f"{base}/api/teach/graph") as r:
                g = await r.json()
                assert len(g["nodes"]) > 20 and g["edges"], g.keys()
            async with s.get(f"{base}/api/teach/snapshot") as r:
                snap = await r.json()
                assert "nodes" in snap and "timeline" in snap

            # WS：连上先给快照，随后能收到演练推过来的实时事件
            async with s.ws_connect(f"{base}/api/teach/ws") as ws:
                first = json.loads((await asyncio.wait_for(ws.receive(), 3)).data)
                assert first["type"] == "snapshot", first["type"]
                async with s.post(f"{base}/api/teach/walkthrough",
                                  json={"name": "act", "step_ms": 60}) as r:
                    assert (await r.json())["ok"]
                # 收到"节点亮了"和"边上有包在跑"就够了；不写死条数 —— 一次演练
                # 推多少条事件是实现细节，写死等于每次改讲解词都要改测试。
                seen, kinds = [], set()
                while not {"node", "packet", "task"} <= kinds:
                    msg = await asyncio.wait_for(ws.receive(), 4)
                    evt = json.loads(msg.data)
                    seen.append(evt)
                    kinds.add(evt["type"])

            async with s.post(f"{base}/api/teach/walkthrough", json={"name": "没这个"}) as r:
                assert r.status == 400, r.status
        print(f"✓ HTTP/WS：/teach 页面、图、快照、演练、实时流都通了"
              f"（收到 {len(seen)} 条实时事件）")
    finally:
        await studio.stop()


async def main():
    test_graph()
    test_source_mapping()
    await test_ingest_from_bus()
    await test_walkthrough()
    await test_task_timeline()
    await test_http()
    print("\n教学可视化：全部通过")


if __name__ == "__main__":
    asyncio.run(main())
