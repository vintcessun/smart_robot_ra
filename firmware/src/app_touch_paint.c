#if 0 /* Touch/LCD application is intentionally disabled in the standalone USB-HS UVC test. */
#include "app_touch_paint.h"
#include "board_config.h"
#include "gt911.h"
#include "lcd_st7796.h"
#include "ra8p1_touch_port.h"

#define COLOR_RED                       (0xF800U)
#define COLOR_GREEN                     (0x07E0U)
#define COLOR_BLUE                      (0x001FU)
#define COLOR_WHITE                     (0xFFFFU)
#define COLOR_BLACK                     (0x0000U)
#define COLOR_YELLOW                    (0xFFE0U)
#define COLOR_CYAN                      (0x07FFU)
#define COLOR_MAGENTA                   (0xF81FU)
#define INVALID_COORD                   (0xFFFFU)
#define CLEAR_WIDTH                     (48)
#define CLEAR_HEIGHT                    (24)

static uint16_t const s_point_colors[GT911_MAX_TOUCH] =
{
    COLOR_RED, COLOR_GREEN, COLOR_BLUE, COLOR_YELLOW, COLOR_MAGENTA
};

static fsp_err_t draw_color_bars(void)
{
    static uint16_t const colors[] =
    {
        COLOR_RED, COLOR_GREEN, COLOR_BLUE, COLOR_WHITE,
        COLOR_YELLOW, COLOR_CYAN, COLOR_MAGENTA, COLOR_BLACK
    };
    int band = (int) LCD_V_RES / (int) (sizeof(colors) / sizeof(colors[0]));
    for (size_t i = 0U; i < (sizeof(colors) / sizeof(colors[0])); i++)
    {
        int y0 = (int) i * band;
        int y1 = (i == ((sizeof(colors) / sizeof(colors[0])) - 1U)) ? (int) LCD_V_RES : y0 + band;
        FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(0, y0, (int) LCD_H_RES, y1, colors[i]),
                         FSP_ERR_ABORTED);
    }
    return FSP_SUCCESS;
}

static fsp_err_t draw_big_point(int x, int y, uint16_t color)
{
    return lcd_fill_color(x - 1, y - 1, x + 2, y + 2, color);
}

static fsp_err_t paint_clear_hint(void)
{
    int left = (int) LCD_H_RES - CLEAR_WIDTH;
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(left, 0, (int) LCD_H_RES, CLEAR_HEIGHT, COLOR_WHITE),
                     FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(left, 0, (int) LCD_H_RES, 2, COLOR_RED), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(left, CLEAR_HEIGHT - 2, (int) LCD_H_RES, CLEAR_HEIGHT, COLOR_RED),
                     FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(left, 0, left + 2, CLEAR_HEIGHT, COLOR_RED), FSP_ERR_ABORTED);
    return lcd_fill_color((int) LCD_H_RES - 2, 0, (int) LCD_H_RES, CLEAR_HEIGHT, COLOR_RED);
}

static fsp_err_t clear_canvas(void)
{
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_fill_color(0, 0, (int) LCD_H_RES, (int) LCD_V_RES, COLOR_WHITE),
                     FSP_ERR_ABORTED);
    return paint_clear_hint();
}

static fsp_err_t draw_line(int x0, int y0, int x1, int y1, uint16_t color)
{
    int dx = (x1 > x0) ? (x1 - x0) : (x0 - x1);
    int dy = (y1 > y0) ? (y1 - y0) : (y0 - y1);
    int sx = (x0 < x1) ? 1 : -1;
    int sy = (y0 < y1) ? 1 : -1;
    int error = dx - dy;

    for (;;)
    {
        FSP_ERROR_RETURN(FSP_SUCCESS == draw_big_point(x0, y0, color), FSP_ERR_ABORTED);
        if ((x0 == x1) && (y0 == y1))
        {
            break;
        }
        int error2 = error * 2;
        if (error2 > -dy) { error -= dy; x0 += sx; }
        if (error2 < dx)  { error += dx; y0 += sy; }
    }
    return FSP_SUCCESS;
}

fsp_err_t app_touch_paint_run(void)
{
    uint16_t last_x[GT911_MAX_TOUCH];
    uint16_t last_y[GT911_MAX_TOUCH];
    for (size_t i = 0U; i < GT911_MAX_TOUCH; i++)
    {
        last_x[i] = INVALID_COORD;
        last_y[i] = INVALID_COORD;
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_init(), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == gt911_init(), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_st7796_init(), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == draw_color_bars(), FSP_ERR_ABORTED);
    touch_port_delay_ms(1500U);
    FSP_ERROR_RETURN(FSP_SUCCESS == clear_canvas(), FSP_ERR_ABORTED);

    for (;;)
    {
        gt911_data_t touch;
        fsp_err_t err = gt911_read(&touch);
        if (FSP_SUCCESS != err)
        {
            touch_port_delay_ms(20U);
            continue;
        }

        if ((!touch.pressed) || (0U == touch.count))
        {
            for (size_t i = 0U; i < GT911_MAX_TOUCH; i++)
            {
                last_x[i] = INVALID_COORD;
                last_y[i] = INVALID_COORD;
            }
            touch_port_delay_ms(10U);
            continue;
        }

        for (uint8_t i = 0U; i < touch.count; i++)
        {
            uint16_t x = touch.x[i];
            uint16_t y = touch.y[i];
            if ((x >= LCD_H_RES) || (y >= LCD_V_RES))
            {
                continue;
            }

            if ((x >= (LCD_H_RES - CLEAR_WIDTH)) && (y < CLEAR_HEIGHT))
            {
                FSP_ERROR_RETURN(FSP_SUCCESS == clear_canvas(), FSP_ERR_ABORTED);
                for (size_t k = 0U; k < GT911_MAX_TOUCH; k++)
                {
                    last_x[k] = INVALID_COORD;
                    last_y[k] = INVALID_COORD;
                }
                break;
            }

            if (INVALID_COORD == last_x[i])
            {
                FSP_ERROR_RETURN(FSP_SUCCESS == draw_big_point(x, y, s_point_colors[i]), FSP_ERR_ABORTED);
            }
            else
            {
                FSP_ERROR_RETURN(FSP_SUCCESS == draw_line(last_x[i], last_y[i], x, y, s_point_colors[i]),
                                 FSP_ERR_ABORTED);
            }
            last_x[i] = x;
            last_y[i] = y;
        }
        touch_port_delay_ms(8U);
    }
}
#endif
