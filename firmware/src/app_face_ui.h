/* 机器人脸：把内置表情画到 ST7796 上，并接受上位机的 CMD_FACE 切换。
 *
 * 只有 UI 线程碰 LCD/触摸 —— ra8p1_touch_port.c 里那两个信号量是按"一个消费者"
 * 设计的。所以 ui_face_set() 只登记一个下标，真正的绘制在 UI 线程里做。
 */
#ifndef APP_FACE_UI_H
#define APP_FACE_UI_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"
/* 调用方要 FACE_COUNT 才能判断下标范围，所以这里一并带出去。 */
#include "faces_gen.h"

/* UI 线程主体：初始化屏幕和触摸，然后一直显示表情。成功的话不返回。 */
fsp_err_t app_face_ui_run(void);

/* 请求切换到第 index 个表情。**可以从任意线程调用**（控制线程就是这么用的）：
 * 只写一个下标 + 置一个事件标志，绘制在 UI 线程里发生。
 * 越界返回 false。屏幕还没起来也返回 true —— 下标记着，屏幕一起来就画。 */
bool ui_face_set(uint32_t index);

/* 当前正显示的表情下标（还没画过任何表情时是 UI_FACE_NONE）。 */
#define UI_FACE_NONE (0xFFFFFFFFU)
uint32_t ui_face_current(void);

#endif /* APP_FACE_UI_H */
