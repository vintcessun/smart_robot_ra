/* 上位机下发的舵机动作，从控制口交到舵机总线上。
 *
 * 为什么单独一个模块
 * ------------------
 * 它是 mr_ctrl（收命令的）和 servo_bus（驱动总线的）唯一的交汇点，而那两个谁也
 * 不该依赖谁。和 ESP32 那版固件的 src/motion.rs 是同一个划法。
 *
 * 为什么是队列而不是"记住最后一个"
 * --------------------------------
 * 表情是**状态**，中间值丢了无所谓，最后一个才算数（所以 app_face_ui 那边只存
 * 一个下标）。动作不是：一段序列的每一帧都要按顺序走完，丢掉中间一帧就是动作
 * 变形。所以这里是队列。
 *
 * 队列满了**丢新的、不丢旧的**，并且如实记一条日志。反过来（丢旧的）会让已经
 * 排好的动作被后来的插队，比少做一帧更难看；而真正会填满队列的情况只有"上位机
 * 发得比舵机走得快"，那本身就该修上位机的节奏，不该在这里悄悄吞掉。
 *
 * 单位
 * ----
 * 位置是 LX-16A 的原始刻度（0..1000 对应 0..240 度），**不是角度**。换算在上位机
 * 那边做完，板子只管执行 —— 省得两边各写一份浮点换算然后差一个刻度。
 */
#ifndef MOTION_H
#define MOTION_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"

/* 一帧最多能带几个关节。
 *
 * **不是"机器人有几个关节"**：帧里带的是 (id, 位置) 对，关节数和 id 都跟着数据
 * 走。那台机器人当前是 17 个，id 是 43/42/41/33/32/31/25/24/15/14/23/13/22/12/
 * 21/11/51 —— 既不是 15 个也不连续，所以这里只定上限，不假设数量、更不假设
 * "id = 下标 + 1"。和 MR_MAX_JOINTS、上位机 sequences.py 里的同名常量一致。 */
#define MOTION_MAX_JOINTS  (24U)

typedef enum e_motion_kind
{
    MOTION_KIND_ONE = 0,   /* 单个关节转到某个位置 */
    MOTION_KIND_FRAME,     /* 一整帧若干关节，同时起步 */
    MOTION_KIND_READ,      /* 读一批关节的当前位置，结果回给上位机 */
} motion_kind_t;

typedef struct st_motion_command
{
    motion_kind_t kind;
    uint16_t      time_ms;                        /* ONE / FRAME 用 */
    uint8_t       count;                          /* FRAME / READ 里的关节个数 */
    uint8_t       ids[MOTION_MAX_JOINTS];
    uint16_t      units[MOTION_MAX_JOINTS];       /* FRAME 用；ONE 用 units[0] */
} motion_command_t;

/* 建队列和舵机线程并启动。可以重复调用。 */
fsp_err_t motion_start(void);

/* 排一条动作。**可以从任意线程调用**（控制线程就是这么用的），不阻塞。
 * 队列满了返回 false 并丢掉这一条。 */
bool motion_try_send(motion_command_t const * p_command);

/* 当前排了几条，纯诊断。 */
uint32_t motion_queued(void);

/* 诊断计数器，J-Link 直接读得到。 */
extern volatile uint32_t g_motion_enqueued;
extern volatile uint32_t g_motion_dropped;
extern volatile uint32_t g_motion_executed;

#endif /* MOTION_H */
