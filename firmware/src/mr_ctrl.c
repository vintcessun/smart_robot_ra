#include "mr_ctrl.h"
#include "mr_protocol.h"
#include "mr_transport.h"
#include "mr_video.h"
#include "audio_service.h"
#include "attention.h"
#include "ui_thread_entry.h"
#include "faces_gen.h"
#include "motion.h"
#include "common_utils.h"
#include "tx_api.h"
#include "nx_api.h"
#include <string.h>

/* 多久报到一次。上位机的 STALE_S 是 16 秒，5 秒给了三次余量。 */
#define PONG_INTERVAL_TICKS (5U * TX_TIMER_TICKS_PER_SECOND)

/* 控制包不大：CMD_PLAY 一片 1280 B 是最大的一种。 */
#define CTRL_SCRATCH_BYTES  (MR_MAX_PAYLOAD)

static TX_SEMAPHORE s_ctrl_rx_sem;
/* 整包（头 + 载荷）的落地缓冲。放静态而不是栈上：控制线程栈只有 3 KB，
 * 而这个缓冲是 1412 B。只有控制线程一个使用者，不需要加锁。 */
static uint8_t      s_datagram[MR_HEADER_LEN + CTRL_SCRATCH_BYTES];

static uint32_t s_rx_packets;
static uint32_t s_rx_dropped;
static uint32_t s_unknown_cmds;

/* 跑在 NetX IP 线程（优先级 2）上，只做投递，不做任何处理。 */
static VOID mr_ctrl_rx_notify(NX_UDP_SOCKET * p_socket)
{
    FSP_PARAMETER_NOT_USED(p_socket);
    (void) tx_semaphore_put(&s_ctrl_rx_sem);
}

static void send_pong(void)
{
    uint32_t const uptime = mr_uptime_ms();
    uint8_t body[5];
    body[0] = MR_CMD_PONG;
    body[1] = (uint8_t) (uptime & 0xFFU);
    body[2] = (uint8_t) ((uptime >> 8) & 0xFFU);
    body[3] = (uint8_t) ((uptime >> 16) & 0xFFU);
    body[4] = (uint8_t) ((uptime >> 24) & 0xFFU);
    (void) mr_send(MR_CHANNEL_CTRL, MR_KIND_CONTROL, 0U, 0U, 1U, uptime, body, sizeof(body));
}

void mr_ctrl_send_servo_state(uint8_t const * p_body, uint32_t len)
{
    if ((NULL == p_body) || (len < 2U) || (len > MR_MAX_PAYLOAD))
    {
        return;
    }
    /* 板->PC 的事件不带序号语义，seq 恒 0 就行 —— 上位机按 cmd 分发。 */
    (void) mr_send(MR_CHANNEL_CTRL, MR_KIND_CONTROL, 0U, 0U, 1U,
                   mr_uptime_ms(), p_body, len);
}

/* 上位机下发的舵机命令只在这里**解包 + 排队**，一个字节都不往串口写。
 *
 * 串口是独占的：一帧 24 个关节要占住它二十多毫秒，整帧走完还要等 time_ms。
 * 在这个循环里直接写总线，放音、表情、PONG 全跟着卡 —— 和 ESP32 那版
 * media/mod.rs 的注释是同一个理由。执行在 motion.c 的舵机线程里。 */
static void dispatch_servo(uint8_t cmd, uint8_t const * args, uint32_t arg_len)
{
    motion_command_t command;

    switch (cmd)
    {
        /* id(1) + 位置(2 LE) + 时长ms(2 LE) */
        case MR_CMD_SERVO:
            if (5U != arg_len)
            {
                APP_PRINT("MR ctrl: SERVO 参数应当是 5 字节，收到 %lu\r\n",
                          (unsigned long) arg_len);
                return;
            }
            command.kind     = MOTION_KIND_ONE;
            command.count    = 1U;
            command.ids[0]   = args[0];
            command.units[0] = (uint16_t) ((uint16_t) args[1] | ((uint16_t) args[2] << 8));
            command.time_ms  = (uint16_t) ((uint16_t) args[3] | ((uint16_t) args[4] << 8));
            break;

        /* 时长(2 LE) + 关节数(1) + N*(id(1) + 位置(2 LE))
         *
         * id **显式带着**，不是"下标 + 1"：那台机器人的关节 id 是 11/12/.../51
         * 那一套，既不连续也不从 1 开始。按下标推会把位置发给完全不相干的关节，
         * 而且两边都不会报错。 */
        case MR_CMD_SERVO_FRAME:
        {
            if (arg_len < 3U)
            {
                APP_PRINT("MR ctrl: SERVO_FRAME 至少要 3 字节头，收到 %lu\r\n",
                          (unsigned long) arg_len);
                return;
            }
            uint32_t const count = args[2];
            if (count > MOTION_MAX_JOINTS)
            {
                APP_PRINT("MR ctrl: 一帧 %lu 个关节，超过 %u 个，丢掉\r\n",
                          (unsigned long) count, (unsigned) MOTION_MAX_JOINTS);
                return;
            }
            if ((arg_len - 3U) != (count * 3U))
            {
                APP_PRINT("MR ctrl: SERVO_FRAME 说有 %lu 个关节，但后面只有 %lu 字节\r\n",
                          (unsigned long) count, (unsigned long) (arg_len - 3U));
                return;
            }
            command.kind    = MOTION_KIND_FRAME;
            command.time_ms = (uint16_t) ((uint16_t) args[0] | ((uint16_t) args[1] << 8));
            command.count   = (uint8_t) count;
            for (uint32_t i = 0U; i < count; i++)
            {
                uint8_t const * const p = &args[3U + (i * 3U)];
                command.ids[i]   = p[0];
                command.units[i] = (uint16_t) ((uint16_t) p[1] | ((uint16_t) p[2] << 8));
            }
            break;
        }

        /* 个数(1) + N*id(1) */
        case MR_CMD_SERVO_READ:
        {
            if (arg_len < 1U)
            {
                APP_PRINT("MR ctrl: SERVO_READ 没带个数\r\n");
                return;
            }
            uint32_t const count = args[0];
            if ((count > MOTION_MAX_JOINTS) || ((arg_len - 1U) != count))
            {
                APP_PRINT("MR ctrl: SERVO_READ 的个数和 id 数对不上，收到 %lu 字节\r\n",
                          (unsigned long) arg_len);
                return;
            }
            command.kind    = MOTION_KIND_READ;
            command.time_ms = 0U;
            command.count   = (uint8_t) count;
            for (uint32_t i = 0U; i < count; i++)
            {
                command.ids[i] = args[1U + i];
            }
            break;
        }

        default:
            return;
    }

    if (!motion_try_send(&command))
    {
        APP_PRINT("MR ctrl: 舵机队列满了，丢掉这一条（上位机发得比舵机走得快）\r\n");
    }
}

static void dispatch(uint8_t const * p_payload, uint32_t len)
{
    if (0U == len)
    {
        return;
    }

    uint8_t const cmd = p_payload[0];
    uint8_t const * const args = &p_payload[1];
    uint32_t const arg_len = len - 1U;

    switch (cmd)
    {
        case MR_CMD_PING:
            send_pong();
            break;

        case MR_CMD_PLAY:
            audio_playback_push_from_network(args, arg_len);
            break;

        case MR_CMD_STOP:
            audio_playback_flush();
            break;

        case MR_CMD_VOLUME:
            if (arg_len >= 1U)
            {
                audio_set_volume(args[0]);
            }
            break;

        case MR_CMD_VIDEO_ENABLE:
            mr_video_set_enabled((arg_len >= 1U) ? (0U != args[0]) : true);
            break;

        case MR_CMD_MIC_ENABLE:
            audio_set_mic_enabled((arg_len >= 1U) ? (0U != args[0]) : true);
            break;

        case MR_CMD_VIDEO_DIVIDER:
            if (arg_len >= 1U)
            {
                mr_video_set_divider(args[0]);
            }
            break;

        /* 说话状态同时给两个人看：音频那边拿它做回声抑制，屏幕那边拿它把游戏
         * 暂停下来、整屏换成机器人的表情（见 games.h 的 ctx_gate）。 */
        case MR_CMD_SPEAKING:
        {
            bool const speaking = (arg_len >= 1U) && (0U != args[0]);
            audio_set_speaking(speaking);
            attention_set_speaking(speaking);
            break;
        }

        /* 表情：只登记下标，绘制在 UI 线程里做（LCD 只能有一个使用者，见
         * game_port_ra8p1.c 顶上那段）。下标越界就当没收到，不回错误 ——
         * 上位机的下行是单向的，回错误它也不看。
         *
         * 注意表情**只在模型说话的时候满屏显示**（ctx_gate）。不说话的时候屏幕
         * 上是游戏菜单/游戏，这条命令只是把下标记下来，等下一句话开口时用。 */
        case MR_CMD_FACE:
            if (arg_len >= 1U)
            {
                if (args[0] < FACE_COUNT)
                {
                    attention_set_face(args[0]);
                }
                else
                {
                    APP_PRINT("MR ctrl: FACE %u 越界（一共 %u 个）\r\n",
                              (unsigned) args[0], (unsigned) FACE_COUNT);
                }
            }
            break;

        /* 开小游戏。0..3 是四个游戏，0xFF(MR_GAME_MENU) 是回菜单。
         * 正在玩别的游戏时它会先退出去，再开这一个 —— 那条路在 games.c。 */
        case MR_CMD_GAME:
            if (arg_len >= 1U)
            {
                attention_request_game(args[0]);
                APP_PRINT("MR ctrl: GAME %u\r\n", (unsigned) args[0]);
            }
            break;

        case MR_CMD_SERVO:
        case MR_CMD_SERVO_FRAME:
        case MR_CMD_SERVO_READ:
            dispatch_servo(cmd, args, arg_len);
            break;

        default:
            s_unknown_cmds++;
            APP_PRINT("MR ctrl: 未知命令 0x%02x len=%lu\r\n",
                      (unsigned) cmd, (unsigned long) arg_len);
            break;
    }
}

static void drain_socket(void)
{
    NX_PACKET * p_packet = NX_NULL;
    while (NX_SUCCESS == mr_ctrl_receive(&p_packet, NX_NO_WAIT))
    {
        ULONG length = 0U;
        ULONG copied = 0U;
        if ((NX_SUCCESS == nx_packet_length_get(p_packet, &length)) &&
            (length >= MR_HEADER_LEN) &&
            (length <= (MR_HEADER_LEN + CTRL_SCRATCH_BYTES)))
        {
            /* 包可能是链式的，一定要用 nx_packet_data_retrieve 而不是直接读
             * prepend_ptr —— 1280 B 的 CMD_PLAY 分片在 1536 B 的池里虽然放得下，
             * 但不要把这个假设编进代码。 */
            if (NX_SUCCESS == nx_packet_data_retrieve(p_packet, s_datagram, &copied))
            {
                mr_header_t const * p_header = (mr_header_t const *) s_datagram;
                bool const valid = (MR_MAGIC_0 == p_header->magic[0]) &&
                                   (MR_MAGIC_1 == p_header->magic[1]) &&
                                   (MR_VERSION == p_header->version) &&
                                   (MR_KIND_CONTROL == p_header->kind) &&
                                   (p_header->frags >= 1U) &&
                                   (p_header->frag < p_header->frags);
                if (valid && (copied >= MR_HEADER_LEN))
                {
                    s_rx_packets++;
                    dispatch(&s_datagram[MR_HEADER_LEN], (uint32_t) copied - MR_HEADER_LEN);
                }
                else
                {
                    /* 端口上混进别的流量是常态，安静丢掉即可。 */
                    s_rx_dropped++;
                }
            }
        }
        else
        {
            s_rx_dropped++;
        }
        nx_packet_release(p_packet);
        p_packet = NX_NULL;
    }
}

void mr_ctrl_run(void)
{
    if (TX_SUCCESS != tx_semaphore_create(&s_ctrl_rx_sem, (CHAR *) "MR ctrl rx", 0U))
    {
        APP_PRINT("MR ctrl: 信号量创建失败\r\n");
        return;
    }
    if (NX_SUCCESS != mr_ctrl_set_receive_notify(mr_ctrl_rx_notify))
    {
        APP_PRINT("MR ctrl: receive_notify 挂接失败\r\n");
        return;
    }

    APP_PRINT("MR ctrl: 监听 udp/%u，每 5 秒发一次 PONG\r\n", (unsigned) MR_PORT_CTRL);

    uint32_t last_pong = tx_time_get();
    uint32_t last_report = last_pong;
    /* 上电先报一次到，不用等满 5 秒。 */
    send_pong();

    while (true)
    {
        /* 等收包信号，最多等 1 秒 —— 超时回来是为了把 5 秒的 PONG 定时跑准，
         * 而不是死等收包（那样没有包就永远不报到）。 */
        (void) tx_semaphore_get(&s_ctrl_rx_sem, TX_TIMER_TICKS_PER_SECOND);
        drain_socket();

        uint32_t const now = tx_time_get();
        if ((now - last_pong) >= PONG_INTERVAL_TICKS)
        {
            send_pong();
            last_pong = now;
        }
        if ((now - last_report) >= (30U * TX_TIMER_TICKS_PER_SECOND))
        {
            APP_PRINT("MR ctrl: rx=%lu dropped=%lu unknown=%lu\r\n",
                      (unsigned long) s_rx_packets,
                      (unsigned long) s_rx_dropped,
                      (unsigned long) s_unknown_cmds);
            /* 这条一定要在控制线程里打：原来只有视频在发的时候才打，而
             * 视频要先听到上位机 —— 网络不通的时候恰恰一次都执行不到。 */
            mr_transport_dump_stats();
            /* UI 线程的栈用到哪儿了。华容道那个 IDA* 最深递归 32 层，是全工程最
             * 吃栈的一条路，而 ThreadX 默认不查溢出 —— 溢出的表现是莫名其妙的
             * HardFault。这个数打在这里而不是 UI 线程里，是因为 UI 线程一进
             * games_run() 就再也不回来了，没有地方定期打。 */
            APP_PRINT("UI stack: 最高用过 %lu / %u 字节\r\n",
                      (unsigned long) ui_thread_stack_high_water(),
                      (unsigned) UI_THREAD_STACK_BYTES);
            last_report = now;
        }
    }
}

/* ------------------------------------------------------------------ 线程 */

#define MR_CTRL_THREAD_STACK_SIZE (3072U)
/* 10 = 低于 NetX IP(2) 和音频(6)，高于 USBX(14) 和视频发送(18)。
 * 控制包很短，处理完立刻回去等，不会抢别人。 */
#define MR_CTRL_THREAD_PRIORITY   (10U)

static TX_THREAD s_ctrl_thread;
static ULONG     s_ctrl_stack[MR_CTRL_THREAD_STACK_SIZE / sizeof(ULONG)];

static void mr_ctrl_thread_entry(ULONG input)
{
    FSP_PARAMETER_NOT_USED(input);
    mr_ctrl_run();
}

fsp_err_t mr_ctrl_start(void)
{
    static bool s_started;
    if (s_started)
    {
        return FSP_SUCCESS;
    }

    UINT const status = tx_thread_create(&s_ctrl_thread,
                                         (CHAR *) "MR control",
                                         mr_ctrl_thread_entry,
                                         0U,
                                         s_ctrl_stack,
                                         sizeof(s_ctrl_stack),
                                         MR_CTRL_THREAD_PRIORITY,
                                         MR_CTRL_THREAD_PRIORITY,
                                         1U,
                                         TX_AUTO_START);
    if (TX_SUCCESS != status)
    {
        return FSP_ERR_INTERNAL;
    }
    s_started = true;
    return FSP_SUCCESS;
}
