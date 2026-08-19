#include "app_touch_paint.h"
#include "board_config.h"
#include "gt911.h"
#include "lcd_st7796.h"
#include "ra8p1_touch_port.h"
#include "vector_data.h"
#include "tx_api.h"
#include "common_utils.h"

/* The copied e2 studio build metadata still contains the original absolute
 * generated-header search path. Keep the new vector allocation explicit here
 * so the standalone desktop copy builds independently. */
#ifndef VECTOR_NUMBER_ICU_IRQ11
 #define VECTOR_NUMBER_ICU_IRQ11 ((IRQn_Type) 6)
#endif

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

/* 裸机版用 volatile bool + 1 ms 轮询。搬进 ThreadX 之后改成事件标志：
 * ISR 里 set，UI 线程 get 时带 20 ms 超时。
 *
 * 那个 20 ms 的兜底**不能去掉** —— 原注释说明了理由：NVIC 使能之前 INT 可能
 * 已经是低电平了，边沿早就过去，没有兜底就永远等不到第一个中断。 */
#define UI_EVT_TOUCH (1UL << 0)

static TX_EVENT_FLAGS_GROUP s_ui_events;
static bool s_ui_events_ready;

void gt911_irq_isr(void);

void gt911_irq_isr(void)
{
    IRQn_Type const irq = R_FSP_CurrentIrqGet();
    R_BSP_IrqStatusClear(irq);
    (void) tx_event_flags_set(&s_ui_events, UI_EVT_TOUCH, TX_OR);
}

static void gt911_irq_enable(void)
{
    IRQn_Type const irq = VECTOR_NUMBER_ICU_IRQ11;

    /* gt911_init() temporarily drives INT during address selection and then
     * restores it as a plain GPIO input. Re-enable the pin's IRQ input path
     * before enabling ICU IRQ11, otherwise no edge can reach the ICU. */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl,
                           PIN_CTP_INT,
                           IOPORT_CFG_PORT_DIRECTION_INPUT |
                           IOPORT_CFG_PULLUP_ENABLE |
                           IOPORT_CFG_IRQ_ENABLE);

    /* P006 is IRQ11. GT911 pulls INT low when new coordinates are ready. */
    uint32_t const event_link = R_ICU->IELSR[irq];
    R_ICU->IELSR[irq] = 0U;
    R_ICU->IRQCRa[11] = 0U; /* IRQMD=0: falling edge; digital filter disabled. */
    R_ICU->IELSR[irq] = event_link;
    R_BSP_IrqCfgEnable(irq, 5U, NULL);

    /* Also read once in case INT was already low before the NVIC was enabled. */
    (void) tx_event_flags_set(&s_ui_events, UI_EVT_TOUCH, TX_OR);
}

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

    if (!s_ui_events_ready)
    {
        if (TX_SUCCESS != tx_event_flags_create(&s_ui_events, (CHAR *) "ui events"))
        {
            return FSP_ERR_INTERNAL;
        }
        s_ui_events_ready = true;
    }

    fsp_err_t init_err = touch_port_init();
    if (FSP_SUCCESS != init_err)
    {
        APP_PRINT("TOUCH: SPI/I2C 打开失败 0x%x\r\n", init_err);
        return init_err;
    }

    /* 屏幕没接的时候 GT911 不会 ACK，这里必然失败。**不要在这里死循环或者
     * __BKPT** —— 音视频那三条线跟屏幕没关系，屏幕缺席不该把整机拖下水。
     * 把错误返回上去，由 ui_thread 决定是重试还是让开。 */
    init_err = gt911_init();
    if (FSP_SUCCESS != init_err)
    {
        APP_PRINT("TOUCH: GT911 没有应答 0x%x（屏幕没接？）\r\n", init_err);
        return init_err;
    }

    init_err = lcd_st7796_init();
    if (FSP_SUCCESS != init_err)
    {
        APP_PRINT("TOUCH: ST7796 初始化失败 0x%x\r\n", init_err);
        return init_err;
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == draw_color_bars(), FSP_ERR_ABORTED);
    touch_port_delay_ms(1500U);
    FSP_ERROR_RETURN(FSP_SUCCESS == clear_canvas(), FSP_ERR_ABORTED);
    gt911_irq_enable();
    APP_PRINT("TOUCH: 就绪，%ux%u，手指划线，右上角方块清屏\r\n",
              (unsigned) LCD_H_RES, (unsigned) LCD_V_RES);

    for (;;)
    {
        /* 等触摸中断，最多等 20 ms。超时也照读一次 —— 见 UI_EVT_TOUCH 的注释：
         * 中断使能之前 INT 已经拉低的情况只能靠这个兜住。 */
        ULONG flags = 0U;
        (void) tx_event_flags_get(&s_ui_events, UI_EVT_TOUCH, TX_OR_CLEAR, &flags, 20U);

        gt911_data_t touch;
        fsp_err_t err = gt911_read(&touch);
        if (FSP_SUCCESS != err)
        {
            tx_thread_sleep(2U);
            continue;
        }

        if ((!touch.pressed) || (0U == touch.count))
        {
            for (size_t i = 0U; i < GT911_MAX_TOUCH; i++)
            {
                last_x[i] = INVALID_COORD;
                last_y[i] = INVALID_COORD;
            }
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
    }
}
