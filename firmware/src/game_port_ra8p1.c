/* game_port.h 在 RA8P1 上的实现。整套界面和硬件的接触面就这么大。
 *
 * **所有调用都必须发生在 UI 线程里。** ra8p1_touch_port.c 里那两个信号量是按
 * "只有一个消费者"写的，别的线程直接画会把信号量配对搞乱 —— 控制线程要换表情
 * 只能通过 attention.c 登记一个下标，真正的绘制由 UI 线程做。
 */
#include "game_port.h"

#include "board_config.h"
#include "gt911.h"
#include "lcd_st7796.h"
#include "ra8p1_touch_port.h"
#include "tx_api.h"

_Static_assert(GAME_SCREEN_W == (int) LCD_H_RES, "界面按 480x320 排的版");
_Static_assert(GAME_SCREEN_H == (int) LCD_V_RES, "界面按 480x320 排的版");
_Static_assert(GAME_MAX_TOUCH == (int) GT911_MAX_TOUCH, "触摸点数要和驱动一致");

void port_fill(int x0, int y0, int x1, int y1, uint16_t color)
{
    /* 裁到屏内。游戏画圆、画线的时候会算出越界的坐标（比如半径盖过边缘），
     * 让这里统一挡住比在每个调用点判一次省事也更不容易漏。 */
    if (x0 < 0)
    {
        x0 = 0;
    }
    if (y0 < 0)
    {
        y0 = 0;
    }
    if (x1 > GAME_SCREEN_W)
    {
        x1 = GAME_SCREEN_W;
    }
    if (y1 > GAME_SCREEN_H)
    {
        y1 = GAME_SCREEN_H;
    }
    if ((x1 <= x0) || (y1 <= y0))
    {
        return;
    }
    (void) lcd_fill_color(x0, y0, x1, y1, color);
}

void port_bitmap_1bpp(int             x,
                      int             y,
                      uint8_t const * p_bits,
                      uint16_t        width,
                      uint16_t        height,
                      uint16_t        stride,
                      uint16_t        scale,
                      uint16_t        fg,
                      uint16_t        bg)
{
    (void) lcd_draw_bitmap_1bpp(x, y, p_bits, width, height, stride, scale, fg, bg);
}

bool port_touch_read(game_touch_t * p_out)
{
    gt911_data_t data;
    if (FSP_SUCCESS != gt911_read(&data))
    {
        return false;
    }
    for (uint32_t i = 0U; i < GAME_MAX_TOUCH; i++)
    {
        p_out->x[i] = data.x[i];
        p_out->y[i] = data.y[i];
    }
    p_out->count   = data.count;
    p_out->pressed = data.pressed;
    return true;
}

uint32_t port_now_ms(void)
{
    /* ThreadX 的 tick 是 1 ms（TX_TIMER_TICKS_PER_SECOND = 1000）。真不是的话
     * 下面这一行会算错，所以断言一下而不是默默换算。 */
#if (TX_TIMER_TICKS_PER_SECOND != 1000)
 #error "port_now_ms 假设 1 ms 一个 tick"
#endif
    return (uint32_t) tx_time_get();
}

void port_sleep_ms(uint32_t ms)
{
    if (0U == ms)
    {
        /* 让一次 CPU，别忙等。 */
        (void) tx_thread_relinquish();
        return;
    }
    (void) tx_thread_sleep(ms);
}

void port_backlight(bool on)
{
    (void) lcd_set_backlight(on);
}

/* 关中断的临界区。**不可重入** —— health.c 里没有嵌套，别加。 */
static UINT s_saved_interrupt_posture;

void port_lock(void)
{
    s_saved_interrupt_posture = tx_interrupt_control(TX_INT_DISABLE);
}

void port_unlock(void)
{
    (void) tx_interrupt_control(s_saved_interrupt_posture);
}
