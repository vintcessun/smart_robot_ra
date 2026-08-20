/* 文字绘制：把 game_glyphs.c 的点阵喂给面板。
 *
 * **一行驱动代码都没加。** 字模的存储格式（行优先 1bpp、MSB 是最左像素、每行
 * 补齐到整字节）跟表情图一模一样，所以每个字直接交给 port_bitmap_1bpp()，连整
 * 数倍放大都是现成的 scale 参数 —— 标题用 scale = 2，华容道的数字用 scale = 3。
 *
 * 底色是不透明的：没有帧缓冲，画字只能连着底色一起推。所以调用方要传"这块地方
 * 原本是什么颜色"，重画一行字自然就把上一行盖掉了，不用先擦再画。
 *
 * 字符串一律是 **UTF-8**（.c 文件本身就是 UTF-8，GCC 的窄字符串默认也是
 * UTF-8），内部自己解码，不依赖 wchar_t。
 */
#ifndef GAME_TEXT_H
#define GAME_TEXT_H

#include <stdbool.h>
#include <stdint.h>

#include "game_glyphs.h"

/* 一个字符占的格子宽度（还没乘 scale）：ASCII 半角，其余全角。
 *
 * 注意这里**不看字模在不在表里**：漏收的字画成空白，但仍然占一个全角位，这样
 * 缺字只会在屏幕上留个窟窿，不会让整行文字错位。 */
uint16_t text_char_width(uint32_t codepoint);

/* 整串文字放大 scale 倍之后的像素宽度。 */
uint16_t text_width(char const * text, uint16_t scale);

/* 一行文字放大 scale 倍之后的像素高度。 */
static inline uint16_t text_height(uint16_t scale)
{
    return (uint16_t) (GLYPH_H * scale);
}

/* 在 (x, y)（左上角）画一串文字，返回下一个字的起始 x。
 *
 * 越界的字会被跳过但照样占位，所以一串太长的文字是从右边被截掉，而不是整串消
 * 失 —— 分数、计时这些边上的东西宁可少显示一位也不要整个不见。 */
int text_draw(int x, int y, char const * text, uint16_t fg, uint16_t bg, uint16_t scale);

/* 以 center_x 为中心画一串文字。 */
void text_draw_centered(int            center_x,
                        int            y,
                        char const *   text,
                        uint16_t       fg,
                        uint16_t       bg,
                        uint16_t       scale);

/* 字表里有没有这个字。PC 端的 tests 拿它把界面上所有中文过一遍。 */
bool text_has_glyph(uint32_t codepoint);

/* 解一个 UTF-8 字符，把指针推到下一个字符。非法字节当成 U+FFFD 并前进一字节，
 * 保证不会原地打转。 */
uint32_t text_utf8_next(char const ** pp);

/* 把无符号整数写成十进制。没有 alloc，也不该在画分数的热路径上碰堆，所以调用
 * 方自带缓冲区。
 *
 *     digits_t d;
 *     text_draw(x, y, digits_str(&d, score), ...);
 */
typedef struct st_digits
{
    char buffer[12];
} digits_t;

char const * digits_str(digits_t * p_digits, uint32_t value);

/* 右对齐补空格到 width 位。用来画计时器：位数变化时数字不会左右跳。 */
char const * digits_padded(digits_t * p_digits, uint32_t value, uint32_t width);

#endif /* GAME_TEXT_H */
