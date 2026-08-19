#!/usr/bin/env python3
"""把 resources/faces_gen.bin 转成固件用的 C 源 firmware/src/faces_gen.c/.h。

素材来源
--------
`faces_gen.bin` 原封不动来自 ESP32 那版固件（`src/faces_gen.bin`，由它的
`tools/gen_faces.py` 从 resources/faces/*.png 生成）。**字节一个没改**，所以
RA8P1 上画出来的和 ESP32 上是同一份画。

位图格式
--------
1 bit / 像素，行优先，MSB = 最左像素，置位 = 墨（黑）。存的是 120x80 的逻辑
网格而不是面板的 480x320：素材本身就是 4 倍最近邻放大的，每个 4x4 方块同色，
存展开的话 94% 是浪费。固件画的时候把每个逻辑像素铺成 SCALE x SCALE。

    120 * 4 = 480，80 * 4 = 320  —— 正好铺满面板

blob 里是 22 个表情按 faces.json 顺序排好，后面再跟一张开机图，共 23 张，
每张 STRIDE(15) * HEIGHT(80) = 1200 字节，原始共 27600 字节。

为什么还要再压一层 RLE
----------------------
**因为 27600 字节塞不进去。** 本机烧录用的是 Keil 自带的 SEGGER J-Link
（Commander V7.92m / DLL V7.96h，2024-05），它对 R7KA8P1KF 的 MRAM 只认前
160 KB（0x02000000..0x02028000）：往 0x02030000 写 256 字节会

    Verification failed @ address 0x02030000
    Timeout while calculating CRC, RAMCode did not respond in time!

读回则是 "Could not read memory"。芯片本身是 1 MB（ra_cfg.txt: rom_size_bytes
= 1048576），所以这是**工具的限制不是芯片的**，装新版 J-Link 软件就没有了。

镜像原本 ~150 KB，直接加 27.6 KB 会越过 0x02028000 —— 而 J-Link 只会把前
160 KB 写进去、后面静静地写失败，板子一上电就在 SystemRuntimeInit 里读到
没烧上的地址，精确总线错误 HardFault（CFSR=0x8200）。为这个查过一轮，别忘了。

压缩方式是**位级行程编码**：把一张图按行主序展开成 9600 个位，交替记录 0 行程
和 1 行程的长度，每个长度一个字节；长度超过 254 就先写 255 再写一个 0（表示
"同色继续"）。线条画的行程很长，实测 27600 -> 5243 字节。

固件那边解码到一个 1200 字节的临时缓冲再画，见 face_decode()。

用法
----
    python tools/gen_faces_c.py               # 生成 C
    python tools/gen_faces_c.py --preview out # 顺便导出 PNG 预览（需要 Pillow）
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLOB = ROOT / "resources" / "faces_gen.bin"
FACES_JSON = ROOT / "resources" / "faces.json"
OUT_C = ROOT / "firmware" / "src" / "faces_gen.c"
OUT_H = ROOT / "firmware" / "src" / "faces_gen.h"

WIDTH = 120
HEIGHT = 80
SCALE = 4
STRIDE = 15
IMAGE_BYTES = STRIDE * HEIGHT
IMAGE_BITS = WIDTH * HEIGHT


def load_names() -> list[str]:
    raw = json.loads(FACES_JSON.read_text(encoding="utf-8"))
    out = []
    for item in raw:
        name = item.get("name", "")
        out.append(name[:-4] if name.lower().endswith(".png") else name)
    return out


def to_bits(image: bytes) -> list[int]:
    """一张图 -> 9600 个 0/1，行优先，MSB = 最左。"""
    bits = []
    for y in range(HEIGHT):
        row = image[y * STRIDE:(y + 1) * STRIDE]
        for x in range(WIDTH):
            bits.append((row[x >> 3] >> (7 - (x & 7))) & 1)
    return bits


def from_bits(bits: list[int]) -> bytes:
    """9600 个 0/1 -> 1200 字节，和 to_bits 互逆。"""
    out = bytearray(IMAGE_BYTES)
    for y in range(HEIGHT):
        for x in range(WIDTH):
            if bits[y * WIDTH + x]:
                out[y * STRIDE + (x >> 3)] |= 1 << (7 - (x & 7))
    return bytes(out)


def encode(image: bytes) -> bytes:
    """位级行程编码。第一个行程是 0（背景）的长度，可能是 0。"""
    bits = to_bits(image)
    out = bytearray()
    cur = 0
    run = 0
    for v in bits:
        if v == cur:
            run += 1
        else:
            # 255 = "255 个当前颜色，而且行程还没完"，所以不换色；
            # 0..254 = 这么多个当前颜色，然后换色。长度正好 255 的行程写成
            # 255, 0 —— 后面那个 0 负责换色。
            while run >= 255:
                out.append(255)
                run -= 255
            out.append(run)
            cur = v
            run = 1
    while run >= 255:
        out.append(255)
        run -= 255
    out.append(run)
    return bytes(out)


def decode(stream: bytes) -> bytes:
    """encode() 的逆运算 —— 和固件 face_decode() 是同一套逻辑，用来自检。"""
    bits = []
    cur = 0
    for length in stream:
        bits.extend([cur] * length)
        if length != 255:             # 255 = 同色继续，不换色
            cur ^= 1
    if len(bits) != IMAGE_BITS:
        raise SystemExit("解码出 %d 位，应该是 %d 位" % (len(bits), IMAGE_BITS))
    return from_bits(bits)


def emit_c(names: list[str], blob: bytes) -> tuple[int, int]:
    count = len(names)
    total = count + 1                 # 22 个表情 + 1 张开机图

    streams = []
    for i in range(total):
        raw = blob[i * IMAGE_BYTES:(i + 1) * IMAGE_BYTES]
        enc = encode(raw)
        if decode(enc) != raw:        # 自检：编码器错了就地报，别等到板子上
            raise SystemExit("第 %d 张图 RLE 自检不过" % i)
        streams.append(enc)

    offsets = [0]
    for s in streams:
        offsets.append(offsets[-1] + len(s))
    packed = b"".join(streams)

    lines = []
    lines.append("/* 自动生成，不要手改 —— 改了下次跑 tools/gen_faces_c.py 就没了。")
    lines.append(" *")
    lines.append(" * 源：resources/faces_gen.bin（与 ESP32 那版固件同一份字节）。")
    lines.append(" * 格式、以及为什么非压不可，见 faces_gen.h 与 tools/gen_faces_c.py。")
    lines.append(" */")
    lines.append('#include "faces_gen.h"')
    lines.append("")
    lines.append("/* 名字表，下标即上位机 CMD_FACE 的参数，顺序同 resources/faces.json。 */")
    lines.append("char const * const g_face_names[FACE_COUNT] =")
    lines.append("{")
    for n in names:
        lines.append('    "%s",' % n.replace("\\", "\\\\").replace('"', '\\"'))
    lines.append("};")
    lines.append("")
    lines.append("/* 每张图在 s_face_rle 里的起止：第 i 张是 [off[i], off[i+1])。 */")
    lines.append("static uint16_t const s_face_offset[FACE_COUNT + 2U] =")
    lines.append("{")
    for off in range(0, len(offsets), 12):
        lines.append("    " + " ".join("%d," % v for v in offsets[off:off + 12]))
    lines.append("};")
    lines.append("")
    lines.append("/* %d 张图的位级行程编码，首尾相接。原始 %d 字节，压完 %d 字节。 */"
                 % (total, IMAGE_BYTES * total, len(packed)))
    lines.append("static uint8_t const s_face_rle[%d] =" % len(packed))
    lines.append("{")
    for off in range(0, len(packed), 16):
        chunk = packed[off:off + 16]
        lines.append("    " + " ".join("0x%02X," % b for b in chunk))
    lines.append("};")
    lines.append("")
    lines.append("""bool face_decode(uint32_t index, uint8_t * p_out)
{
    if ((index > FACE_COUNT) || (NULL == p_out))
    {
        /* index == FACE_COUNT 是开机图，是合法的。 */
        return false;
    }

    for (uint32_t i = 0U; i < FACE_IMAGE_BYTES; i++)
    {
        p_out[i] = 0U;
    }

    uint32_t const begin = s_face_offset[index];
    uint32_t const end   = s_face_offset[index + 1U];
    uint32_t bit   = 0U;               /* 已经铺到第几个像素 */
    uint8_t  color = 0U;               /* 当前行程的颜色，从背景(0)开始 */

    for (uint32_t i = begin; i < end; i++)
    {
        uint32_t run = s_face_rle[i];
        bool const carry = (255U == run);   /* 255 = 同色继续，不换色 */

        if (0U != color)
        {
            /* 只有墨色需要真的写位，背景已经是 0 了。 */
            uint32_t const limit = ((bit + run) > FACE_TOTAL_BITS) ? FACE_TOTAL_BITS : (bit + run);
            for (uint32_t b = bit; b < limit; b++)
            {
                uint32_t const y = b / FACE_WIDTH;
                uint32_t const x = b % FACE_WIDTH;
                p_out[(y * FACE_STRIDE) + (x >> 3)] |= (uint8_t) (1U << (7U - (x & 7U)));
            }
        }

        bit += run;
        if (bit > FACE_TOTAL_BITS)
        {
            return false;              /* 数据坏了，别越界写 */
        }
        if (!carry)
        {
            color ^= 1U;
        }
    }

    return (FACE_TOTAL_BITS == bit);
}""")
    lines.append("")
    OUT_C.write_text("\n".join(lines), encoding="utf-8", newline="\n")

    h = []
    h.append("/* 内置表情位图（自动生成，不要手改）。")
    h.append(" *")
    h.append(" * 解出来是 1 bit/像素、行优先、MSB = 最左像素、置位 = 墨的 %dx%d 逻辑网格；"
             % (WIDTH, HEIGHT))
    h.append(" * 画的时候每个逻辑像素铺成 FACE_SCALE x FACE_SCALE，正好铺满 %dx%d 面板。"
             % (WIDTH * SCALE, HEIGHT * SCALE))
    h.append(" *")
    h.append(" * 存的是位级行程编码（%d -> %d 字节）。为什么非压不可：本机 J-Link 只能"
             % (IMAGE_BYTES * total, len(packed)))
    h.append(" * 写 MRAM 的前 160 KB，见 tools/gen_faces_c.py 顶上的说明。")
    h.append(" */")
    h.append("#ifndef FACES_GEN_H")
    h.append("#define FACES_GEN_H")
    h.append("")
    h.append("#include <stdbool.h>")
    h.append("#include <stddef.h>")
    h.append("#include <stdint.h>")
    h.append("")
    h.append("#define FACE_COUNT        (%uU)" % count)
    h.append("#define FACE_WIDTH        (%uU)" % WIDTH)
    h.append("#define FACE_HEIGHT       (%uU)" % HEIGHT)
    h.append("#define FACE_SCALE        (%uU)" % SCALE)
    h.append("#define FACE_STRIDE       (%uU)" % STRIDE)
    h.append("#define FACE_IMAGE_BYTES  (FACE_STRIDE * FACE_HEIGHT)")
    h.append("#define FACE_TOTAL_BITS   (FACE_WIDTH * FACE_HEIGHT)")
    h.append("")
    h.append("/* 开机图排在所有表情之后，用这个下标取。 */")
    h.append("#define FACE_STARTUP      (FACE_COUNT)")
    h.append("")
    h.append("extern char const * const g_face_names[FACE_COUNT];")
    h.append("")
    h.append("/* 把第 index 张图解到 p_out（至少 FACE_IMAGE_BYTES 字节）。")
    h.append(" * index 取 0..FACE_COUNT，其中 FACE_STARTUP 是开机图。失败返回 false。 */")
    h.append("bool face_decode(uint32_t index, uint8_t * p_out);")
    h.append("")
    h.append("#endif /* FACES_GEN_H */")
    h.append("")
    OUT_H.write_text("\n".join(h), encoding="utf-8", newline="\n")
    return len(packed), len(offsets) * 2


def emit_preview(names: list[str], blob: bytes, out_dir: Path) -> None:
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    total = len(names) + 1
    for i in range(total):
        # 走一遍 encode/decode，预览出来的就是固件真正会画的东西
        raw = blob[i * IMAGE_BYTES:(i + 1) * IMAGE_BYTES]
        grid = decode(encode(raw))
        img = Image.new("L", (WIDTH * SCALE, HEIGHT * SCALE), 255)
        px = img.load()
        for y in range(HEIGHT):
            for x in range(WIDTH):
                if (grid[y * STRIDE + (x >> 3)] >> (7 - (x & 7))) & 1:
                    for dy in range(SCALE):
                        for dx in range(SCALE):
                            px[x * SCALE + dx, y * SCALE + dy] = 0
        label = names[i] if i < len(names) else "startup"
        safe = "".join(c if c.isalnum() or c in "-_=^" else "_" for c in label)
        img.save(out_dir / ("%02d_%s.png" % (i, safe)))
    print("预览已写到 %s（%d 张）" % (out_dir, total))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", help="把每张图导成 PNG 放这个目录（需要 Pillow）")
    args = ap.parse_args()

    names = load_names()
    blob = BLOB.read_bytes()
    expected = IMAGE_BYTES * (len(names) + 1)
    if len(blob) != expected:
        raise SystemExit("faces_gen.bin 是 %d 字节，按 %d 个表情 + 1 张开机图算应该是 %d"
                         % (len(blob), len(names), expected))

    packed, table = emit_c(names, blob)
    print("已生成 %s / %s" % (OUT_C.name, OUT_H.name))
    print("位图 %d -> %d 字节（+ %d 字节偏移表），省 %d 字节"
          % (len(blob), packed, table, len(blob) - packed - table))
    if args.preview:
        emit_preview(names, blob, Path(args.preview))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
