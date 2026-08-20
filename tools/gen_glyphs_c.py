#!/usr/bin/env python3
"""把 resources/glyphs_gen.bin 转成固件用的 C 源 firmware/src/game_glyphs.c/.h。

素材来源
--------
`glyphs_gen.bin` 和 `glyphs_chars.txt` 原封不动来自 ESP32 那版固件
（`src/games/glyphs_gen.bin`，由它的 `tools/gen_glyphs.py` 从 simhei.ttf 按
`resources/glyphs.txt` 抽出来）。**字节一个没改**，所以 RA8P1 上画出来的字和
ESP32 上是同一份点阵。

点阵格式
--------
跟表情图（faces_gen.h）一模一样：1 bit/像素、行优先、MSB = 最左像素、置位 = 墨。
所以两者共用同一条绘制路径 lcd_draw_bitmap_1bpp()，没有额外的驱动代码。

    半角(ASCII)  8x16，1 字节/行 x 16 行 = 16 字节
    全角(汉字)  16x16，2 字节/行 x 16 行 = 32 字节

排布：先 0x20..0x7E 共 95 个半角，再 129 个汉字（**按码位升序**，查表是二分）。
共 95*16 + 129*32 = 5648 字节。

为什么不压缩
------------
表情图压了一层位级 RLE（27600 -> 4796），字模不行：笔画细，行程短。实测同一套
RLE 把 5648 压成 10495，**反而变大**。zlib 能到 3619，但要为此带一个 inflate
（一两 KB 代码）去换两 KB 数据，不划算。所以这里是裸的。

用法
----
    python tools/gen_glyphs_c.py
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLOB = ROOT / "resources" / "glyphs_gen.bin"
CHARS = ROOT / "resources" / "glyphs_chars.txt"
OUT_C = ROOT / "firmware" / "src" / "game_glyphs.c"
OUT_H = ROOT / "firmware" / "src" / "game_glyphs.h"

GLYPH_H = 16
ASCII_W = 8
CJK_W = 16
ASCII_FIRST = 0x20
ASCII_LAST = 0x7E
ASCII_COUNT = ASCII_LAST - ASCII_FIRST + 1
ASCII_BYTES = GLYPH_H
CJK_BYTES = 2 * GLYPH_H

BANNER = "/* 自动生成，不要手改。重新生成：python tools/gen_glyphs_c.py */\n"


def c_bytes(data: bytes, per_line: int = 16, indent: str = "    ") -> str:
    lines = []
    for start in range(0, len(data), per_line):
        chunk = data[start:start + per_line]
        lines.append(indent + ", ".join(f"0x{b:02X}" for b in chunk) + ",")
    return "\n".join(lines)


def main() -> int:
    blob = BLOB.read_bytes()
    chars = CHARS.read_text(encoding="utf-8").strip()
    cjk_count = len(chars)

    expected = ASCII_COUNT * ASCII_BYTES + cjk_count * CJK_BYTES
    if len(blob) != expected:
        raise SystemExit(f"{BLOB} 是 {len(blob)} 字节，按 {cjk_count} 个汉字算应该是 {expected}")

    points = [ord(ch) for ch in chars]
    if points != sorted(points):
        raise SystemExit("glyphs_chars.txt 必须按码位升序 —— 查表是二分")
    if len(set(points)) != len(points):
        raise SystemExit("glyphs_chars.txt 里有重复的字")
    if max(points) > 0xFFFF:
        raise SystemExit("码表里有 BMP 之外的字，码位数组放不下 uint16_t")

    header = f"""{BANNER}/* 点阵字库：界面上所有文字都从这里取。
 *
 * 格式跟表情图（faces_gen.h）一模一样 —— 1 bit/像素、行优先、MSB = 最左像素、
 * 置位 = 墨，所以两者共用 lcd_draw_bitmap_1bpp() 那一条绘制路径。
 *
 *     半角(ASCII 0x20..0x7E)   8x16，16 字节
 *     全角(汉字)              16x16，32 字节
 *
 * 汉字按码位升序存，查表是二分。没收录的字返回 NULL —— 调用方画一块底色，
 * 屏幕上留个空格而不是花屏，也不会崩。
 */
#ifndef GAME_GLYPHS_H
#define GAME_GLYPHS_H

#include <stdint.h>

#define GLYPH_H            ({GLYPH_H}U)
#define GLYPH_ASCII_W      ({ASCII_W}U)
#define GLYPH_CJK_W        ({CJK_W}U)
#define GLYPH_ASCII_FIRST  (0x{ASCII_FIRST:02X}U)
#define GLYPH_ASCII_LAST   (0x{ASCII_LAST:02X}U)
#define GLYPH_ASCII_COUNT  ({ASCII_COUNT}U)
#define GLYPH_CJK_COUNT    ({cjk_count}U)
#define GLYPH_ASCII_BYTES  ({ASCII_BYTES}U)
#define GLYPH_CJK_BYTES    ({CJK_BYTES}U)
/* 一个字模的行字节数（半角 1、全角 2）。 */
#define GLYPH_ASCII_STRIDE (1U)
#define GLYPH_CJK_STRIDE   (2U)

/* 半角字模。byte 不在 0x20..0x7E 里返回 NULL。 */
uint8_t const * glyph_ascii(uint8_t byte);

/* 全角字模。没收录这个码位返回 NULL。 */
uint8_t const * glyph_cjk(uint32_t codepoint);

#endif /* GAME_GLYPHS_H */
"""

    table = ",\n    ".join(
        ", ".join(f"0x{p:04X}" for p in points[i:i + 8]) for i in range(0, len(points), 8)
    )
    preview = "".join(chars)

    source = f"""{BANNER}#include "game_glyphs.h"
#include <stddef.h>

/* 收录的汉字，按码位升序 —— glyph_cjk() 靠这个二分。
 *
 * {preview}
 */
static uint16_t const s_cjk_points[GLYPH_CJK_COUNT] = {{
    {table}
}};

/* 先 {ASCII_COUNT} 个半角，再 {cjk_count} 个全角，一整块。 */
static uint8_t const s_glyph_blob[{len(blob)}] = {{
{c_bytes(blob)}
}};

uint8_t const * glyph_ascii(uint8_t byte)
{{
    if ((byte < GLYPH_ASCII_FIRST) || (byte > GLYPH_ASCII_LAST))
    {{
        return NULL;
    }}
    return &s_glyph_blob[(uint32_t) (byte - GLYPH_ASCII_FIRST) * GLYPH_ASCII_BYTES];
}}

uint8_t const * glyph_cjk(uint32_t codepoint)
{{
    if (codepoint > 0xFFFFU)
    {{
        return NULL;
    }}

    uint32_t low  = 0U;
    uint32_t high = GLYPH_CJK_COUNT;
    while (low < high)
    {{
        uint32_t const mid = low + ((high - low) / 2U);
        uint32_t const at  = s_cjk_points[mid];
        if (at == codepoint)
        {{
            return &s_glyph_blob[(GLYPH_ASCII_COUNT * GLYPH_ASCII_BYTES) +
                                 (mid * GLYPH_CJK_BYTES)];
        }}
        if (at < codepoint)
        {{
            low = mid + 1U;
        }}
        else
        {{
            high = mid;
        }}
    }}
    return NULL;
}}
"""

    OUT_H.write_text(header, encoding="utf-8")
    OUT_C.write_text(source, encoding="utf-8")
    print(f"{OUT_H.name}: {ASCII_COUNT} 个半角 + {cjk_count} 个全角")
    print(f"{OUT_C.name}: {len(blob):,} 字节点阵 + {cjk_count * 2} 字节码表")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
