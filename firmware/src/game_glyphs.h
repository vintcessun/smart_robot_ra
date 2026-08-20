/* 自动生成，不要手改。重新生成：python tools/gen_glyphs_c.py */
/* 点阵字库：界面上所有文字都从这里取。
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

#define GLYPH_H            (16U)
#define GLYPH_ASCII_W      (8U)
#define GLYPH_CJK_W        (16U)
#define GLYPH_ASCII_FIRST  (0x20U)
#define GLYPH_ASCII_LAST   (0x7EU)
#define GLYPH_ASCII_COUNT  (95U)
#define GLYPH_CJK_COUNT    (129U)
#define GLYPH_ASCII_BYTES  (16U)
#define GLYPH_CJK_BYTES    (32U)
/* 一个字模的行字节数（半角 1、全角 2）。 */
#define GLYPH_ASCII_STRIDE (1U)
#define GLYPH_CJK_STRIDE   (2U)

/* 半角字模。byte 不在 0x20..0x7E 里返回 NULL。 */
uint8_t const * glyph_ascii(uint8_t byte);

/* 全角字模。没收录这个码位返回 NULL。 */
uint8_t const * glyph_cjk(uint32_t codepoint);

#endif /* GAME_GLYPHS_H */
