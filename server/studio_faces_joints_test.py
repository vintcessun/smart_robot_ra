"""Server-side test for the two additions (no hardware, no LLM):

  1. set_face tool exposing the 22 faces + descriptions (from resources/faces.json)
  2. set_joint_angle tool + the Studio visual-programming `joint`/`face` blocks

Also closes the tool -> board loop against the **MR mock board** (`mock_board.py`),
so the AI's face/angle commands are verified end-to-end in simulation.

    server/.venv/Scripts/python.exe studio_faces_joints_test.py

The board half used to be `webcli/fake_board.start_board()` -- a TCP text-protocol
stand-in for the old `src/link.rs` port. That port does not exist in this firmware
(see robot_mr.py) and that module is not in this repo, so the section could only
ever fail with AttributeError. It now speaks the protocol the firmware really
speaks: MR v1 control commands over UDP.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent            # server/
sys.path.insert(0, str(ROOT))                     # robot_server package

import testkit                                     # noqa: E402
from robot_server import boards, faces, tools      # noqa: E402
from robot_server.bus import EventBus              # noqa: E402
from robot_server.config import Config             # noqa: E402
from robot_server.studio import codegen, ir        # noqa: E402
from robot_server.transports.robot_mr import MrRobotConnection  # noqa: E402

testkit.force_utf8()

_checks = 0
_fails = 0


def check(cond, label, detail=""):
    global _checks, _fails
    _checks += 1
    if cond:
        print(f"  ok   {label}")
    else:
        _fails += 1
        print(f"  FAIL {label}  {detail}")


class FakeBus:
    def log(self, *a, **k):
        pass

    def status(self, *a, **k):
        pass


async def run():
    print("[test] faces catalog")
    check(len(faces.names()) == 22, "22 faces", str(len(faces.names())))
    check("happy" in faces.names() and "=_=" in faces.names(), "expected names present")
    check(bool(faces.describe("happy")), "happy has description")
    check(all(faces.describe(n) for n in faces.names()), "every face has a description")

    print("[test] tool schemas")
    ct = {t["function"]["name"]: t["function"] for t in tools.chat_tools()}
    check("set_face" in ct, "set_face tool exposed")
    check("set_joint_angle" in ct, "set_joint_angle tool exposed")
    enum = ct["set_face"]["parameters"]["properties"]["face"]["enum"]
    check(len(enum) == 22, "set_face enum has 22 faces", str(len(enum)))
    check("happy" in ct["set_face"]["description"], "set_face description carries the guide")
    props = ct["set_joint_angle"]["parameters"]["properties"]
    check("id" in props and "angle" in props, "set_joint_angle has id+angle")

    print("[test] RobotIR validation of new blocks")
    ok, _ = ir.validate({"program": [{"op": "joint", "id": 3, "angle": 90},
                                      {"op": "face", "name": "happy"}]})
    check(ok, "joint + face program validates")
    bad1, _ = ir.validate({"program": [{"op": "joint", "id": 3}]})
    check(not bad1, "joint without angle rejected")
    bad2, _ = ir.validate({"program": [{"op": "face"}]})
    check(not bad2, "face without name rejected")

    print("[test] interpreter maps blocks to tools")
    calls = []

    async def rec_dispatch(name, args):
        calls.append((name, args))
        return {"message": f"{name} ok"}

    res = await ir.Interpreter(rec_dispatch).run(
        {"program": [{"op": "joint", "id": 3, "angle": 90}, {"op": "face", "name": "sad"}]}
    )
    check(res.ok, "program runs")
    check(calls == [("set_joint_angle", {"id": 3, "angle": 90, "time_ms": 800}),
                    ("set_face", {"face": "sad"})], "dispatch mapping", str(calls))

    print("[test] codegen knows the new ops")
    check('"op":"joint"' in codegen._SCHEMA_DOC and '"op":"face"' in codegen._SCHEMA_DOC,
          "schema doc lists joint+face")
    check("happy" in codegen._SCHEMA_DOC, "schema doc lists face names")
    h = codegen._heuristic("我很开心，把关节3转到90度")
    ops = [s["op"] for s in h["program"]]
    check("face" in ops and "joint" in ops, "heuristic emits face+joint", str(ops))

    print("[test] tool dispatch (no board -> pure stub)")
    os.environ.pop("ROBOT_CONTROL_HOST", None)
    r = await tools.dispatch("set_face", {"face": "happy"}, FakeBus())
    check(r["ok"] and r["face"] == "happy" and r["description"] and r["board"] is None,
          "set_face stub", str(r)[:80])
    r = await tools.dispatch("set_joint_angle", {"id": 3, "angle": 120}, FakeBus())
    check(r["ok"] and r["units"] == 500 and r["board"] is None, "set_joint_angle 120deg->500u", str(r)[:80])
    r = await tools.dispatch("set_face", {"face": "nope"}, FakeBus())
    check(not r["ok"], "unknown face rejected")

    print("[test] tool -> board loop over the MR control link (mock_board)")
    cfg = testkit.mr_config()
    bus = EventBus()
    boards.forget()
    conn = MrRobotConnection(cfg, bus)
    await conn.start()
    async with testkit.boards(robot=True, cfg=cfg) as (rb, _):
        boards.set_downlink(conn)
        boards.see(boards.ROLE_ROBOT, rb.host, bus)
        try:
            face_index = faces.names().index("happy")
            r = await tools.dispatch("set_face", {"face": "happy"}, FakeBus())
            check(r["ok"] and r["sent"], "set_face reached the board", str(r)[:90])
            await testkit.until(lambda: rb.face == face_index, timeout=3.0,
                                what="the board applied the face")
            check(rb.face == face_index, "board switched to the right face index",
                  f"{rb.face} != {face_index}")

            r = await tools.dispatch("set_joint_angle", {"id": 51, "angle": 120}, FakeBus())
            check(r["ok"] and r["units"] == 500, "set_joint_angle 120deg->500u", str(r)[:90])
            await testkit.until(lambda: rb.joints[51].target == 500, timeout=3.0,
                                what="the board moved the joint")
            check(rb.joints[51].target == 500, "board moved joint 51 to 500 units",
                  str(rb.joints[51].target))
        finally:
            await conn.stop()
            boards.forget()

    print(f"\n{_checks - _fails}/{_checks} checks passed")
    if _fails:
        print("SERVER TEST FAILED")
        sys.exit(1)
    print("SERVER TEST PASSED")


if __name__ == "__main__":
    asyncio.run(run())
