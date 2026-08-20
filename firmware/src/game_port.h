/* 界面代码和板子之间的**唯一**接口。
 *
 * 下面这一层薄薄的六个函数，是 game_ui / game_text / game_input / 四个小游戏
 * 和硬件之间全部的联系。它们在两个地方各有一份实现：
 *
 *   板上   game_port_ra8p1.c   -> lcd_st7796.c / gt911.c / ThreadX
 *   电脑   sim/game_port_sim.c -> 一块内存里的 RGB565 帧缓冲 + 脚本化的触摸
 *
 * 为什么要这么一层：**界面得能在没有板子的时候验证**。整套界面有四个游戏、一
 * 个自检页、一个菜单，全是"画在哪、点哪儿有反应"这类只有看见才知道对不对的东
 * 西。烧一次板子几十秒，还得有人盯着屏幕；在电脑上跑一遍出 PNG，几百毫秒，而
 * 且能进 CI。所以除了这个头文件，界面代码一行 FSP、一行 ThreadX 都不许碰 ——
 * `sim/` 下那份实现就是这条规矩的执行者：谁偷偷 include 了 hal_data.h，电脑上
 * 那份就编不过。
 *
 * 坐标一律用 int、颜色一律 RGB565、矩形一律**半开区间** [x0, x1) x [y0, y1)，
 * 跟 lcd_fill_color() 一致。
 */
#ifndef GAME_PORT_H
#define GAME_PORT_H

#include <stdbool.h>
#include <stdint.h>

/* 面板尺寸。板上和 board_config.h 的 LCD_H_RES/LCD_V_RES 一致，
 * game_port_ra8p1.c 里有 _Static_assert 盯着。 */
#define GAME_SCREEN_W (480)
#define GAME_SCREEN_H (320)

/* GT911 一次最多报几个点。跟 board_config.h 的 GT911_MAX_TOUCH 一致。 */
#define GAME_MAX_TOUCH (5)

/* 一次触摸读数的原始样子。game_input.c 把它变成按下/拖动/抬起。 */
typedef struct st_game_touch
{
    uint16_t x[GAME_MAX_TOUCH];
    uint16_t y[GAME_MAX_TOUCH];
    uint8_t  count;
    bool     pressed;
} game_touch_t;

/* 填一个矩形，半开区间。越界的部分由实现自己裁掉。 */
void port_fill(int x0, int y0, int x1, int y1, uint16_t color);

/* 把 1bpp 位图放大 scale 倍画到 (x, y)：行优先、MSB = 最左像素、置位 = fg。
 * 表情图和字模用的是同一种格式，所以共用这一条路径。 */
void port_bitmap_1bpp(int             x,
                      int             y,
                      uint8_t const * p_bits,
                      uint16_t        width,
                      uint16_t        height,
                      uint16_t        stride,
                      uint16_t        scale,
                      uint16_t        fg,
                      uint16_t        bg);

/* 读一次触摸。返回 false = 这次没读到（I2C 偶发错误），调用方当作"没有手指"
 * 并接着轮询 —— 一次读失败不该让游戏卡死。 */
bool port_touch_read(game_touch_t * p_out);

/* 开机到现在的毫秒数。只用来算差值，回绕（约 49 天）不影响。 */
uint32_t port_now_ms(void);

/* 睡这么久。板上是 tx_thread_sleep，电脑上是推进模拟时钟。 */
void port_sleep_ms(uint32_t ms);

/* 背光。自检页在没有触摸时靠慢闪它表示"还活着"。 */
void port_backlight(bool on);

/* 一小段临界区。**只给自检登记表用**（health.c）：那张表是多个线程各写自己那
 * 一行、UI 线程整张读，一行里有状态/说明/地址三个字段，不锁的话读到的可能是
 * 半新半旧的一行。
 *
 * 板上实现是关中断（一次结构体拷贝，二十来条指令），电脑上是空操作。
 * **不可重入**，别嵌套 —— 目前也没有地方嵌套。 */
void port_lock(void);
void port_unlock(void);

/* 一行日志。板上走 RTT，电脑上走 stdout。 */
#if defined(GAME_HOST_BUILD)
 #include <stdio.h>
 #define GAME_LOG(...)    ((void) printf(__VA_ARGS__))
#else
 #include "common_utils.h"
 #define GAME_LOG(...)    APP_PRINT(__VA_ARGS__)
#endif

#endif /* GAME_PORT_H */
