/* 在电脑上把整套界面跑起来：一块内存里的帧缓冲 + 一个虚拟时钟 + 一段脚本化的
 * 手指。
 *
 * 为什么要这个东西
 * ----------------
 * 界面有四个游戏、一个自检页、一个菜单，全是"画在哪、点哪儿有反应"这类**只有
 * 看见才知道对不对**的东西。烧一次板子要几十秒，还得有人盯着屏幕，改一个像素
 * 的版面就得重来一遍。在电脑上跑一遍出 PNG，几百毫秒，而且能进 CI。
 *
 * 这份实现和 firmware/src/game_port_ra8p1.c 是同一个接口的两个后端，界面代码
 * 一个字都不用改 —— 谁偷偷 include 了 hal_data.h，这边就编不过，规矩是自动执
 * 行的。
 *
 * 怎么让"永远不返回"的界面能被测
 * ------------------------------
 * games_run() 是个死循环，跑起来就不回来。所以虚拟时钟到点之后
 * port_sleep_ms() 直接 longjmp 回 sim_run() —— 相当于给被测代码一个时间预算，
 * 用完就把它从任意深度的调用栈里拽出来。比起改被测代码去加一个"跑几轮就退出"
 * 的开关，这样一行界面代码都不用为测试让步。
 */
#ifndef GAME_PORT_SIM_H
#define GAME_PORT_SIM_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "game_port.h"

typedef enum e_sim_action_kind
{
    SIM_DOWN = 0,   /* 手指按到 (a, b) */
    SIM_UP,         /* 手指抬起 */
    SIM_TAP,        /* 按下 (a, b)，80 ms 之后自己抬起 */
    SIM_SHOT,       /* 存一张截图，文件名是 name */
    SIM_SPEAKING,   /* a != 0 表示模型开口 */
    SIM_FACE,       /* 上位机换表情，下标是 a */
    SIM_GAME,       /* 上位机叫开游戏，下标是 a */
} sim_action_kind_t;

typedef struct st_sim_action
{
    uint32_t          at_ms;   /* 虚拟时钟到这个时刻就执行 */
    sim_action_kind_t kind;
    int               a;
    int               b;
    char const *      name;
} sim_action_t;

/* 跑一段脚本。
 *
 * entry 是被测的入口（一般是 games_run 的包装），它可以永不返回 —— 虚拟时钟走
 * 到 end_ms 就把它拽出来。脚本按 at_ms 升序执行，同一时刻的多条按数组顺序。
 *
 * 返回被测代码自己返回了没有（true = 它自己 return 了，没到时间上限）。 */
bool sim_run(void (* entry)(void),
             sim_action_t const * p_script,
             size_t               count,
             uint32_t             end_ms);

/* 截图存到哪个目录，默认 "sim/out"。 */
void sim_set_output_dir(char const * dir);

/* 帧缓冲的当前内容，RGB565，行优先。给断言用（比如"这块地方应该是标题栏蓝"）。 */
uint16_t sim_pixel(int x, int y);

/* 立刻存一张图（脚本之外也能用）。 */
void sim_screenshot(char const * name);

/* 统计：这一轮画了多少个像素。"只重画变了的那一块"那条规矩靠它量。 */
uint64_t sim_pixels_drawn(void);
void     sim_reset_pixels_drawn(void);

#endif /* GAME_PORT_SIM_H */
