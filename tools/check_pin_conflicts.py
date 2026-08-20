#!/usr/bin/env python3
"""查 pin_data.c 里有没有两个引脚抢同一个外设信号。

为什么需要它
------------
`ra_gen/pin_data.c` 是人工维护的（configuration.xml 里没有那些模块，见 README
里"永远不要点 Generate Project Content"）。人工维护就会犯这种错：给某个外设挑了
一个新引脚，却没发现**EK 模板早就把另一个引脚复用到同一个信号上了**。

真事：2026-08-20 把舵机总线挪到 P805/P806（SCI8）时，漏了 EK 模板里
`PD02 = SCI8 TXD8`、`PD03 = SCI8 RXD8`（板载 J-Link OB 的虚拟串口 VCOM）。
两个脚同时选 TXD8/RXD8，编译烧录都不报错，现象却是"上位机往 VCOM 敲一个字节就
把舵机总线搞乱"。这类错只能靠交叉核对引脚能力表查出来。

判据来自两份文件，谁都不用猜：
  · `firmware/ra_gen/pin_data.c`  —— 实际配置了哪些脚、各自选了哪个外设族（PSEL）
  · `firmware/ra_cfg.txt`         —— 每个脚在各个 PSEL 下能当哪些信号

用法
----
    python tools/check_pin_conflicts.py          # 只报冲突
    python tools/check_pin_conflicts.py -v       # 连每个脚解析成什么信号一起打

退出码 0 = 没有冲突，1 = 有冲突。
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
PIN_DATA = REPO / "firmware" / "ra_gen" / "pin_data.c"
RA_CFG = REPO / "firmware" / "ra_cfg.txt"

# pin_data.c 里的 IOPORT_PERIPHERAL_xxx 对应 ra_cfg.txt 功能串里的哪些前缀。
# 一个 PSEL 组可能覆盖多个通道（比如 SCI0_2_4_6_8 覆盖 SCI0/2/4/6/8），
# 具体是哪个通道由**引脚本身**决定 —— 这正是要交叉核对的原因。
PSEL_TO_SIGNALS = {
    "SCI0_2_4_6_8": [r"SCI([02468]): (\w+)"],
    "SCI1_3_5_7_9": [r"SCI([13579]): (\w+)"],
    "ETHER_RMII": [r"ESWM_RMII\d: (\w+)", r"ESWM_(?:GMII/MII|RGMII)\d?: (ET\d_MD\w+)"],
    "USB_FS": [r"USB FS: (\w+)"],
    "USB_HS": [r"USB HS: (\w+)"],
    "IIC": [r"IIC\d: (\w+)"],
    "SSI": [r"SSIE?\d?: (\w+)"],
    "LCD_GRAPHICS": [r"GLCDC: (\w+)"],
    "SPI": [r"SPI\d: (\w+)"],
    "CAC": [r"CAC: (\w+)"],
    "GPT0": [r"GPT\d+: (\w+)"],
    "GPT1": [r"GPT\d+: (\w+)"],
    "ADC": [r"ADC\d?(?:\(Digital\))?: (\w+)"],
    "OSPI": [r"OSPI\d?: (\w+)"],
    "SDHI": [r"SDHI\d: (\w+)"],
    "CEU": [r"CEU: (\w+)"],
    "IRQ": [r"IRQ: (\w+)"],
}


def parse_pin_data() -> dict[str, str]:
    """-> {引脚名: PSEL 名}，GPIO / 无外设的记作 'GPIO'。"""
    src = PIN_DATA.read_text(encoding="utf-8")
    body = src.split("g_bsp_pin_cfg_data[] = {", 1)[1].split("\n};", 1)[0]
    # 注释里也会出现 IOPORT_PERIPHERAL_xxx（说明文字），先剥掉
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    out: dict[str, str] = {}
    for blk in re.findall(r"\{(.*?)\}", body, flags=re.S):
        m = re.search(r"BSP_IO_PORT_(\d+)_PIN_(\d+)", blk)
        if not m:
            continue
        name = f"P{int(m.group(1)):01X}{int(m.group(2)):02d}"
        per = re.findall(r"IOPORT_PERIPHERAL_(\w+)", blk)
        out[name] = per[0] if per else "GPIO"
    return out


def parse_caps() -> dict[str, str]:
    """-> {引脚名: 该脚的可选功能串}。ra_cfg.txt 里同一个脚会出现多次，取第一次。"""
    caps: dict[str, str] = {}
    for line in RA_CFG.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"\s+(P[0-9A-F][0-9]{2})\s+\S+\s+(.*)", line)
        if m and m.group(1) not in caps:
            caps[m.group(1)] = m.group(2)
    return caps


def signals_for(pin: str, psel: str, caps: dict[str, str]) -> list[str]:
    """这个脚在这个 PSEL 下会选中哪些信号。"""
    text = caps.get(pin, "")
    found: list[str] = []
    for pat in PSEL_TO_SIGNALS.get(psel, []):
        for hit in re.findall(pat, text):
            found.append("_".join(hit) if isinstance(hit, tuple) else hit)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description="查引脚复用冲突")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印每个脚解析出的信号")
    args = ap.parse_args()

    cfg = parse_pin_data()
    caps = parse_caps()

    owners: dict[tuple[str, str], list[str]] = {}
    unknown_psel: set[str] = set()
    missing_caps: list[str] = []

    for pin, psel in sorted(cfg.items()):
        if psel == "GPIO":
            continue
        if pin not in caps:
            missing_caps.append(pin)
            continue
        if psel not in PSEL_TO_SIGNALS:
            unknown_psel.add(psel)
            continue
        sigs = signals_for(pin, psel, caps)
        if args.verbose:
            print(f"  {pin:6s} {psel:14s} -> {sigs or '（这个 PSEL 在该脚上没有对应信号）'}")
        for s in sigs:
            # 去重：同一个脚可能在 ESWM_GMII/MII、ESWM_RGMII1、ESWM_RMII1 三种写法下
            # 各匹配出一次同名信号（比如 ET1_MDIO），那不是冲突，是同一个脚。
            bucket = owners.setdefault((psel, s), [])
            if pin not in bucket:
                bucket.append(pin)

    print(f"\npin_data.c 配置了 {len(cfg)} 个引脚，ra_cfg.txt 收录 {len(caps)} 个引脚。")

    conflicts = {k: v for k, v in owners.items() if len(v) > 1}
    if conflicts:
        print(f"\n!!! 发现 {len(conflicts)} 个信号被多个引脚同时选中：")
        for (psel, sig), pins in sorted(conflicts.items()):
            print(f"    {psel} / {sig}: {' 和 '.join(pins)}")
        print("\n同一个信号只能由一个引脚承担。输出信号会被两个焊盘同时驱动；")
        print("输入信号则是两个焊盘一起灌进同一个接收器，结果未定义。")
        print("留一个、把另一个从 pin_data.c 里撤掉（撤掉后该脚回到复位默认：输入高阻）。")
    else:
        print("\n[OK] 没有信号被两个引脚同时选中。")

    if missing_caps:
        print(f"\n（提示：{len(missing_caps)} 个脚在 ra_cfg.txt 里查不到，没法核对："
              f"{' '.join(missing_caps[:10])}）")
    if unknown_psel:
        print(f"\n（提示：这些 PSEL 本脚本还不认识，跳过了：{' '.join(sorted(unknown_psel))}）")

    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
