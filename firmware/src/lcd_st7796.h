#ifndef LCD_ST7796_H
#define LCD_ST7796_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"

fsp_err_t lcd_st7796_init(void);
fsp_err_t lcd_set_backlight(bool on);
fsp_err_t lcd_fill_color(int x0, int y0, int x1, int y1, uint16_t color);
fsp_err_t lcd_draw_pixel(int x, int y, uint16_t color);

#endif
