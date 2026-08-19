#include "mr_ctrl.h"
#include "mr_protocol.h"
#include "mr_transport.h"
#include "mr_video.h"
#include "audio_service.h"
#include "app_face_ui.h"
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

        case MR_CMD_SPEAKING:
            audio_set_speaking((arg_len >= 1U) && (0U != args[0]));
            break;

        /* 表情：只登记下标，绘制在 UI 线程里做（LCD 只能有一个使用者，
         * 见 app_face_ui.h）。下标越界就当没收到，不回错误 —— 上位机的下行
         * 是单向的，回错误它也不看。 */
        case MR_CMD_FACE:
            if (arg_len >= 1U)
            {
                if (!ui_face_set(args[0]))
                {
                    APP_PRINT("MR ctrl: FACE %u 越界（一共 %u 个）\r\n",
                              (unsigned) args[0], (unsigned) FACE_COUNT);
                }
            }
            break;

        case MR_CMD_GAME:
            APP_PRINT("MR ctrl: GAME %u (本版不渲染)\r\n", (unsigned) ((arg_len >= 1U) ? args[0] : 0U));
            break;

        case MR_CMD_SERVO:
        case MR_CMD_SERVO_FRAME:
        case MR_CMD_SERVO_READ:
            APP_PRINT("MR ctrl: SERVO cmd=0x%02x len=%lu (板上无舵机)\r\n",
                      (unsigned) cmd, (unsigned long) arg_len);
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
