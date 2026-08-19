#include "audio_service.h"
#include "es8311_codec.h"
#include "board_selftest.h"
#include "mr_protocol.h"
#include "mr_transport.h"
#include "common_utils.h"
#include "tx_api.h"
#include <string.h>

/* SSIE 跑标准立体声帧，ES8311 是单声道 codec：发的时候把单声道复制进左右两个
 * slot，收的时候按块挑幅度大的那个 slot（slot 顺序取决于物理 LRCK 相位，不能
 * 假定 ADC 永远落在 channel 0 —— 这是原诊断代码里就写明的）。 */
#define AUDIO_SAMPLES_PER_BLOCK (AUDIO_FRAMES_PER_BLOCK * 2U)
#define AUDIO_BYTES_PER_BLOCK   (AUDIO_SAMPLES_PER_BLOCK * sizeof(int16_t))

#define AUDIO_THREAD_STACK_SIZE (4096U)
/* 6 = 高于 USBX(14) 和视频发送(18)，低于 NetX IP(2)。
 * 视频发送用的是 tx_thread_relinquish()，只让给同优先级线程，所以音频必须更高，
 * 否则 20 ms 的节拍会被一帧 MJPEG 的十几个分片挡住。 */
#define AUDIO_THREAD_PRIORITY   (6U)

/* 麦克风上行环：ISR 生产、音频线程消费（单生产者单消费者，不用加锁）。 */
#define MIC_RING_BLOCKS         (8U)
/* 喇叭播放环：控制线程生产、ISR 消费。32 块 = 640 ms 抖动缓冲。 */
#define SPK_RING_BYTES          (32U * AUDIO_MONO_BYTES_PER_BLOCK)
/* 超过这个水位就丢新到的数据：环满说明已经落后了，再灌只会把延迟越堆越大。 */
#define SPK_RING_HIGH_WATER     ((SPK_RING_BYTES * 3U) / 4U)

#define AUDIO_STATUS_LED        BSP_IO_PORT_01_PIN_10

static TX_THREAD s_audio_thread;
static ULONG     s_audio_stack[AUDIO_THREAD_STACK_SIZE / sizeof(ULONG)];
static TX_SEMAPHORE s_mic_ready;

/* DTC 乒乓缓冲。必须落在 0x22000000 主 SRAM —— TCM 是 CPU 私有的，DTC 访问不到。 */
static int16_t s_rx_audio[2][AUDIO_SAMPLES_PER_BLOCK] BSP_ALIGN_VARIABLE(4);
static int16_t s_tx_audio[2][AUDIO_SAMPLES_PER_BLOCK] BSP_ALIGN_VARIABLE(4);

/* 从播放环取一块单声道的中转缓冲。
 *
 * **必须是静态的，不能放在 ISR 的栈上。** bsp_cfg.h 里 BSP_CFG_STACK_MAIN_BYTES
 * 只有 0x400 = 1024 字节，而 ThreadX 的 Cortex-M 端口让中断跑在 MSP 上
 * （线程用 PSP）。一个 320 x int16 = 640 字节的局部数组会吃掉主栈的 62%，
 * 再叠上 FSP 的 ISR 包装层就是随机的 HardFault。
 *
 * 只有音频 ISR 一个使用者，而且 SSI 的 TXI/RXI/INT 三个中断同优先级（IPL 4）
 * 不会互相抢占，所以不需要保护。 */
static int16_t  s_mono_scratch[AUDIO_FRAMES_PER_BLOCK] BSP_ALIGN_VARIABLE(4);

static int16_t  s_mic_ring[MIC_RING_BLOCKS][AUDIO_FRAMES_PER_BLOCK] BSP_ALIGN_VARIABLE(4);
static volatile uint32_t s_mic_head;   /* ISR 写 */
static volatile uint32_t s_mic_tail;   /* 线程写 */

static uint8_t  s_spk_ring[SPK_RING_BYTES] BSP_ALIGN_VARIABLE(4);
static volatile uint32_t s_spk_head;   /* 控制线程写 */
static volatile uint32_t s_spk_tail;   /* ISR 写 */

static volatile bool s_streaming;
static volatile bool s_mic_enabled = true;
static volatile bool s_speaking;
static volatile uint32_t s_rx_active;
static volatile uint32_t s_tx_active;
static volatile int32_t  s_tx_free = 1;
static volatile int32_t  s_tx_prepared = -1;

static volatile uint32_t s_blocks;
static volatile uint32_t s_max_peak;
static volatile uint32_t s_mic_overflow;
static volatile uint32_t s_spk_underrun;
static volatile uint32_t s_spk_dropped;
static uint32_t s_mic_sent;
static uint32_t s_mic_send_failed;
static volatile uint32_t s_i2s_event_counts[4];

/* ---------------------------------------------------------------- 播放环 */

static uint32_t spk_fill(void)
{
    uint32_t const head = s_spk_head;
    uint32_t const tail = s_spk_tail;
    return (head >= tail) ? (head - tail) : (SPK_RING_BYTES - tail + head);
}

void audio_playback_push(void const * p_pcm, uint32_t bytes)
{
    uint8_t const * p_src = (uint8_t const *) p_pcm;
    if ((NULL == p_src) || (0U == bytes))
    {
        return;
    }

    /* 丢新不丢旧：读指针只有 ISR 会动，生产者去动它就不再是无锁的了。
     * 而且环已经满意味着我们落后了，继续灌只会把播放延迟越堆越高。 */
    if ((spk_fill() + bytes) >= SPK_RING_HIGH_WATER)
    {
        s_spk_dropped += bytes;
        return;
    }

    uint32_t head = s_spk_head;
    uint32_t const first = ((head + bytes) > SPK_RING_BYTES) ? (SPK_RING_BYTES - head) : bytes;
    memcpy(&s_spk_ring[head], p_src, first);
    if (first < bytes)
    {
        memcpy(&s_spk_ring[0], &p_src[first], bytes - first);
    }
    head += bytes;
    if (head >= SPK_RING_BYTES)
    {
        head -= SPK_RING_BYTES;
    }
    s_spk_head = head;
}

void audio_playback_flush(void)
{
    /* 让 ISR 追上写指针即可，不用清数据。 */
    s_spk_tail = s_spk_head;
}

/* 在 ISR 里取一块单声道数据；不够就补静音。 */
static void spk_pop_block(int16_t * p_dst_mono)
{
    uint32_t const want = AUDIO_MONO_BYTES_PER_BLOCK;
    if (spk_fill() < want)
    {
        memset(p_dst_mono, 0, want);
        s_spk_underrun++;
        return;
    }

    uint32_t tail = s_spk_tail;
    uint8_t * p_dst = (uint8_t *) p_dst_mono;
    uint32_t const first = ((tail + want) > SPK_RING_BYTES) ? (SPK_RING_BYTES - tail) : want;
    memcpy(p_dst, &s_spk_ring[tail], first);
    if (first < want)
    {
        memcpy(&p_dst[first], &s_spk_ring[0], want - first);
    }
    tail += want;
    if (tail >= SPK_RING_BYTES)
    {
        tail -= SPK_RING_BYTES;
    }
    s_spk_tail = tail;
}

/* ---------------------------------------------------------------- 命令入口 */

void audio_set_volume(uint8_t volume)
{
    (void) es8311_codec_set_dac_volume(volume);
}

void audio_set_mic_enabled(bool enabled)
{
    s_mic_enabled = enabled;
}

void audio_set_speaking(bool speaking)
{
    /* 半双工：模型出话期间不把麦克风数据往上发（板上没有 AEC，发上去就是
     * 把喇叭自己的声音送回给模型）。SSIE 的收发时钟不停，只是不发包。 */
    s_speaking = speaking;
}

/* ---------------------------------------------------------------- SSIE 回调 */

void audio_i2s_callback(i2s_callback_args_t * p_args)
{
    if ((NULL != p_args) && ((uint32_t) p_args->event < 4U))
    {
        s_i2s_event_counts[(uint32_t) p_args->event]++;
    }
    if ((NULL == p_args) || !s_streaming)
    {
        return;
    }

    /* TX_EMPTY 时数据还在发送 FIFO 里。只重装 TX，抢在欠载停掉 BCLK 之前。 */
    if (I2S_EVENT_TX_EMPTY == p_args->event)
    {
        uint32_t next_tx = s_tx_active;
        if (s_tx_prepared >= 0)
        {
            uint32_t const old_tx = s_tx_active;
            next_tx = (uint32_t) s_tx_prepared;
            s_tx_active = next_tx;
            s_tx_prepared = -1;
            s_tx_free = (int32_t) old_tx;
        }
        fsp_err_t const err = g_audio_i2s.p_api->write(g_audio_i2s.p_ctrl,
                                                       s_tx_audio[next_tx],
                                                       AUDIO_BYTES_PER_BLOCK);
        g_es8311_diag[5] = (uint32_t) err;
        if (FSP_SUCCESS != err)
        {
            s_streaming = false;
        }
    }

    /* RX_FULL 表示这一块收满了。先立刻重装 RX，再处理刚收完的那块。 */
    if (I2S_EVENT_RX_FULL == p_args->event)
    {
        uint32_t const completed_rx = s_rx_active;
        s_rx_active ^= 1U;
        fsp_err_t const err = g_audio_i2s.p_api->read(g_audio_i2s.p_ctrl,
                                                      s_rx_audio[s_rx_active],
                                                      AUDIO_BYTES_PER_BLOCK);
        g_es8311_diag[5] = (uint32_t) err;
        if (FSP_SUCCESS != err)
        {
            s_streaming = false;
            return;
        }

        /* 挑出真正带信号的那个 slot，同时算峰值供诊断用。 */
        uint32_t channel_peak[2] = {0U, 0U};
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            for (uint32_t channel = 0U; channel < 2U; channel++)
            {
                int32_t const sample = s_rx_audio[completed_rx][(2U * i) + channel];
                uint32_t const magnitude = (uint32_t) ((sample < 0) ? -sample : sample);
                if (magnitude > channel_peak[channel])
                {
                    channel_peak[channel] = magnitude;
                }
            }
        }
        uint32_t const source_channel = (channel_peak[1] > channel_peak[0]) ? 1U : 0U;
        uint32_t const peak = channel_peak[source_channel];

        /* 单声道抄进麦克风环，交给音频线程发包（NetX 的分配/发送不在 ISR 里做）。 */
        uint32_t const next_head = (s_mic_head + 1U) % MIC_RING_BLOCKS;
        if (next_head != s_mic_tail)
        {
            int16_t * const p_slot = s_mic_ring[s_mic_head];
            for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
            {
                p_slot[i] = s_rx_audio[completed_rx][(2U * i) + source_channel];
            }
            s_mic_head = next_head;
            (void) tx_semaphore_put(&s_mic_ready);
        }
        else
        {
            s_mic_overflow++;
        }

        /* 顺手把下一块 TX 准备好：从播放环取单声道，复制进左右两个 slot。 */
        int32_t const free_index = s_tx_free;
        if (free_index >= 0)
        {
            s_tx_free = -1;
            spk_pop_block(s_mono_scratch);
            int16_t * const p_out = s_tx_audio[(uint32_t) free_index];
            for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
            {
                p_out[2U * i]        = s_mono_scratch[i];
                p_out[(2U * i) + 1U] = s_mono_scratch[i];
            }
            s_tx_prepared = free_index;
        }

        s_blocks++;
        if (peak > s_max_peak)
        {
            s_max_peak = peak;
        }
        g_es8311_diag[6]  = s_blocks;
        g_es8311_diag[12] = s_i2s_event_counts[I2S_EVENT_RX_FULL];
        g_es8311_diag[13] = s_i2s_event_counts[I2S_EVENT_TX_EMPTY];
        g_es8311_diag[14] = s_i2s_event_counts[I2S_EVENT_IDLE];
    }
}

/* ---------------------------------------------------------------- 线程 */

static fsp_err_t audio_bring_up(void)
{
    /* 供给的 ESP-IDF 例子是先开 I2S（连带 MCLK）再给 ES8311 上电命令。这块板是
     * 杜邦线连的，BCLK/LRCK 一跑起来后面的 I2C 就不可靠，所以把那个顺序里真正
     * 要紧的部分精确复现：先准备 I2C，只启 MCLK，配好并读回校验 codec，
     * 最后才启 SSI（BCLK/LRCK）和采样。 */
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_LOW);

    g_es8311_diag[0] = 1U;
    fsp_err_t err = es8311_codec_control_init();
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE1U;
        return err;
    }

    /* P713 = GPT2 的 GTIOC2A，同一个信号内部就是 SSIE 的 AUDIO_CLK。
     * 官方引脚库把这个功能编在 PSEL 0x03，FSP 里的名字叫 IOPORT_PERIPHERAL_GPT1。 */
    err = R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_13,
                          IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                          IOPORT_PERIPHERAL_GPT1);
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE3U;
        return err;
    }

    g_es8311_diag[0] = 2U;
    err = g_audio_clock.p_api->open(g_audio_clock.p_ctrl, g_audio_clock.p_cfg);
    if (FSP_SUCCESS == err)
    {
        err = g_audio_clock.p_api->start(g_audio_clock.p_ctrl);
    }
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE3U;
        return err;
    }
    g_es8311_diag[0] = 3U;
    R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MILLISECONDS);

    /* MCLK 现在应该在跑了。在这里复测一次：ES8311 的 I2C 状态机要靠 MCLK 才转，
     * 上电那一轮自检跑在 GPT 启动之前，扫不到 codec 是正常的、说明不了问题。
     * 这一轮才是判定"codec 到底在不在"的那次。 */
    board_selftest_after_mclk();

    /* MCLK 稳了，BCLK/LRCK 还没起 —— 这是配 codec 唯一可靠的窗口。 */
    g_es8311_diag[0] = 0x10U;
    err = es8311_codec_init_16k_i2s();
    g_es8311_diag[4] = (uint32_t) err;
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE2U;
        return err;
    }
    g_es8311_diag[0] = 0x1FU;

    err = g_audio_i2s.p_api->open(g_audio_i2s.p_ctrl, g_audio_i2s.p_cfg);
    g_es8311_diag[4] = (uint32_t) err;
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    /* Philips I2S：LRCK 翻转到 MSB 之间空一个 BCLK。SSI 停着的时候显式写死，
     * 不要指望复位默认值。 */
    R_SSI0->SSICR_b.DEL = 0U;
    g_es8311_diag[0] = 5U;
    return FSP_SUCCESS;
}

static void audio_thread_entry(ULONG input)
{
    FSP_PARAMETER_NOT_USED(input);

    fsp_err_t err = audio_bring_up();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("AUDIO init failed: 0x%x\r\n", err);
        for (;;)
        {
            /* 快闪 = codec 控制或 I2S 初始化失败。 */
            (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_HIGH);
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND / 10U);
            (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_LOW);
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND / 10U);
        }
    }

    memset(s_tx_audio, 0, sizeof(s_tx_audio));
    s_tx_active = 0U;
    s_rx_active = 0U;
    s_tx_free = 1;
    s_tx_prepared = -1;
    s_streaming = true;

    err = g_audio_i2s.p_api->writeRead(g_audio_i2s.p_ctrl,
                                       s_tx_audio[s_tx_active],
                                       s_rx_audio[s_rx_active],
                                       AUDIO_BYTES_PER_BLOCK);
    g_es8311_diag[5] = (uint32_t) err;
    if (FSP_SUCCESS != err)
    {
        s_streaming = false;
        APP_PRINT("AUDIO first writeRead failed: 0x%x\r\n", err);
    }
    else
    {
        /* BCLK/LRCK 起来之后重启一次 ADC/PGA：LRCK 停着的时候滤波器里攒下的
         * 状态要清掉，否则麦克风一直是死的。 */
        R_BSP_SoftwareDelay(20U, BSP_DELAY_UNITS_MILLISECONDS);
        fsp_err_t const adc_err = es8311_codec_adc_restart_after_clocks();
        g_es8311_diag[4] = (uint32_t) adc_err;
        if (FSP_SUCCESS == adc_err)
        {
            /* 常亮 = codec 配好了而且第一次收发已经起来。 */
            (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_HIGH);
        }
    }

    APP_PRINT("ES8311 ready: 16k/16bit/mono, 20ms blocks -> udp/%u\r\n",
              (unsigned) MR_PORT_AUDIO);

    uint16_t seq = 0U;
    uint32_t report_tick = tx_time_get();

    while (true)
    {
        /* 等一块麦克风数据。40 ms 超时是 20 ms 节拍的两倍：超时回来说明音频
         * 链路停了，正好借这个机会把状态打出去。 */
        UINT const status = tx_semaphore_get(&s_mic_ready,
                                             (ULONG) ((40U * TX_TIMER_TICKS_PER_SECOND) / 1000U) + 1U);
        if (TX_SUCCESS == status)
        {
            uint32_t const tail = s_mic_tail;
            if (tail != s_mic_head)
            {
                int16_t const * const p_block = s_mic_ring[tail];
                if (s_mic_enabled && !s_speaking && mr_transport_link_ready())
                {
                    if (mr_send(MR_CHANNEL_AUDIO, MR_KIND_AUDIO, seq, 0U, 1U,
                                mr_uptime_ms(), p_block, AUDIO_MONO_BYTES_PER_BLOCK))
                    {
                        s_mic_sent++;
                    }
                    else
                    {
                        s_mic_send_failed++;
                    }
                    seq++;
                }
                s_mic_tail = (tail + 1U) % MIC_RING_BLOCKS;
            }
        }

        uint32_t const now = tx_time_get();
        if ((now - report_tick) >= (5U * TX_TIMER_TICKS_PER_SECOND))
        {
            uint32_t const peak = s_max_peak;
            s_max_peak = 0U;
            APP_PRINT("MR audio sent=%lu failed=%lu peak=%lu ovf=%lu under=%lu drop=%lu rx=%lu\r\n",
                      (unsigned long) s_mic_sent,
                      (unsigned long) s_mic_send_failed,
                      (unsigned long) peak,
                      (unsigned long) s_mic_overflow,
                      (unsigned long) s_spk_underrun,
                      (unsigned long) s_spk_dropped,
                      (unsigned long) s_i2s_event_counts[I2S_EVENT_RX_FULL]);
            g_es8311_diag[9] = peak;
            report_tick = now;
        }
    }
}

fsp_err_t audio_service_start(void)
{
    static bool s_started;
    if (s_started)
    {
        return FSP_SUCCESS;
    }

    if (TX_SUCCESS != tx_semaphore_create(&s_mic_ready, (CHAR *) "mic ready", 0U))
    {
        return FSP_ERR_INTERNAL;
    }

    UINT const status = tx_thread_create(&s_audio_thread,
                                         (CHAR *) "ES8311 audio",
                                         audio_thread_entry,
                                         0U,
                                         s_audio_stack,
                                         sizeof(s_audio_stack),
                                         AUDIO_THREAD_PRIORITY,
                                         AUDIO_THREAD_PRIORITY,
                                         1U,
                                         TX_AUTO_START);
    if (TX_SUCCESS != status)
    {
        return FSP_ERR_INTERNAL;
    }
    s_started = true;
    return FSP_SUCCESS;
}
