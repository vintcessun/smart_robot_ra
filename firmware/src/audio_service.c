#include "audio_service.h"
#include "es8311_codec.h"
#include "congrats_pcm.h"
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

/* 板子自己循环播放内置的提示音（16k/16bit/mono，见 congrats_pcm.c）。
 * 上位机一旦下发 CMD_PLAY，这个会自动让开 2 秒，免得两路音频叠在一起。 */
#ifndef AUDIO_CONGRATS_LOOP
 #define AUDIO_CONGRATS_LOOP (1)
#endif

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

/* 提示音的解码状态。只有 SSIE 的 ISR 用它，不需要保护。 */
static congrats_state_t s_congrats_state;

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
/* 最近一次收到网络 CMD_PLAY 的 tick，内置提示音靠它让路。 */
static volatile uint32_t s_last_net_play_tick;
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

void audio_playback_push_from_network(void const * p_pcm, uint32_t bytes)
{
    s_last_net_play_tick = (uint32_t) tx_time_get();
    audio_playback_push(p_pcm, bytes);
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

/* 诊断开关：把 TX 换成本地生成的 440 Hz 方波，绕开播放环、ADPCM 解码和网络。
 *
 * 用来把「喇叭放出来是杂音」这件事二分：
 *   · 方波也是杂音  -> SSIE 和 ES8311 之间的 I2S 格式/位对齐不对，跟数据无关；
 *   · 方波是干净的哔声 -> 问题在我们的数据通路（播放环 / ADPCM / 网络重采样）。
 * 波形照抄参考实现 tmp/es8311_startup_fix/audio_service.c 的 audio_fill_melody()：
 * 方波、±8000，注释里写明"故意用方波，让哔声盖过板子的底噪"。 */
#ifndef AUDIO_TX_TEST_TONE
 #define AUDIO_TX_TEST_TONE (0)
#endif

#if AUDIO_TX_TEST_TONE
static uint32_t s_test_phase_q16;

/* 直流模式：由外部（音频线程）设定，用来认出哪根引脚才是 MCU 的 I2S 数据输出。
 * 0 = 正常 440 Hz 方波；1 = 恒送 0x0000；2 = 恒送 0xFFFF(-1)。
 * 数据线上的比特跟着走，所以送全 0 时发送脚必然恒低、送全 1 时必然恒高；
 * 而由 codec 驱动的那根接收脚不会跟着我们变。 */
static volatile uint32_t s_test_dc_mode;
/* 测试音的门控计数，单位是块（每块 20 ms）。 */
static uint32_t s_test_gate_blocks;

static void audio_fill_test_tone(int16_t * p_dst_mono)
{
    uint32_t const mode = s_test_dc_mode;
    if (0U != mode)
    {
        int16_t const dc = (1U == mode) ? (int16_t) 0x0000 : (int16_t) 0xFFFF;
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            p_dst_mono[i] = dc;
        }
        return;
    }
    /* 门控：响 25 块（0.5 s）、静音 25 块（0.5 s），循环。
     *
     * 这是给耳朵用的判据。喇叭现在放出来是"沙沙的杂音"，需要区分两种情况：
     *   · 噪声跟着 0.5 秒一断一续 -> 我们的数据确实进了 DAC，只是被解错了
     *     （I2S 格式/对齐问题），因为静音那半秒 DAC 收到的是真正的 0；
     *   · 噪声连续不变            -> 数据压根没到 DAC，噪声另有来源。
     * 数字静音送的是 0x0000，格式对不对都会让 DAC 输出直流零，必然安静。 */
    s_test_gate_blocks++;
    if (0U != ((s_test_gate_blocks / 25U) & 1U))
    {
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            p_dst_mono[i] = 0;
        }
        return;
    }

    for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
    {
        p_dst_mono[i]      = (0U == (s_test_phase_q16 & 0x8000U)) ? 8000 : -8000;
        /* 实际 LRCK 是 15944 Hz（GPTCLK 300M/49 = 6.122M MCLK，再 /384），不是 16000。
         * 差 0.35%，对听感无所谓，这里按实际值算相位增量。 */
        s_test_phase_q16  += (440U * 65536U) / 15944U;
    }
}
#endif

/* 在 ISR 里取一块单声道数据；不够就补静音。 */
static void spk_pop_block(int16_t * p_dst_mono)
{
    uint32_t const want = AUDIO_MONO_BYTES_PER_BLOCK;
#if AUDIO_TX_TEST_TONE
    audio_fill_test_tone(p_dst_mono);
    return;
#endif
    if (spk_fill() < want)
    {
#if AUDIO_CONGRATS_LOOP
        /* 环空了就地解一块内置提示音。
         *
         * **为什么放在消费端（ISR）而不是音频线程里补环**：早先的版本在音频线程
         * （优先级 6）里往环里灌，实测把以太网的视频发送整条打死 —— 视频线程
         * 优先级 18，抢不过；而 FSP 的 NetX 以太网驱动用一个信号量限 TX 深度，
         * 取不到就等 1 秒再丢包，**并且不把错误返回给上层**
         * （rm_netxduo_ether.c 里 NX_TX_QUEUE_DEPTH 那段），所以应用层看到的
         * failed 一直是 0，实际一个包都没出去。
         *
         * 放在这里就没有这个问题：解一块 320 采样的 ADPCM 只要几微秒，而且
         * 本来就是在需要数据的那一刻做，既不抢线程也不会积压。
         *
         * 网络下来的 CMD_PLAY 优先：最近 2 秒收到过就让开，放静音等它。 */
        if ((tx_time_get() - s_last_net_play_tick) > (2U * TX_TIMER_TICKS_PER_SECOND))
        {
            (void) congrats_decode(&s_congrats_state, p_dst_mono, AUDIO_FRAMES_PER_BLOCK);
            return;
        }
        congrats_reset(&s_congrats_state);
#endif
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
#if AUDIO_TX_TEST_TONE
        /* 参考实现 tmp/es8311_startup_fix/audio_service.c 里 AUDIO_MELODY_ENABLE
         * 那条分支的写法，一字不改地照搬：严格两块交替，**先把下一块 DTC 装好、
         * 再去填刚发完的那块**，RX 完全不参与放音时序。
         *
         * 这是那份代码里唯一被真机验证过喇叭出声的路径；我原来抄的是它的 #else
         * 分支（在 RX_FULL 里准备 TX），那条从来没验证过放音。 */
        uint32_t const old_tx  = s_tx_active;
        uint32_t const tone_tx = old_tx ^ 1U;
        s_tx_active = tone_tx;
        fsp_err_t const tone_err = g_audio_i2s.p_api->write(g_audio_i2s.p_ctrl,
                                                            s_tx_audio[tone_tx],
                                                            AUDIO_BYTES_PER_BLOCK);
        g_es8311_diag[5] = (uint32_t) tone_err;
        if (FSP_SUCCESS == tone_err)
        {
            audio_fill_test_tone(s_mono_scratch);
            int16_t * const p_out = s_tx_audio[old_tx];
            for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
            {
                p_out[2U * i]        = s_mono_scratch[i];
                p_out[(2U * i) + 1U] = s_mono_scratch[i];
            }
        }
        else
        {
            s_streaming = false;
        }
        return;
#else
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
#endif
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
    /* 顺序：先在**没有任何音频时钟**的窗口把 codec 配完，再起 MCLK，最后起
     * BCLK/LRCK。
     *
     * 这和参考代码（tmp/es8311_startup_fix/audio_service.c）是反的 —— 那边照搬
     * ESP-IDF 例子，先起 MCLK 再配 codec。在这块板的接法上不行，实测数据：
     *
     *   MCLK 停着时，位翻转扫描  -> 0x18 有 ACK
     *   MCLK 跑起来后再扫       -> 112 个地址一个都没有
     *
     * 原因看接线就明白：U7 排针上 MCK 是第 3 脚、SCL 是第 2 脚，两根杜邦线并排，
     * 6.12 MHz 的方波直接把 I2C 串扰死。参考工程那套线大概没这个问题，但这里有。
     *
     * codec 的寄存器口本来就不需要 MCLK —— ES8311 的 CCLK/CDATA 是独立的，
     * 所以把配置挪到时钟之前既安全又干净。 */
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_LOW);

    g_es8311_diag[0] = 1U;
    fsp_err_t err = es8311_codec_control_init();
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE1U;
        return err;
    }

    g_es8311_diag[0] = 0x10U;
    for (uint32_t attempt = 0U; attempt < 6U; attempt++)
    {
        err = es8311_codec_init_16k_i2s();
        g_es8311_diag[4] = (uint32_t) err;
        if (FSP_SUCCESS == err)
        {
            if (attempt > 0U)
            {
                APP_PRINT("ES8311: 第 %lu 次尝试才配置成功（首次是 IIC2 的 BBSY 残留）\r\n",
                          (unsigned long) (attempt + 1U));
            }
            break;
        }
        APP_PRINT("ES8311: 第 %lu 次配置失败 0x%x，复位总线后重试\r\n",
                  (unsigned long) (attempt + 1U), err);
        R_BSP_SoftwareDelay(20U, BSP_DELAY_UNITS_MILLISECONDS);
    }
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[0] = 0xE2U;
        return err;
    }
    g_es8311_diag[0] = 0x1FU;

    /* codec 配好了，现在才起 MCLK。
     * P713 = GPT2 的 GTIOC2A，同一个信号在片内就是 SSIE 的 AUDIO_CLK。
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

    /* 在 SSI 启动**之前**把 codec 寄存器读回来。
     *
     * 放在这里而不是放音开始之后：BCLK/LRCK 一跑起来这块板的 I2C 读就不可靠
     * （参考实现的注释里写死了这一条，实测在流跑起来之后 16 个寄存器里 15 个
     * 读失败）。此刻只有 MCLK 在动，读得回来。 */
    {
        static uint8_t const snapshot_regs[16] = {
            0x00U, 0x01U, 0x02U, 0x09U, 0x0AU, 0x0DU, 0x0EU, 0x12U,
            0x13U, 0x14U, 0x15U, 0x16U, 0x17U, 0x1BU, 0x44U, 0xFCU,
        };
        (void) es8311_codec_post_clock_enable();
        APP_PRINT("[ES8311 寄存器回读 / SSI 启动前]\r\n");
        for (uint32_t i = 0U; i < 16U; i += 4U)
        {
            APP_PRINT("  ");
            for (uint32_t j = i; j < (i + 4U); j++)
            {
                uint32_t const entry = g_es8311_reg_snapshot[j];
                APP_PRINT("R%02X=%02X%s  ", (unsigned) snapshot_regs[j],
                          (unsigned) (entry & 0xFFU),
                          (0U == ((entry >> 16U) & 0xFFU)) ? "" : "(读失败)");
            }
            APP_PRINT("\r\n");
        }
    }

    memset(s_tx_audio, 0, sizeof(s_tx_audio));
    s_tx_active = 0U;
    s_rx_active = 0U;
    s_tx_free = 1;
    s_tx_prepared = -1;
    s_streaming = true;

#if AUDIO_TX_TEST_TONE
    /* 只发不收，照参考实现 AUDIO_MELODY_ENABLE 那条"喇叭验证"路径。
     * 那份代码里只有这条被真机验证过能出声；全双工的 writeRead 那条没有。
     * 先把第一块填成方波，否则头一块发出去的是 memset 的静音。 */
    audio_fill_test_tone(s_mono_scratch);
    for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
    {
        s_tx_audio[0][2U * i]        = s_mono_scratch[i];
        s_tx_audio[0][(2U * i) + 1U] = s_mono_scratch[i];
        s_tx_audio[1][2U * i]        = s_mono_scratch[i];
        s_tx_audio[1][(2U * i) + 1U] = s_mono_scratch[i];
    }
    err = g_audio_i2s.p_api->write(g_audio_i2s.p_ctrl,
                                   s_tx_audio[s_tx_active],
                                   AUDIO_BYTES_PER_BLOCK);
#else
    err = g_audio_i2s.p_api->writeRead(g_audio_i2s.p_ctrl,
                                       s_tx_audio[s_tx_active],
                                       s_rx_audio[s_rx_active],
                                       AUDIO_BYTES_PER_BLOCK);
#endif
    g_es8311_diag[5] = (uint32_t) err;
    if (FSP_SUCCESS != err)
    {
        s_streaming = false;
        APP_PRINT("AUDIO first writeRead failed: 0x%x\r\n", err);
    }
    else
    {
        /* BCLK/LRCK 起来之后重启一次 ADC/PGA：LRCK 停着的时候滤波器里攒下的
         * 状态要清掉，否则麦克风一直是死的（实测就是这样：数据在流、
         * 每包 640 字节一个不少，但幅度恒为 ±1 的抖动）。
         *
         * 麻烦在于这几条写必须在 LRCK 已经跑起来之后做，而那时 MCLK 也在跑 ——
         * 这块板上 MCK 和 SCL 是并排的杜邦线，6.12 MHz 一开 I2C 就 NAK
         * （实测 reg 0x0E 那条写返回 0x12 ABORTED，三次重试全挂）。
         *
         * 所以：把 MCLK 停 20 ms，趁 I2C 干净的窗口把 ADC 重启写完，再恢复。
         * SSI 的 BCLK/LRCK 都是从 AUDIO_CLK 分频来的，停 MCLK 期间收发暂停，
         * 恢复后 DTC 自己接着走 —— 开机时抖这么一下没有影响。 */
        R_BSP_SoftwareDelay(20U, BSP_DELAY_UNITS_MILLISECONDS);

        (void) g_audio_clock.p_api->stop(g_audio_clock.p_ctrl);
        R_BSP_SoftwareDelay(2U, BSP_DELAY_UNITS_MILLISECONDS);

        fsp_err_t const adc_err = es8311_codec_adc_restart_after_clocks();
        g_es8311_diag[4] = (uint32_t) adc_err;

        R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MILLISECONDS);
        (void) g_audio_clock.p_api->start(g_audio_clock.p_ctrl);

        if (FSP_SUCCESS == adc_err)
        {
            /* 常亮 = codec 配好了而且第一次收发已经起来。 */
            (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_HIGH);
        }
        else
        {
            APP_PRINT("ES8311: ADC 重启失败 0x%x —— 麦克风可能没有信号\r\n", adc_err);
        }
    }

    /* BCLK/LRCK 起来之后把 codec 的关键寄存器读回来。
     *
     * 这一步在移植时被漏掉了：参考实现里有 es8311_codec_post_clock_enable()，
     * 我们从来没调用过。而我们又（有意地）去掉了初始化时的读回校验
     * （repeated-start 偶发 abort 会挡住全部寄存器写），于是写进去的配置到底
     * 有没有生效**一直没人验证过** —— 现在喇叭不响、codec 的数据输出脚
     * P406 恒高，正需要这份快照来判定是"没写进去"还是"写进去了但不工作"。 */
    {
        static uint8_t const snapshot_regs[16] = {
            0x00U, 0x01U, 0x02U, 0x09U, 0x0AU, 0x0DU, 0x0EU, 0x12U,
            0x13U, 0x14U, 0x15U, 0x16U, 0x17U, 0x1BU, 0x44U, 0xFCU,
        };
        (void) es8311_codec_post_clock_enable();
        APP_PRINT("[ES8311 寄存器回读]\r\n");
        for (uint32_t i = 0U; i < 16U; i += 4U)
        {
            APP_PRINT("  ");
            for (uint32_t j = i; j < (i + 4U); j++)
            {
                uint32_t const entry = g_es8311_reg_snapshot[j];
                APP_PRINT("R%02X=%02X%s  ", (unsigned) snapshot_regs[j],
                          (unsigned) (entry & 0xFFU),
                          (0U == ((entry >> 16U) & 0xFFU)) ? "" : "(读失败)");
            }
            APP_PRINT("\r\n");
        }
    }

    APP_PRINT("ES8311 ready: 16k/16bit/mono, 20ms blocks -> udp/%u\r\n",
              (unsigned) MR_PORT_AUDIO);

    /* I2S 四根线的实际电平采样。
     *
     * 为什么需要它：驱动层的计数全是干净的（TX_EMPTY 和 RX_FULL 一样多、
     * IDLE=0、write 返回成功），但喇叭不出声、麦克风一直顶满量程。软件这一侧
     * 已经和验证过的参考实现逐字段对完了，剩下唯一没验证过的假设就是
     * 「这四根线真的接在这四个引脚上、而且真的在动」。
     *
     * R_IOPORT_PinRead 读的是 PIDR，引脚在外设模式下照样能读，所以这个采样
     * 不打断 SSI。判读：
     *   · BCK/WS 是 MCU 主模式输出，必须两种电平都出现；恒定 = SSIE 没驱动出来
     *   · DI 是 codec 的 SDOUT 进来，恒定 = codec 没在发（没收到时钟或线没接）
     *   · DO 是 MCU 送出去的数据，恒定 = 我们没发出去
     * 采样是软件定时的，会和 510 kHz 的 BCLK 混叠，所以只看"有没有翻转"，
     * 不看占空比。 */
    {
        static bsp_io_port_pin_t const probe_pins[] = {
            BSP_IO_PORT_04_PIN_03, BSP_IO_PORT_04_PIN_04,
            BSP_IO_PORT_04_PIN_05, BSP_IO_PORT_04_PIN_06,
            BSP_IO_PORT_07_PIN_13,
        };
        static char const * const probe_names[] = {
            "P403 BCK", "P404 WS ", "P405 DI ", "P406 DO ", "P713 MCK",
        };
        APP_PRINT("[I2S 引脚] 每根采样 256 次：\r\n");
        for (uint32_t p = 0U; p < (sizeof(probe_pins) / sizeof(probe_pins[0])); p++)
        {
            uint32_t highs = 0U;
            for (uint32_t i = 0U; i < 256U; i++)
            {
                bsp_io_level_t level = BSP_IO_LEVEL_LOW;
                if (FSP_SUCCESS == R_IOPORT_PinRead(&g_ioport_ctrl, probe_pins[p], &level))
                {
                    highs += (BSP_IO_LEVEL_HIGH == level) ? 1U : 0U;
                }
            }
            APP_PRINT("  %s : 高 %3u/256  -> %s\r\n", probe_names[p], (unsigned) highs,
                      ((0U == highs) || (256U == highs)) ? "恒定，没翻转" : "在翻转");
        }

#if AUDIO_TX_TEST_TONE
        /* 直流辨认：送全 0 再送全 1，看哪根线跟着我们走。
         * 跟着变的那根才是 MCU 的 I2S 数据输出（SSITXD0）。 */
        APP_PRINT("[直流辨认] 送 0x0000 / 0xFFFF，看谁跟着变：\r\n");
        for (uint32_t mode = 1U; mode <= 2U; mode++)
        {
            s_test_dc_mode = mode;
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND / 2U);   /* 等两块缓冲都换成直流 */
            APP_PRINT("  送 %s :", (1U == mode) ? "0x0000" : "0xFFFF");
            for (uint32_t p = 0U; p < 4U; p++)
            {
                uint32_t highs = 0U;
                for (uint32_t i = 0U; i < 256U; i++)
                {
                    bsp_io_level_t level = BSP_IO_LEVEL_LOW;
                    if (FSP_SUCCESS == R_IOPORT_PinRead(&g_ioport_ctrl, probe_pins[p], &level))
                    {
                        highs += (BSP_IO_LEVEL_HIGH == level) ? 1U : 0U;
                    }
                }
                APP_PRINT("  %s=%3u", probe_names[p], (unsigned) highs);
            }
            APP_PRINT("\r\n");
        }
        s_test_dc_mode = 0U;
#endif
    }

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
