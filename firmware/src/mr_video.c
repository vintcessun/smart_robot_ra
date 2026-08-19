#include "mr_video.h"
#include "mr_protocol.h"
#include "mr_transport.h"
#include "mjpeg_usb_bridge.h"
#include "common_utils.h"

/* 视频分片长度，取协议上限。曾经降到 1024 做过对照实验（当时怀疑是 MTU 问题），
 * 结论是分片大小和那次故障无关 —— 真正的原因是 JDBG 那个 USB 口带不动摄像头，
 * 整块板掉电。所以这里恢复成 1400，包少一些、开销小一些。 */
#define VIDEO_FRAGMENT_BYTES (MR_MAX_PAYLOAD)
#include "tx_api.h"

/* 上位机默认让板子每 5 帧发 1 帧（camera_mr.py 每 30 秒重发一次 CMD_VIDEO_DIVIDER，
 * 因为板子重启会回到满速而且不会告诉它）。这里的初值取 1 = 不降速，等上位机来设。 */
static volatile uint8_t s_divider = 1U;
static volatile bool    s_enabled = true;

/* 发送循环的运行计数，供 J-Link 直读排查用。
 * g_video_loops 每转一圈加一，g_video_claim_fail 记录 mjpeg_bridge_claim() 失败次数
 * —— 两者一起就能区分"线程卡死了"和"线程在转但摄像头不出帧"。 */
volatile uint32_t g_video_loops;
volatile uint32_t g_video_claim_fail;
volatile uint32_t g_video_sent;
volatile uint32_t g_video_failed;
volatile uint32_t g_video_skipped;
volatile uint32_t g_video_oversize;

void mr_video_set_enabled(bool enabled)
{
    s_enabled = enabled;
}

void mr_video_set_divider(uint8_t divider)
{
    s_divider = (0U == divider) ? 1U : divider;
}

void mr_video_sender_run(void)
{
    uint16_t seq = 0U;
    /* 这些计数器都是文件作用域的（见文件开头），不是局部变量 —— 这样出问题时
     * 可以用 J-Link 直接从内存里读。RTT 在多线程刷屏时会丢行、缓冲还会绕回去
     * 混进上一次运行的内容，不能当唯一的仪器用。 */
    g_video_loops = 0U;
    g_video_claim_fail = 0U;
    g_video_sent = 0U;
    g_video_failed = 0U;
    g_video_skipped = 0U;
    g_video_oversize = 0U;
    uint32_t frame_counter = 0U;
#define sent_frames     g_video_sent
#define failed_frames   g_video_failed
#define skipped_frames  g_video_skipped
#define oversize_frames g_video_oversize
    uint32_t report_tick = tx_time_get();

    while (true)
    {
        if (!mr_transport_link_ready())
        {
            tx_thread_sleep(10U);
            continue;
        }

        uint8_t const * frame = NULL;
        uint32_t frame_size = 0U;
        uint32_t frame_id = 0U;
        uint32_t timestamp_ms = 0U;
        g_video_loops++;
        if (!mjpeg_bridge_claim(&frame, &frame_size, &frame_id, &timestamp_ms))
        {
            g_video_claim_fail++;
            tx_thread_sleep(1U);
            continue;
        }

        /* 降速和关闭都要在 claim/release 之间做，否则乒乓缓冲会一直占着不放。 */
        frame_counter++;
        bool const skip = (!s_enabled) || (0U != (frame_counter % s_divider));

        uint32_t const total_frags = (frame_size + VIDEO_FRAGMENT_BYTES - 1U) / VIDEO_FRAGMENT_BYTES;
        if (!skip && ((0U == total_frags) || (total_frags > 255U)))
        {
            /* frags 是 u8。320x240 的 MJPEG 实测 8~25 KB（6~18 片），触发不了；
             * 真触发了说明分辨率或画质被调过，宁可丢一帧也不要发出对面解不开的包。 */
            oversize_frames++;
            mjpeg_bridge_release();
            continue;
        }

        bool frame_ok = true;
        if (!skip)
        {
            for (uint32_t frag = 0U; frag < total_frags; frag++)
            {
                uint32_t const offset = frag * VIDEO_FRAGMENT_BYTES;
                uint32_t const remaining = frame_size - offset;
                uint32_t const chunk = (remaining > VIDEO_FRAGMENT_BYTES) ? VIDEO_FRAGMENT_BYTES : remaining;
                if (!mr_send(MR_CHANNEL_VIDEO, MR_KIND_VIDEO, seq,
                             (uint8_t) frag, (uint8_t) total_frags,
                             timestamp_ms, &frame[offset], chunk))
                {
                    frame_ok = false;
                    break;
                }
                /* 让同优先级的线程插进来。注意 relinquish 只让给同优先级，
                 * 音频线程之所以能按时跑是因为它优先级更高。 */
                tx_thread_relinquish();
            }
            seq++;
        }
        mjpeg_bridge_release();

        if (skip)
        {
            skipped_frames++;
        }
        else if (frame_ok)
        {
            sent_frames++;
        }
        else
        {
            failed_frames++;
        }

        uint32_t report_now = tx_time_get();
        if ((report_now - report_tick) >= TX_TIMER_TICKS_PER_SECOND)
        {
            APP_PRINT("MR video sent=%lu failed=%lu skipped=%lu oversize=%lu bridge_drop=%lu div=%u\r\n",
                      (unsigned long) sent_frames,
                      (unsigned long) failed_frames,
                      (unsigned long) skipped_frames,
                      (unsigned long) oversize_frames,
                      (unsigned long) mjpeg_bridge_transport_drops(),
                      (unsigned) s_divider);
            mr_transport_dump_stats();
            report_tick = report_now;
        }
    }
}
