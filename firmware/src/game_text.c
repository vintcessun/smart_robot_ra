#include "game_prelude.h"

#include "game_text.h"
#include "game_port.h"

#include <string.h>

uint32_t text_utf8_next(char const ** pp)
{
    uint8_t const * p     = (uint8_t const *) *pp;
    uint8_t const   first = *p;

    if (0U == first)
    {
        return 0U;
    }

    uint32_t value;
    uint32_t extra;
    if (first < 0x80U)
    {
        *pp = (char const *) (p + 1);
        return first;
    }
    else if (0xC0U == (first & 0xE0U))
    {
        value = (uint32_t) (first & 0x1FU);
        extra = 1U;
    }
    else if (0xE0U == (first & 0xF0U))
    {
        value = (uint32_t) (first & 0x0FU);
        extra = 2U;
    }
    else if (0xF0U == (first & 0xF8U))
    {
        value = (uint32_t) (first & 0x07U);
        extra = 3U;
    }
    else
    {
        /* 续字节或者非法起始字节。前进一格返回替换字符 —— 关键是**一定要前进**，
         * 否则一个坏字节能把绘制循环卡死。 */
        *pp = (char const *) (p + 1);
        return 0xFFFDU;
    }

    for (uint32_t i = 1U; i <= extra; i++)
    {
        if (0x80U != (p[i] & 0xC0U))
        {
            /* 截断的序列。同样只吃掉一个字节。 */
            *pp = (char const *) (p + 1);
            return 0xFFFDU;
        }
        value = (value << 6) | (uint32_t) (p[i] & 0x3FU);
    }
    *pp = (char const *) (p + extra + 1U);
    return value;
}

uint16_t text_char_width(uint32_t codepoint)
{
    return (codepoint <= GLYPH_ASCII_LAST) ? (uint16_t) GLYPH_ASCII_W : (uint16_t) GLYPH_CJK_W;
}

uint16_t text_width(char const * text, uint16_t scale)
{
    uint32_t total = 0U;
    char const * cursor = text;
    for (;;)
    {
        uint32_t const cp = text_utf8_next(&cursor);
        if (0U == cp)
        {
            break;
        }
        total += (uint32_t) text_char_width(cp) * scale;
    }
    return (total > 0xFFFFU) ? (uint16_t) 0xFFFFU : (uint16_t) total;
}

/* 一个字的点阵 + 它的行字节数。没收录返回 NULL。 */
static uint8_t const * glyph_of(uint32_t codepoint, uint16_t * p_stride)
{
    if (codepoint <= GLYPH_ASCII_LAST)
    {
        *p_stride = (uint16_t) GLYPH_ASCII_STRIDE;
        return glyph_ascii((uint8_t) codepoint);
    }
    *p_stride = (uint16_t) GLYPH_CJK_STRIDE;
    return glyph_cjk(codepoint);
}

bool text_has_glyph(uint32_t codepoint)
{
    uint16_t stride = 0U;
    return NULL != glyph_of(codepoint, &stride);
}

int text_draw(int x, int y, char const * text, uint16_t fg, uint16_t bg, uint16_t scale)
{
    int pen = x;
    if (0U == scale)
    {
        return pen;
    }

    int const cell_h = (int) text_height(scale);
    char const * cursor = text;
    for (;;)
    {
        uint32_t const cp = text_utf8_next(&cursor);
        if (0U == cp)
        {
            break;
        }

        uint16_t const cell_w_u = (uint16_t) (text_char_width(cp) * scale);
        int const      cell_w   = (int) cell_w_u;
        bool const     fits     = (pen >= 0) && (y >= 0) &&
                                  ((pen + cell_w) <= GAME_SCREEN_W) &&
                                  ((y + cell_h) <= GAME_SCREEN_H);
        if (fits)
        {
            uint16_t        stride = 0U;
            uint8_t const * bits   = glyph_of(cp, &stride);
            if (NULL != bits)
            {
                port_bitmap_1bpp(pen, y, bits,
                                 text_char_width(cp), (uint16_t) GLYPH_H,
                                 stride, scale, fg, bg);
            }
            else
            {
                /* 字表里没有这个字。铺底色而不是留原样，否则缺字的位置会露出
                 * 上一屏的内容，看起来像花屏而不像缺字。 */
                port_fill(pen, y, pen + cell_w, y + cell_h, bg);
            }
        }
        pen += cell_w;
    }
    return pen;
}

void text_draw_centered(int          center_x,
                        int          y,
                        char const * text,
                        uint16_t     fg,
                        uint16_t     bg,
                        uint16_t     scale)
{
    int const x = center_x - ((int) text_width(text, scale) / 2);
    (void) text_draw(x, y, text, fg, bg, scale);
}

char const * digits_str(digits_t * p_digits, uint32_t value)
{
    size_t   index = sizeof(p_digits->buffer) - 1U;
    p_digits->buffer[index] = '\0';
    do
    {
        index--;
        p_digits->buffer[index] = (char) ('0' + (char) (value % 10U));
        value /= 10U;
    } while ((value != 0U) && (index > 0U));
    return &p_digits->buffer[index];
}

char const * digits_padded(digits_t * p_digits, uint32_t value, uint32_t width)
{
    char const * text  = digits_str(p_digits, value);
    size_t       start = (size_t) (text - p_digits->buffer);
    size_t       len   = strlen(text);
    while ((len < width) && (start > 0U))
    {
        start--;
        len++;
        p_digits->buffer[start] = ' ';
    }
    return &p_digits->buffer[start];
}
