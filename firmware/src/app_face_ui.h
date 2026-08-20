/* 屏幕这条线的入口。
 *
 * 名字是历史包袱：这个文件曾经只干一件事 —— 把表情画到 ST7796 上。现在它把面板
 * 和触摸拉起来之后就把屏幕交给 games.c（自检页 -> 菜单 -> 四个小游戏），表情只
 * 在模型说话时满屏出现。改名会把 ra_gen/vector_data.c 里那条 gt911_irq_isr 的
 * 引用和一堆 include 一起搅动，不值得。
 *
 * 上位机要换表情/开游戏走的是 attention.h，不是这里 —— LCD 只能有一个使用者，
 * 见 game_port_ra8p1.c 顶上那段。
 */
#ifndef APP_FACE_UI_H
#define APP_FACE_UI_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"

/* UI 线程主体：初始化屏幕和触摸，然后把屏幕交给 games_run()。成功不返回。 */
fsp_err_t app_face_ui_run(void);

#endif /* APP_FACE_UI_H */
