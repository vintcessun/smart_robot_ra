#include "lcd_st7796.h"
#include "board_config.h"
#include "ra8p1_touch_port.h"

typedef struct st_lcd_init_cmd
{
    uint8_t command;
    uint8_t data[14];
    uint8_t length;
} lcd_init_cmd_t;

static uint8_t s_line_buffer[LCD_H_RES * 2U];

static lcd_init_cmd_t const s_vendor_init[] =
{
    {0xF0U, {0xC3U}, 1U},
    {0xF0U, {0x96U}, 1U},
    {0xE8U, {0x40U, 0x82U, 0x07U, 0x18U, 0x27U, 0x0AU, 0xB6U, 0x33U}, 8U},
    {0xC5U, {0x27U}, 1U},
    {0xC2U, {0xA7U}, 1U},
    {0xE0U, {0xF0U, 0x01U, 0x06U, 0x0FU, 0x12U, 0x1DU, 0x36U,
             0x54U, 0x44U, 0x0CU, 0x18U, 0x16U, 0x13U, 0x15U}, 14U},
    {0xE1U, {0xF0U, 0x01U, 0x05U, 0x0AU, 0x0BU, 0x07U, 0x32U,
             0x44U, 0x44U, 0x0CU, 0x18U, 0x17U, 0x13U, 0x16U}, 14U},
    {0xF0U, {0x3CU}, 1U},
    {0xF0U, {0x69U}, 1U},
};

static fsp_err_t write_command(uint8_t command)
{
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_LCD_DC, false), FSP_ERR_ABORTED);
    return touch_port_spi_write(&command, 1U);
}

static fsp_err_t write_data(uint8_t const * data, size_t length)
{
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_LCD_DC, true), FSP_ERR_ABORTED);
    return touch_port_spi_write(data, length);
}

static fsp_err_t write_command_data(uint8_t command, uint8_t const * data, size_t length)
{
    fsp_err_t err = write_command(command);
    if ((FSP_SUCCESS == err) && (length > 0U))
    {
        err = write_data(data, length);
    }
    return err;
}

fsp_err_t lcd_set_backlight(bool on)
{
#if LCD_USE_BLK_PIN
    return touch_port_pin_write(PIN_LCD_BLK, on);
#else
    (void) on;
    return FSP_SUCCESS;
#endif
}

fsp_err_t lcd_st7796_init(void)
{
    FSP_ERROR_RETURN(FSP_SUCCESS == lcd_set_backlight(false), FSP_ERR_ABORTED);

#if CTP_SHARE_LCD_RST
    FSP_ERROR_RETURN(FSP_SUCCESS == write_command(0x01U), FSP_ERR_ABORTED);
    touch_port_delay_ms(120U);
#else
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_LCD_RST, false), FSP_ERR_ABORTED);
    touch_port_delay_ms(100U);
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_LCD_RST, true), FSP_ERR_ABORTED);
    touch_port_delay_ms(200U);
#endif

    FSP_ERROR_RETURN(FSP_SUCCESS == write_command(0x11U), FSP_ERR_ABORTED);
    touch_port_delay_ms(120U);

    /* Preserve the vendor sequence: unlock, set orientation/pixel format, then power/gamma data. */
    for (size_t i = 0U; i < 2U; i++)
    {
        FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(s_vendor_init[i].command,
                                                            s_vendor_init[i].data,
                                                            s_vendor_init[i].length),
                         FSP_ERR_ABORTED);
    }

#if LCD_ORIENTATION == 0
    uint8_t madctl = 0x48U;
#elif LCD_ORIENTATION == 1
    uint8_t madctl = 0x88U;
#elif LCD_ORIENTATION == 2
    uint8_t madctl = 0x28U;
#else
    uint8_t madctl = 0xE8U;
#endif
    uint8_t colmod = 0x05U;
    FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(0x36U, &madctl, 1U), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(0x3AU, &colmod, 1U), FSP_ERR_ABORTED);

    for (size_t i = 2U; i < (sizeof(s_vendor_init) / sizeof(s_vendor_init[0])); i++)
    {
        FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(s_vendor_init[i].command,
                                                            s_vendor_init[i].data,
                                                            s_vendor_init[i].length),
                         FSP_ERR_ABORTED);
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == write_command(0x29U), FSP_ERR_ABORTED);
    touch_port_delay_ms(20U);

    return lcd_set_backlight(true);
}

static fsp_err_t set_window(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1)
{
    uint8_t data[4];
    data[0] = (uint8_t) (x0 >> 8);
    data[1] = (uint8_t) x0;
    data[2] = (uint8_t) (x1 >> 8);
    data[3] = (uint8_t) x1;
    FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(0x2AU, data, sizeof(data)), FSP_ERR_ABORTED);

    data[0] = (uint8_t) (y0 >> 8);
    data[1] = (uint8_t) y0;
    data[2] = (uint8_t) (y1 >> 8);
    data[3] = (uint8_t) y1;
    FSP_ERROR_RETURN(FSP_SUCCESS == write_command_data(0x2BU, data, sizeof(data)), FSP_ERR_ABORTED);

    return write_command(0x2CU);
}

fsp_err_t lcd_fill_color(int x0, int y0, int x1, int y1, uint16_t color)
{
    if (x0 < 0) { x0 = 0; }
    if (y0 < 0) { y0 = 0; }
    if (x1 > (int) LCD_H_RES) { x1 = (int) LCD_H_RES; }
    if (y1 > (int) LCD_V_RES) { y1 = (int) LCD_V_RES; }
    if ((x0 >= x1) || (y0 >= y1))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    size_t width = (size_t) (x1 - x0);
    for (size_t i = 0U; i < width; i++)
    {
        s_line_buffer[i * 2U] = (uint8_t) (color >> 8);
        s_line_buffer[i * 2U + 1U] = (uint8_t) color;
    }

    /* Set one rectangular GRAM window. ST7796 keeps advancing its write
     * cursor across rows, so repeating CASET/PASET/RAMWR for every line only
     * adds command overhead and visible touch latency. */
    FSP_ERROR_RETURN(FSP_SUCCESS == set_window((uint16_t) x0,
                                                (uint16_t) y0,
                                                (uint16_t) (x1 - 1),
                                                (uint16_t) (y1 - 1)),
                     FSP_ERR_ABORTED);

    for (int y = y0; y < y1; y++)
    {
        FSP_ERROR_RETURN(FSP_SUCCESS == write_data(s_line_buffer, width * 2U), FSP_ERR_ABORTED);
    }

    return FSP_SUCCESS;
}

fsp_err_t lcd_draw_pixel(int x, int y, uint16_t color)
{
    if ((x < 0) || (y < 0) || (x >= (int) LCD_H_RES) || (y >= (int) LCD_V_RES))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    uint8_t pixel[2] = {(uint8_t) (color >> 8), (uint8_t) color};
    FSP_ERROR_RETURN(FSP_SUCCESS == set_window((uint16_t) x,
                                                (uint16_t) y,
                                                (uint16_t) x,
                                                (uint16_t) y),
                     FSP_ERR_ABORTED);
    return write_data(pixel, sizeof(pixel));
}

/* 把 1bpp 位图放大 scale 倍画到 (x0,y0)。
 *
 * 位图格式：行优先，MSB = 最左像素，置位 = 前景色（墨）。每个存储像素铺成
 * scale x scale 的实心方块 —— 表情素材本来就是 4 倍最近邻放大的，存 120x80
 * 再铺回 480x320，字节完全一致但少占 94% 的 flash。
 *
 * 一次 set_window 罩住整块区域，之后只灌像素：ST7796 的写指针会自己跨行前进，
 * 每行都重发 CASET/PASET/RAMWR 只是白加命令开销（lcd_fill_color 也是这么做的）。
 * s_line_buffer 是 LCD_H_RES*2 字节，下面的边界检查保证了放大后的宽度不会超。
 */
fsp_err_t lcd_draw_bitmap_1bpp(int x0,
                               int y0,
                               uint8_t const * p_bits,
                               uint16_t width,
                               uint16_t height,
                               uint16_t stride,
                               uint16_t scale,
                               uint16_t fg,
                               uint16_t bg)
{
    if ((NULL == p_bits) || (0U == width) || (0U == height) || (0U == scale) ||
        (stride < (uint16_t) ((width + 7U) / 8U)))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    uint32_t const out_w = (uint32_t) width * (uint32_t) scale;
    uint32_t const out_h = (uint32_t) height * (uint32_t) scale;
    if ((x0 < 0) || (y0 < 0) ||
        (((uint32_t) x0 + out_w) > (uint32_t) LCD_H_RES) ||
        (((uint32_t) y0 + out_h) > (uint32_t) LCD_V_RES))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == set_window((uint16_t) x0,
                                                (uint16_t) y0,
                                                (uint16_t) ((uint32_t) x0 + out_w - 1U),
                                                (uint16_t) ((uint32_t) y0 + out_h - 1U)),
                     FSP_ERR_ABORTED);

    for (uint32_t src_y = 0U; src_y < height; src_y++)
    {
        uint8_t const * const p_row = &p_bits[src_y * stride];
        uint32_t written = 0U;
        for (uint32_t src_x = 0U; src_x < width; src_x++)
        {
            bool const ink = (0U != ((p_row[src_x >> 3] >> (7U - (src_x & 7U))) & 1U));
            uint16_t const color = ink ? fg : bg;
            uint8_t const hi = (uint8_t) (color >> 8);
            uint8_t const lo = (uint8_t) color;
            for (uint32_t k = 0U; k < scale; k++)
            {
                s_line_buffer[written++] = hi;
                s_line_buffer[written++] = lo;
            }
        }

        /* 同一行数据发 scale 次 = 纵向也放大 scale 倍。 */
        for (uint32_t k = 0U; k < scale; k++)
        {
            FSP_ERROR_RETURN(FSP_SUCCESS == write_data(s_line_buffer, written), FSP_ERR_ABORTED);
        }
    }

    return FSP_SUCCESS;
}
