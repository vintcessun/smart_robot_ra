/* 屏幕这条线的入口：把面板和触摸拉起来，然后把屏幕交给 games.c。
 *
 * 开机顺序（和 ESP32 那版一致）：
 *
 *   1. 三条彩条 —— 确认 SPI 和窗口设置是通的，比直接画图更容易看出"屏幕根本
 *      没亮"。
 *   2. TATA 开机图 —— 屏幕链路的自检：字是正的就说明 SPI、MADCTL、行序、位序
 *      全对，镜像或倒置一眼就能看出来。
 *   3. 开机自检页 —— **只在有问题的时候才出现**（game_health.c）。
 *   4. 游戏菜单 -> 四个小游戏，永远不返回。
 *
 * 表情去哪了：表情现在**只在模型说话的时候**满屏显示（games.c 的 ctx_gate）。
 * 不说话的时候屏幕是给孩子玩的，不是一张一直挂着的脸 —— 这是参考工程
 * （D:\UserFiles\Desktop\rust\embassy\smart_robot）的行为，也是这次对齐的重点。
 * 上位机的 CMD_FACE 照收，只是记下下标等下一句话（见 mr_ctrl.c）。
 *
 * **所有 LCD/触摸访问都在这个线程里**。ra8p1_touch_port.c 的两个信号量是按
 * "只有 UI 线程一个消费者"写的，控制线程直接画会把信号量配对搞乱。
 */
#include "app_face_ui.h"

#include "board_config.h"
#include "common_utils.h"
#include "faces_gen.h"
#include "game_port.h"
#include "games.h"
#include "gt911.h"
#include "health.h"
#include "lcd_st7796.h"
#include "ra8p1_touch_port.h"
#include "tx_api.h"

#define COLOR_WHITE (0xFFFFU)
#define COLOR_BLACK (0x0000U)
#define COLOR_RED   (0xF800U)
#define COLOR_GREEN (0x07E0U)
#define COLOR_BLUE  (0x001FU)

/* 开机自检彩条停留多久，然后才画 startup 图。 */
#define BOOT_BARS_MS (600U)
/* startup 图停留多久，然后进自检页/菜单。 */
#define BOOT_LOGO_MS (1500U)

/* 三条彩条。 */
static void draw_boot_bars(void)
{
    int const third = (int) LCD_V_RES / 3;
    (void) lcd_fill_color(0, 0, (int) LCD_H_RES, third, COLOR_RED);
    (void) lcd_fill_color(0, third, (int) LCD_H_RES, third * 2, COLOR_GREEN);
    (void) lcd_fill_color(0, third * 2, (int) LCD_H_RES, (int) LCD_V_RES, COLOR_BLUE);
}

/* GT911 的 INT 中断。
 *
 * **现在不使能它**，留着只是因为向量表里有这一格（ra_gen/vector_data.c 的 [23]）。
 * 界面统一走 10 ms 轮询（game_input.h 说明了为什么：一次按下本来就要读几十遍才
 * 能滤掉 GT911 的漏报），中断除了多一条要论证的时序之外没有别的好处。留个计数
 * 器是为了万一以后要用，J-Link 直接读得到。 */
volatile uint32_t g_ui_touch_irqs;

void gt911_irq_isr(void);
void gt911_irq_isr(void)
{
    IRQn_Type const irq = R_FSP_CurrentIrqGet();
    R_BSP_IrqStatusClear(irq);
    g_ui_touch_irqs++;
}

/* 随机数种子。
 *
 * 熵来自 SysTick 的当前计数：它每个 CPU 周期减一，而"上电到 UI 线程跑到这里"
 * 这段时间有毫秒级的抖动（触摸/面板初始化里有好几处忙等和 I2C 应答），落到
 * 240 MHz 上就是几十万种可能。再混一个 tick 计数当第二路。
 *
 * 没用 DWT->CYCCNT：那个要 TRCENA 使能，没接调试器时读出来可能恒为 0，
 * 于是每次开机的牌都一样 —— 而这台机器多半是不接调试器用的。 */
static uint64_t boot_seed(void)
{
    uint32_t const systick = SysTick->VAL;
    uint32_t const ticks   = (uint32_t) tx_time_get();
    return ((uint64_t) systick << 32) ^ ((uint64_t) ticks * 0x9E3779B1ULL) ^ 0xA5A5F00DULL;
}

fsp_err_t app_face_ui_run(void)
{
    fsp_err_t err = touch_port_init();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("FACE: SPI/I2C 打开失败 0x%x\r\n", err);
        /* 「总」不在字模表里（tools/run_ui_sim.py 的字表检查抓到的）。这一行其实
         * 永远显示不出来 —— 总线都打不开，屏幕根本亮不了 —— 但留个表里有的词，
         * 免得以后有人把它挪到别处。 */
        health_report(HEALTH_DISPLAY, HEALTH_FAIL, "打不开");
        return err;
    }

    /* gt911_init() 里那次硬复位同时也是 **LCD 的复位**（CTP_SHARE_LCD_RST=1），
     * 所以它必须在 lcd_st7796_init() 之前跑。
     *
     * 但它失败**不能**中止：屏幕和触摸是两颗芯片两条总线，触摸不应答不代表屏幕
     * 不能显示。所以只记一行日志，后面走"没有触摸"那条路 —— 停在自检页上，把
     * 网络、声音的状态也一并写给拿着板子的人看。 */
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
        health_report(HEALTH_DISPLAY, HEALTH_FAIL, "没有应答");
        return err;
    }

    /* 能画出彩条就说明面板是好的。 */
    health_report(HEALTH_DISPLAY, HEALTH_OK, NULL);
    health_report(HEALTH_TOUCH, touch_ok ? HEALTH_OK : HEALTH_FAIL,
                  touch_ok ? NULL : "没有响应");

    /* 先画满一屏再点背光。
     *
     * lcd_st7796_init() 末尾就把背光打开了，而这时候面板 RAM 里是上电时的随机
     * 内容 —— 一屏花点亮着，直到下面第一次填色盖掉它。480x320 走 8.93 MHz 的
     * SPI 要 275 ms，那是**肉眼完全看得见**的一段花屏。参考工程为此专门把点背光
     * 挪到画完开机图之后，这里同理，只是我们要让彩条也被看见，所以是"画完彩条
     * 再点"而不是"画完开机图再点"。 */
    (void) lcd_set_backlight(false);
    draw_boot_bars();
    (void) lcd_set_backlight(true);
    port_sleep_ms(BOOT_BARS_MS);

    /* startup 图是屏幕链路的自检：字正着念得出来就说明整条路都对。 */
    (void) game_draw_face((uint32_t) FACE_STARTUP, 0, 0,
                          (uint16_t) FACE_SCALE, COLOR_BLACK, COLOR_WHITE);
    port_sleep_ms(BOOT_LOGO_MS);

    APP_PRINT("FACE: 就绪，%ux%u，%u 个表情 / %u 个小游戏%s\r\n",
              (unsigned) LCD_H_RES, (unsigned) LCD_V_RES,
              (unsigned) FACE_COUNT, (unsigned) GAME_COUNT,
              touch_ok ? "" : "（触摸不可用，停在自检页）");

    /* 不返回。 */
    games_run(touch_ok, boot_seed());
    return FSP_SUCCESS;
}
