#include "motion.h"
#include "servo_bus.h"
#include "mr_ctrl.h"
#include "mr_protocol.h"
#include "common_utils.h"
#include "tx_api.h"
#include <string.h>

/* 队列深度。上位机是按每帧 dt_ms 掐着点发的，正常只会排 1~2 帧；给 8 帧的
 * 余量是留给网络抖动，再多就说明发端节奏不对了。 */
#define MOTION_DEPTH  (8U)

/* 舵机线程。
 * 16 = 低于 NetX IP(2)、音频(6)、控制口(10)、UI(12)，高于视频发送(18)。
 *
 * 为什么必须是**独立线程**：串口是独占的，一帧 24 个关节要占住它二十多毫秒，
 * 再加上 FRAME 走完要 sleep(time_ms)。让收控制包的那个循环直接写总线，放音、
 * 表情、PONG 全跟着卡。 */
#define MOTION_THREAD_STACK_SIZE (2048U)
#define MOTION_THREAD_PRIORITY   (16U)

/* 一条命令 80 字节左右，超过 TX_QUEUE 单条消息 64 字节的上限，所以不能直接
 * 塞进队列。用"静态槽 + 信号量计数"自己做一个环，比拆包重组简单也好读。 */
static motion_command_t s_slots[MOTION_DEPTH];
static uint32_t         s_head;                 /* 写入位置，只有生产者动 */
static uint32_t         s_tail;                 /* 取出位置，只有舵机线程动 */
static volatile uint32_t s_count;

static TX_MUTEX     s_lock;
static TX_SEMAPHORE s_items;
static bool         s_started;

static TX_THREAD s_motion_thread;
static ULONG     s_motion_stack[MOTION_THREAD_STACK_SIZE / sizeof(ULONG)];

volatile uint32_t g_motion_enqueued;
volatile uint32_t g_motion_dropped;
volatile uint32_t g_motion_executed;

bool motion_try_send(motion_command_t const * p_command)
{
    if ((NULL == p_command) || (!s_started))
    {
        return false;
    }

    if (TX_SUCCESS != tx_mutex_get(&s_lock, TX_NO_WAIT))
    {
        g_motion_dropped++;
        return false;
    }

    bool accepted = false;
    if (s_count < MOTION_DEPTH)
    {
        s_slots[s_head] = *p_command;
        s_head          = (s_head + 1U) % MOTION_DEPTH;
        s_count++;
        accepted = true;
    }
    (void) tx_mutex_put(&s_lock);

    if (!accepted)
    {
        g_motion_dropped++;
        return false;
    }

    g_motion_enqueued++;
    (void) tx_semaphore_put(&s_items);
    return true;
}

uint32_t motion_queued(void)
{
    return s_count;
}

static bool take(motion_command_t * p_out)
{
    if (TX_SUCCESS != tx_semaphore_get(&s_items, TX_WAIT_FOREVER))
    {
        return false;
    }
    if (TX_SUCCESS != tx_mutex_get(&s_lock, TX_WAIT_FOREVER))
    {
        return false;
    }
    bool got = false;
    if (s_count > 0U)
    {
        *p_out = s_slots[s_tail];
        s_tail = (s_tail + 1U) % MOTION_DEPTH;
        s_count--;
        got = true;
    }
    (void) tx_mutex_put(&s_lock);
    return got;
}

static void execute_frame(motion_command_t const * p_cmd)
{
    /* 逐个预装，最后一条广播让整帧关节**同时**起步。挨个 move_time_write 的话
     * 它们按发包顺序错开十几毫秒，动作是散的。和 ESP32 那版、以及 mtw 的
     * bus.execute_token() 是同一套。 */
    uint32_t failed = 0U;
    for (uint32_t i = 0U; i < p_cmd->count; i++)
    {
        if (FSP_SUCCESS != servo_move_time_wait_write(p_cmd->ids[i],
                                                      p_cmd->units[i],
                                                      p_cmd->time_ms))
        {
            failed++;
        }
    }

    fsp_err_t const err = servo_move_start(SERVO_BROADCAST_ID);
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("MOTION: 整帧起步失败 0x%x\r\n", err);
    }
    else if (failed > 0U)
    {
        APP_PRINT("MOTION: 整帧 %u 个关节里有 %lu 个没装上\r\n",
                  (unsigned) p_cmd->count, (unsigned long) failed);
    }

    /* 这一帧走完再取下一帧。不等的话下一帧会立刻覆盖掉还在走的这一帧，
     * 整段序列会缩成最后一个姿态。 */
    if (p_cmd->time_ms > 0U)
    {
        tx_thread_sleep((ULONG) p_cmd->time_ms);
    }
}

static void execute_read(motion_command_t const * p_cmd)
{
    /* 回给上位机的格式：cmd(1) + 个数(1) + N*(id(1) + 位置(2 LE))。 */
    uint8_t  body[2U + (MOTION_MAX_JOINTS * 3U)];
    uint32_t at      = 2U;
    uint8_t  answered = 0U;

    body[0] = MR_CMD_SERVO_STATE;

    for (uint32_t i = 0U; i < p_cmd->count; i++)
    {
        uint16_t units = 0U;
        if (servo_read_position(p_cmd->ids[i], &units))
        {
            body[at++] = p_cmd->ids[i];
            body[at++] = (uint8_t) (units & 0xFFU);
            body[at++] = (uint8_t) (units >> 8);
            answered++;
        }
    }
    body[1] = answered;

    if (answered < p_cmd->count)
    {
        APP_PRINT("MOTION: 读了 %u 个关节，只有 %u 个答话\r\n",
                  (unsigned) p_cmd->count, (unsigned) answered);
    }

    /* 一个都没答也照样回一条空的：上位机在等回复，不回它只能等超时。 */
    mr_ctrl_send_servo_state(body, at);
}

/* 开机往舵机总线连续发包，好让人**用眼睛**确认 SCI8 在发。
 *
 * 为什么需要它：正常的下发路径是"上位机 -> udp/2233 -> motion 队列 -> 串口"，
 * 一旦以太网不通（这块板的杜邦线反复松，见 hardware-test-log 第十/十二轮），
 * 就一个字节都发不出去，也就没法判断舵机这一侧到底通没通。这个自检把网络整个
 * 绕开：板子一上电就自己发，BusLinker 收到数据它的灯会闪。
 *
 * **发的是 LED 控制包，不是动作包。** 广播地址 0xFE，命令 CMD_LED_CTRL：
 *   · 它是一条真实的 LX-16A 帧，长度/校验和/时序和动作包完全一样，
 *     所以"灯闪"就等于"总线上真的有正确的帧在跑"；
 *   · 但它**不产生任何机械动作**。哪天真接上舵机又忘了关这个开关，最坏也只是
 *     舵机自己的小灯闪一下，不会甩关节。用 move 广播就不是这样了。
 *
 * 关掉：把 SERVO_TX_SELFTEST 改成 0 重新烧一遍。 */
#ifndef SERVO_TX_SELFTEST
 #define SERVO_TX_SELFTEST (1)
#endif
/* 发多久（秒）。每 100 ms 一包，20 秒 = 200 包，足够盯着灯看清楚了。 */
#define SERVO_TX_SELFTEST_SECONDS (20U)

#if SERVO_TX_SELFTEST
static void servo_tx_selftest(void)
{
    uint32_t const packets = SERVO_TX_SELFTEST_SECONDS * 10U;

    APP_PRINT("SERVO自检: 开始往总线连发 %lu 个包（广播 LED 控制，不产生动作），"
              "约 %u 秒。盯着 BusLinker 的灯看。\r\n",
              (unsigned long) packets, (unsigned) SERVO_TX_SELFTEST_SECONDS);

    for (uint32_t i = 0U; i < packets; i++)
    {
        /* 亮灭交替，接了舵机的话它自己的灯也会跟着闪。 */
        (void) servo_led_ctrl(SERVO_BROADCAST_ID, (0U == (i & 1U)));
        tx_thread_sleep(100U * TX_TIMER_TICKS_PER_SECOND / 1000U);

        if (0U == ((i + 1U) % 10U))     /* 每秒报一次 */
        {
            APP_PRINT("SERVO自检: %2lu/%lu 秒  tx=%lu tx_err=%lu rx_bytes=%lu rx_frames=%lu\r\n",
                      (unsigned long) ((i + 1U) / 10U),
                      (unsigned long) SERVO_TX_SELFTEST_SECONDS,
                      (unsigned long) g_servo_tx_packets,
                      (unsigned long) g_servo_tx_errors,
                      (unsigned long) g_servo_rx_bytes,
                      (unsigned long) g_servo_rx_frames);
        }
    }

    APP_PRINT("SERVO自检: 结束。tx=%lu tx_err=%lu —— tx 涨到 %lu 而 tx_err=0 就说明"
              "SCI8 把帧发出去了；灯不闪就是接线/供电的问题，不是固件。\r\n",
              (unsigned long) g_servo_tx_packets, (unsigned long) g_servo_tx_errors,
              (unsigned long) packets);
}
#endif

static void motion_thread_entry(ULONG input)
{
    FSP_PARAMETER_NOT_USED(input);

    /* 总线在这个线程里打开：R_SCI_B_UART_Open 会配中断，放在自己的线程里
     * 出错也只影响舵机。板上还没接舵机硬件，打不开就把命令丢掉，不影响别人。 */
    fsp_err_t const err = servo_bus_init();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("MOTION: 舵机总线打不开 0x%x —— 下发的动作会被丢掉\r\n", err);
    }

#if SERVO_TX_SELFTEST
    if (servo_bus_ready())
    {
        servo_tx_selftest();
    }
#endif

    for (;;)
    {
        motion_command_t cmd;
        if (!take(&cmd))
        {
            continue;
        }

        if (!servo_bus_ready())
        {
            /* 总线没起来就只记账不下发。**不要**在这里重试打开：那会把
             * 每一条命令都变成一次几十毫秒的失败重试。 */
            g_motion_executed++;
            continue;
        }

        switch (cmd.kind)
        {
            case MOTION_KIND_ONE:
            {
                fsp_err_t const one = servo_move_time_write(cmd.ids[0],
                                                            cmd.units[0],
                                                            cmd.time_ms);
                if (FSP_SUCCESS != one)
                {
                    APP_PRINT("MOTION: 关节 %u 下发失败 0x%x\r\n",
                              (unsigned) cmd.ids[0], one);
                }
                break;
            }

            case MOTION_KIND_FRAME:
                execute_frame(&cmd);
                break;

            case MOTION_KIND_READ:
                execute_read(&cmd);
                break;

            default:
                break;
        }
        g_motion_executed++;

        /* 每执行完一条命令就把总线计数器打出来。
         *
         * 这五个数 servo_bus.c 里一直在记，但在这之前**从来没有被打印过** ——
         * 和 mr_transport_dump_stats() 早期那个毛病一样（写好了没人调）。
         * 接上舵机做首次联调时，它们是唯一能分清下面这三种情况的东西：
         *
         *   tx=0                     -> 命令根本没走到总线（排队/解包/总线没开）
         *   tx 涨、rx_bytes=0        -> 只发不收：TX/RX 接反，或者没共地
         *   rx_bytes 涨、rx_frames=0 -> 线对了但组不成帧：波特率不对（8N1/115200）
         *   tx_err 涨                -> 硬件报了帧错误/溢出/校验错
         *
         * 打在这里而不是定期打：一条命令一行，和你敲的每次 servo_cmd.py 一一对应，
         * 不动手时一行都不刷。 */
        APP_PRINT("SERVO: tx=%lu tx_err=%lu rx_bytes=%lu rx_frames=%lu read_timeout=%lu\r\n",
                  (unsigned long) g_servo_tx_packets,
                  (unsigned long) g_servo_tx_errors,
                  (unsigned long) g_servo_rx_bytes,
                  (unsigned long) g_servo_rx_frames,
                  (unsigned long) g_servo_read_timeouts);
    }
}

fsp_err_t motion_start(void)
{
    if (s_started)
    {
        return FSP_SUCCESS;
    }

    if ((TX_SUCCESS != tx_mutex_create(&s_lock, (CHAR *) "motion lock", TX_INHERIT)) ||
        (TX_SUCCESS != tx_semaphore_create(&s_items, (CHAR *) "motion items", 0U)))
    {
        return FSP_ERR_INTERNAL;
    }

    /* 先置位再建线程：线程一起来就可能有人往里排队。 */
    s_started = true;

    UINT const status = tx_thread_create(&s_motion_thread,
                                         (CHAR *) "Servo motion",
                                         motion_thread_entry,
                                         0U,
                                         s_motion_stack,
                                         sizeof(s_motion_stack),
                                         MOTION_THREAD_PRIORITY,
                                         MOTION_THREAD_PRIORITY,
                                         1U,
                                         TX_AUTO_START);
    if (TX_SUCCESS != status)
    {
        s_started = false;
        return FSP_ERR_INTERNAL;
    }
    return FSP_SUCCESS;
}
