/* 触摸事件层：把 GT911 的裸坐标变成"按下 / 拖动 / 抬起"。
 *
 * 面板驱动给的是每次轮询的瞬时状态。游戏在乎三件事，所以中间要隔一层：
 *
 * 1. **一次按下会被读到几十遍。** 10 ms 轮询一次，手指按下去半秒就是 50 次
 *    "有触摸"。落子只能认一次，所以状态机只在边沿上产生事件。
 * 2. **GT911 会在按住不动的时候漏报。** 手指静止时电容变化小，偶尔某次轮询报
 *    0 个点，下一次又回来了。照字面理解就是"抬起又按下"，一次点击变两次。所以
 *    要连着 INPUT_RELEASE_READS 次空读才算真抬起。
 * 3. **抬起的那一下坐标会飘。** 手指离开屏幕的瞬间接触面积变小，最后一两次读
 *    数会往边上跑。所以 INPUT_RELEASE 报的是**最后一次稳定按下**的坐标，不是
 *    抬起瞬间的坐标。
 *
 * input_feed() 是纯函数（读数进、事件出），不碰硬件，所以上面这三条在 PC 端的
 * tests/ 里都是可以直接断言的。
 */
#ifndef GAME_INPUT_H
#define GAME_INPUT_H

#include <stdbool.h>
#include <stdint.h>

#include "game_port.h"

/* 轮询间隔。GT911 内部大约 100 Hz 出一次坐标，10 ms 追得上，又不会把 I2C 占满。 */
#define INPUT_POLL_MS (10U)

/* 连着这么多次空读才承认手指抬起来了，理由见上面第 2 条。
 * 3 次 = 30 ms，比漏报长、比人手最快的两次点击（~120 ms）短。 */
#define INPUT_RELEASE_READS (3U)

/* 按下之后移动超过这么多像素才算拖动。低于它的抖动忽略，免得手指压在屏上不动
 * 时产生一串没用的拖动事件。 */
#define INPUT_DRAG_SLOP (6)

typedef enum e_input_event
{
    INPUT_NONE = 0,
    /* 手指刚碰到屏幕。打地鼠这种要立刻反馈的用它。 */
    INPUT_PRESS,
    /* 按住并移动。华容道的滑动手势是拿按下点和抬起点作差算的，不订阅这个；
     * 留着是给以后要做跟手拖动的人。 */
    INPUT_DRAG,
    /* 手指离开，坐标是最后一次稳定按下的位置。落子、翻牌、按按钮都用它 ——
     * 手指滑出按钮再抬起就不该触发，这是所有触摸界面的通行规矩。 */
    INPUT_RELEASE,
} input_event_t;

typedef struct st_input
{
    bool     down;          /* 现在有没有手指压着 */
    int      x;             /* 压着的位置 */
    int      y;
    int      report_x;      /* 上一次报拖动的位置，用来算 INPUT_DRAG_SLOP */
    int      report_y;
    uint8_t  empty;         /* 连续空读计数 */
} input_t;

void input_reset(input_t * p_input);

/* 喂一次轮询结果，吐出 0 或 1 个事件。纯函数，不碰硬件。
 * 事件坐标从 p_x/p_y 出（INPUT_NONE 时不写）。 */
input_event_t input_feed(input_t * p_input, game_touch_t const * p_data, int * p_x, int * p_y);

#endif /* GAME_INPUT_H */
