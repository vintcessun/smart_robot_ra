/* 机器人脸 —— UI 线程的主体。
 *
 * 做三件事：
 *   1. 开机把 startup 图（"TATA"）画出来，作为屏幕链路的自检：字是正的就说明
 *      SPI、MADCTL、行序、位序全对；镜像或倒置一眼就能看出来。
 *   2. 收上位机的 CMD_FACE，切换 22 个内置表情之一。
 *   3. 手指点一下屏幕 = 切下一个表情，这样不接电脑也能验证触摸这条线。
 *
 * 素材在 faces_gen.c：1bpp、120x80 的逻辑网格、画的时候放大 4 倍正好铺满
 * 480x320。和 ESP32 那版固件同一份字节，见 tools/gen_faces_c.py。
 *
 * **所有 LCD/触摸访问都在这个线程里**。ra8p1_touch_port.c 的两个信号量是按
 * "只有 UI 线程一个消费者"写的，控制线程直接画会把信号量配对搞乱。所以
 * ui_face_set() 只登记下标 + 置事件标志。
 */
#include "app_face_ui.h"
#include "board_config.h"
#include "faces_gen.h"
#include "gt911.h"
#include "lcd_st7796.h"
#include "ra8p1_touch_port.h"
#include "vector_data.h"
#include "tx_api.h"
#include "common_utils.h"

#define COLOR_WHITE  (0xFFFFU)
#define COLOR_BLACK  (0x0000U)
#define COLOR_RED    (0xF800U)
#define COLOR_GREEN  (0x07E0U)
#define COLOR_BLUE   (0x001FU)

/* 开机自检彩条停留多久，然后才画 startup 图。 */
#define BOOT_BARS_MS (600U)
/* startup 图停留多久，然后落到默认表情。 */
#define BOOT_LOGO_MS (1500U)
/* 上电默认表情：19 = smile。 */
#define DEFAULT_FACE (19U)

/* 裸机版用 volatile bool + 1 ms 轮询；ThreadX 里改成事件标志：ISR 里 set，
 * UI 线程 get 时带 20 ms 超时。
 *
 * 那个 20 ms 的兜底**不能去掉** —— NVIC 使能之前 INT 可能已经是低电平了，
 * 边沿早就过去，没有兜底就永远等不到第一个中断。顺带它也让"请求的表情"这条
 * 路即使漏了事件标志也能在 20 ms 内被发现。 */
#define UI_EVT_TOUCH (1UL << 0)
#define UI_EVT_FACE  (1UL << 1)

static TX_EVENT_FLAGS_GROUP s_ui_events;
static volatile bool        s_ui_events_ready;

/* 上位机请求的表情下标；UI 线程发现它和 s_shown_face 不一样就重画。
 * 写方可能是控制线程，读方是 UI 线程，32 位对齐的整数读写在 M85 上是原子的。 */
static volatile uint32_t s_requested_face = UI_FACE_NONE;
static volatile uint32_t s_shown_face     = UI_FACE_NONE;
/* 纯诊断：J-Link 直接读得到。 */
volatile uint32_t g_ui_face_requests;
volatile uint32_t g_ui_face_draws;
volatile uint32_t g_ui_touch_taps;

void gt911_irq_isr(void);

void gt911_irq_isr(void)
{
    IRQn_Type const irq = R_FSP_CurrentIrqGet();
    R_BSP_IrqStatusClear(irq);
    if (s_ui_events_ready)
    {
        (void) tx_event_flags_set(&s_ui_events, UI_EVT_TOUCH, TX_OR);
    }
}

static void gt911_irq_enable(void)
{
    IRQn_Type const irq = VECTOR_NUMBER_ICU_IRQ11;

    /* gt911_init() 复位期间会临时把 INT 当输出用来选地址，之后还原成普通输入。
     * 使能 ICU IRQ11 之前必须先把引脚的 IRQ 输入通路重新打开，否则边沿到不了 ICU。 */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl,
                           PIN_CTP_INT,
                           IOPORT_CFG_PORT_DIRECTION_INPUT |
                           IOPORT_CFG_PULLUP_ENABLE |
                           IOPORT_CFG_IRQ_ENABLE);

    /* P006 就是 IRQ11。GT911 有新坐标时把 INT 拉低。 */
    uint32_t const event_link = R_ICU->IELSR[irq];
    R_ICU->IELSR[irq] = 0U;
    R_ICU->IRQCRa[11] = 0U; /* IRQMD=0：下降沿；数字滤波关掉。 */
    R_ICU->IELSR[irq] = event_link;
    R_BSP_IrqCfgEnable(irq, 5U, NULL);

    /* 使能之前 INT 可能已经低了，先补一次。 */
    (void) tx_event_flags_set(&s_ui_events, UI_EVT_TOUCH, TX_OR);
}

bool ui_face_set(uint32_t index)
{
    if (index >= FACE_COUNT)
    {
        return false;
    }

    g_ui_face_requests++;
    s_requested_face = index;
    if (s_ui_events_ready)
    {
        (void) tx_event_flags_set(&s_ui_events, UI_EVT_FACE, TX_OR);
    }
    /* 事件标志漏了也不要紧：UI 线程每 20 ms 醒一次，也会比较这两个下标。 */
    return true;
}

uint32_t ui_face_current(void)
{
    return s_shown_face;
}

/* 一张图解开是 1200 字节。放静态不放栈上：UI 线程栈 6 KB，
 * 而且只有这一个线程会碰它，不需要加锁。 */
static uint8_t s_face_buffer[FACE_IMAGE_BYTES];

static fsp_err_t draw_bitmap_fullscreen(uint32_t index)
{
    if (!face_decode(index, s_face_buffer))
    {
        return FSP_ERR_INVALID_DATA;
    }

    /* 黑墨白底 —— 这些素材本来就是给单色 OLED 画的。 */
    return lcd_draw_bitmap_1bpp(0, 0,
                                s_face_buffer,
                                (uint16_t) FACE_WIDTH,
                                (uint16_t) FACE_HEIGHT,
                                (uint16_t) FACE_STRIDE,
                                (uint16_t) FACE_SCALE,
                                COLOR_BLACK,
                                COLOR_WHITE);
}

static void draw_face(uint32_t index)
{
    if (index >= FACE_COUNT)
    {
        return;
    }

    fsp_err_t const err = draw_bitmap_fullscreen(index);
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("FACE: 画第 %lu 个表情失败 0x%x\r\n", (unsigned long) index, err);
        return;
    }

    s_shown_face = index;
    g_ui_face_draws++;
    APP_PRINT("FACE: -> %lu (%s)\r\n", (unsigned long) index, g_face_names[index]);
}

/* 三条彩条：确认 SPI 和窗口设置是通的，比直接画图更容易看出"屏幕根本没亮"。 */
static void draw_boot_bars(void)
{
    int const third = (int) LCD_V_RES / 3;
    (void) lcd_fill_color(0, 0, (int) LCD_H_RES, third, COLOR_RED);
    (void) lcd_fill_color(0, third, (int) LCD_H_RES, third * 2, COLOR_GREEN);
    (void) lcd_fill_color(0, third * 2, (int) LCD_H_RES, (int) LCD_V_RES, COLOR_BLUE);
}

fsp_err_t app_face_ui_run(void)
{
    if (!s_ui_events_ready)
    {
        if (TX_SUCCESS != tx_event_flags_create(&s_ui_events, (CHAR *) "ui events"))
        {
            return FSP_ERR_INTERNAL;
        }
        s_ui_events_ready = true;
    }

    fsp_err_t err = touch_port_init();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("FACE: SPI/I2C 打开失败 0x%x\r\n", err);
        return err;
    }

    /* gt911_init() 里那次硬复位同时也是 **LCD 的复位**（CTP_SHARE_LCD_RST=1），
     * 所以它必须在 lcd_st7796_init() 之前跑。
     *
     * 但它失败**不能**中止：屏幕和触摸是两颗芯片两条总线，触摸不应答不代表
     * 屏幕不能显示，而这一版的验收线是"屏幕显示正确"。所以只记一行日志，
     * 后面不再碰 GT911（否则每次读都要等 100 ms 超时）。 */
    bool touch_ok = true;
    err = gt911_init();
    if (FSP_SUCCESS != err)
    {
        touch_ok = false;
        APP_PRINT("FACE: GT911 没有应答 0x%x —— 只显示不触摸\r\n", err);
    }

    err = lcd_st7796_init();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("FACE: ST7796 初始化失败 0x%x\r\n", err);
        return err;
    }

    draw_boot_bars();
    touch_port_delay_ms(BOOT_BARS_MS);

    /* startup 图是屏幕链路的自检：字正着念得出来就说明整条路都对。 */
    (void) draw_bitmap_fullscreen(FACE_STARTUP);
    touch_port_delay_ms(BOOT_LOGO_MS);

    if (touch_ok)
    {
        gt911_irq_enable();
    }

    APP_PRINT("FACE: 就绪，%ux%u，共 %u 个表情%s\r\n",
              (unsigned) LCD_H_RES, (unsigned) LCD_V_RES, (unsigned) FACE_COUNT,
              touch_ok ? "，点屏幕切下一个" : "（触摸不可用）");

    /* 上电先落到默认表情；如果这期间上位机已经发过 CMD_FACE，用它的。 */
    if (UI_FACE_NONE == s_requested_face)
    {
        s_requested_face = DEFAULT_FACE;
    }

    bool was_pressed = false;
    for (;;)
    {
        ULONG flags = 0U;
        (void) tx_event_flags_get(&s_ui_events,
                                  UI_EVT_TOUCH | UI_EVT_FACE,
                                  TX_OR_CLEAR,
                                  &flags,
                                  20U);

        /* 先处理表情请求。绘制期间来的多次请求会被压成最后一次 —— 这正是想要的。 */
        uint32_t const wanted = s_requested_face;
        if ((wanted != s_shown_face) && (wanted < FACE_COUNT))
        {
            draw_face(wanted);
        }

        if (!touch_ok)
        {
            continue;
        }

        gt911_data_t touch;
        if (FSP_SUCCESS != gt911_read(&touch))
        {
            tx_thread_sleep(2U);
            continue;
        }

        bool const pressed = touch.pressed && (0U != touch.count);
        if (pressed && !was_pressed)
        {
            g_ui_touch_taps++;
            uint32_t const next = (s_shown_face >= (FACE_COUNT - 1U)) ? 0U : (s_shown_face + 1U);
            s_requested_face = next;
        }
        was_pressed = pressed;
    }
}
