#ifndef LCD_ST7796_H
#define LCD_ST7796_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"

fsp_err_t lcd_st7796_init(void);
fsp_err_t lcd_set_backlight(bool on);
fsp_err_t lcd_fill_color(int x0, int y0, int x1, int y1, uint16_t color);
fsp_err_t lcd_draw_pixel(int x, int y, uint16_t color);

/* 把 1bpp 位图放大 scale 倍画到 (x0,y0)：行优先、MSB = 最左像素、置位 = fg。
 * 内置表情走的就是这条路，见 faces_gen.h 和 lcd_st7796.c 里的说明。 */
fsp_err_t lcd_draw_bitmap_1bpp(int x0,
                               int y0,
                               uint8_t const * p_bits,
                               uint16_t width,
                               uint16_t height,
                               uint16_t stride,
                               uint16_t scale,
                               uint16_t fg,
                               uint16_t bg);

#endif
