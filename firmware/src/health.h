/* 开机自检：各个子系统把自己的状态报到这里，屏幕上按需显示。
 *
 * 开机流程是「TATA 开机图 -> 自检 -> 正式界面」，而**自检页只在有问题的时候才
 * 出现**（见 game_health.c）。一切正常就直接进游戏菜单，不拿一屏"全是绿勾"去挡
 * 着孩子。
 *
 * 为什么又是一个谁也不依赖的模块：报状态的是屏幕/触摸/音频/网络/舵机，显示的
 * 是游戏那一摊。这些东西可以任意组合缺席（屏幕没插、网线没接、舵机没上电），
 * 谁也不该依赖谁，所以登记表自己一个模块。没报过的项永远停在 HEALTH_PENDING，
 * 显示时会被跳过 —— 一台没装音频的机器上写一行"声音：检查中"只会让人以为坏了。
 */
#ifndef HEALTH_H
#define HEALTH_H

#include <stdbool.h>
#include <stdint.h>

/* 自检项。**顺序就是屏幕上的显示顺序**，从"最要紧"排到"可有可无"。 */
typedef enum e_health_subsystem
{
    HEALTH_DISPLAY = 0, /* ST7796 面板。能看到这一页就说明它是好的 */
    HEALTH_TOUCH,       /* GT911 触摸。坏了游戏就没法玩，所以排在最前面 */
    HEALTH_AUDIO,       /* ES8311 编解码器 */
    HEALTH_NETWORK,     /* 以太网。note 是链路状态，ip 是板子拿到的地址 */
    HEALTH_SERVER,      /* 上位机。ip 是当前生效的那个地址 */
    HEALTH_MEMORY,      /* 内存/缓冲池 */
    HEALTH_SERVO,       /* LX-16A 舵机总线 */
    HEALTH_COUNT,
} health_subsystem_t;

typedef enum e_health_state
{
    HEALTH_PENDING = 0, /* 还没报过 —— 要么没编进来，要么还在初始化。显示时跳过 */
    HEALTH_OK,
    HEALTH_WARN,        /* 能用，但缺了点什么 */
    HEALTH_FAIL,        /* 坏的，对应的功能没了 */
} health_state_t;

typedef struct st_health_entry
{
    health_state_t state;
    /* 一句话补充："没有响应"、链路速率之类。NULL 或空串就是没有。
     * 只能指向**静态生存期**的字符串（字面量），表里不做拷贝。 */
    char const *   note;
    /* 有地址就显示。0 = 没有。主机字节序。 */
    uint32_t       ip;
} health_entry_t;

/* 要不要因为它而弹自检页。 */
static inline bool health_is_problem(health_state_t state)
{
    return (HEALTH_WARN == state) || (HEALTH_FAIL == state);
}

/* 报一个状态。note 不需要就传 NULL。 */
void health_report(health_subsystem_t which, health_state_t state, char const * note);

/* 报一个带地址的状态（网络、上位机）。 */
void health_report_ip(health_subsystem_t which,
                      health_state_t     state,
                      char const *       note,
                      uint32_t           ip);

/* 读一项。 */
void health_get(health_subsystem_t which, health_entry_t * p_out);

/* 整张表的快照。p_out 至少 HEALTH_COUNT 个。 */
void health_snapshot(health_entry_t * p_out);

/* 有没有需要让人看一眼的问题。
 *
 * HEALTH_PENDING **不算问题**：开机那几秒网络多半还没起来，为这个拦住孩子玩游
 * 戏没道理 —— 它自己会在连上之后更新，而自检页是开机那一刻的快照。 */
bool health_has_problem(void);

/* 屏幕上显示的名字。 */
char const * health_label(health_subsystem_t which);

#endif /* HEALTH_H */
