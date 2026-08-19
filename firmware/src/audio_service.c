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
 #define AUDIO_CONGRATS_LOOP (0)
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
/* 放音出错的记账。ISR 只标记，真正的重启在音频线程里做（close/open 不能在
 * 中断里跑）。之前这里是「write 一失败就把 s_streaming 永久置 false」，
 * 一次瞬时欠载就能把整条放音链路挂死 —— 听感正是“响了一下就没了”。 */
static volatile uint32_t s_tx_faults;
static volatile uint32_t s_last_tx_error;
static uint32_t s_restarts;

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

/* ------------------------------------------------------- 开机自检播放序列
 *
 * 目标：**一次烧录 + 一次试听**就能把「喇叭放出来是杂音」定死在某一段上，
 * 而不是一个假设烧一次。开机先放一段固定序列，每段都在 RTT 上报出来，
 * 放完自动回到正常业务（内置提示音 / 网络下发的 CMD_PLAY）。
 *
 * 判读方法：
 *
 *   1. [静音] 3 秒精确的 0x0000。数字零不管 I2S 格式对不对，DAC 收到的都是
 *      直流零，**必然安静**。
 *        · 这 3 秒里照样有沙沙声 -> 噪声不是我们送进去的数据产生的。最可能
 *          是 codec 的 DSDIN 根本没收到 P405 的数据（线松 / 插到别的脚），
 *          悬空的输入脚串到旁边 BCK/WS/MCK 上就是这个表现 —— 顺带也解释了
 *          「REG32 音量一拉大杂音跟着变大」。这时候该去查线，不是改寄存器。
 *        · 这 3 秒是干净的 -> 我们的比特确实进了 DAC，接着看第 3 段。
 *
 *   2. [直流辨认] 1 秒全 0x0000、1 秒全 0xFFFF。数据线上的比特跟着走，所以
 *      发送脚必然跟着恒低 / 恒高，而由 codec 驱动的接收脚不会跟着变。线程
 *      在这两秒里采 I2S 四根线的电平并打印。直流在模块 22 nF/33 kΩ 的耦合
 *      （fc ≈ 219 Hz）后面听不见，所以这两秒本来就是静的。
 *
 *   3. [门控方波] 8 秒 440 Hz 方波，响 0.5 秒停 0.5 秒，一共 8 次。
 *        · 干净的哔声而且**一直在循环** -> 放音通了。
 *        · 只响一下就没了 -> 流被打断过，看日志里的 faults/restarts。
 *        · 一直是杂音、但跟着门控一断一续 -> 数据进了 DAC 但被解错，这时候
 *          才轮到 I2S 格式 / 位对齐那一堆假设。
 *
 * 置 0 就直接进正常业务。 */
#ifndef AUDIO_STARTUP_DIAG
 #define AUDIO_STARTUP_DIAG (1)
#endif

/* 每段多少块（每块 20 ms）。 */
#define DIAG_BLOCKS_SILENCE (150U)          /* 3 s */
#define DIAG_BLOCKS_DC      (50U)           /* 每种直流各 1 s */
#define DIAG_BLOCKS_TONE    (400U)          /* 8 s = 8 次门控 */
#define DIAG_GATE_BLOCKS    (25U)           /* 0.5 s */

#define DIAG_END_SILENCE (DIAG_BLOCKS_SILENCE)
#define DIAG_END_DC_LOW  (DIAG_END_SILENCE + DIAG_BLOCKS_DC)
#define DIAG_END_DC_HIGH (DIAG_END_DC_LOW + DIAG_BLOCKS_DC)
#define DIAG_END_TONE    (DIAG_END_DC_HIGH + DIAG_BLOCKS_TONE)

#if AUDIO_STARTUP_DIAG
/* ISR 填掉了多少块自检数据；音频线程只读它来判断现在放到哪一段。 */
static volatile uint32_t s_diag_blocks;
static uint32_t s_diag_phase_q16;
/* 线程把开场白打完之前不计时。开流之后还要做一次 ES8311 寄存器回读，
 * 而那一步在时钟跑着的时候每一条都可能走到 100 ms 超时 + 总线恢复，
 * 整体能拖好几秒。不拦的话，“静音 3 秒”这行打出来时那 3 秒已经放完了，
 * 试听的人对不上号。拦着的这段时间送精确的静音。 */
static volatile bool s_diag_started;
#endif

/* 返回 true 表示这一块已经被自检序列填掉了，调用方不要再去动播放环。 */
static bool diag_fill_block(int16_t * p_dst_mono)
{
#if !AUDIO_STARTUP_DIAG
    FSP_PARAMETER_NOT_USED(p_dst_mono);
    return false;
#else
    if (!s_diag_started)
    {
        memset(p_dst_mono, 0, AUDIO_MONO_BYTES_PER_BLOCK);
        return true;
    }

    uint32_t const block = s_diag_blocks;
    if (block >= DIAG_END_TONE)
    {
        return false;
    }
    s_diag_blocks = block + 1U;

    if (block < DIAG_END_SILENCE)
    {
        memset(p_dst_mono, 0, AUDIO_MONO_BYTES_PER_BLOCK);
        return true;
    }

    if (block < DIAG_END_DC_HIGH)
    {
        int16_t const dc = (block < DIAG_END_DC_LOW) ? (int16_t) 0x0000 : (int16_t) 0xFFFF;
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            p_dst_mono[i] = dc;
        }
        return true;
    }

    /* 门控：响 25 块、静音 25 块。静音那半秒送的是精确的 0，好让耳朵有一个
     * 「这半秒本来就该死寂」的判据。 */
    if (0U != (((block - DIAG_END_DC_HIGH) / DIAG_GATE_BLOCKS) & 1U))
    {
        memset(p_dst_mono, 0, AUDIO_MONO_BYTES_PER_BLOCK);
        return true;
    }
    for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
    {
        p_dst_mono[i] = (0U == (s_diag_phase_q16 & 0x8000U)) ? 8000 : -8000;
        /* 实际 LRCK 是 15944 Hz（GPTCLK 300M/49 = 6.122M MCLK，再 /384），
         * 不是 16000。差 0.35%，对听感无所谓，按实际值算相位增量。 */
        s_diag_phase_q16 += (440U * 65536U) / 15944U;
    }
    return true;
#endif
}

/* 环空、内置语音又被关掉时的兜底：每 5 秒一声“滴—嗒”。
 *
 * 为什么需要它：网络不通的时候，自检序列放完就再也没声音了，
 * “安静”和“挂了”从耳朵上区分不开。两个音的短提示既不磨人，
 * 又能持续证明放音链路、DTC 和中断都还在跑。 */
#define CHIME_PERIOD_BLOCKS (250U)                                  /* 5 s */

static uint32_t s_chime_block;
static uint32_t s_chime_phase_q16;

static void idle_chime_fill(int16_t * p_dst_mono)
{
    uint32_t const block = s_chime_block;
    s_chime_block = (block + 1U) % CHIME_PERIOD_BLOCKS;

    uint32_t freq = 0U;
    if (block < 8U)
    {
        freq = 880U;                                                /* 160 ms */
    }
    else if (block < 16U)
    {
        freq = 660U;                                                /* 160 ms */
    }
    else
    {
        /* 剩下的 4.7 秒送精确的零。 */
    }

    if (0U == freq)
    {
        s_chime_phase_q16 = 0U;
        memset(p_dst_mono, 0, AUDIO_MONO_BYTES_PER_BLOCK);
        return;
    }
    for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
    {
        p_dst_mono[i] = (0U == (s_chime_phase_q16 & 0x8000U)) ? 6000 : -6000;
        s_chime_phase_q16 += (freq * 65536U) / 15944U;
    }
}

/* 在 ISR 里取一块单声道数据；不够就补静音。 */
static void spk_pop_block(int16_t * p_dst_mono)
{
    uint32_t const want = AUDIO_MONO_BYTES_PER_BLOCK;
    if (diag_fill_block(p_dst_mono))
    {
        return;
    }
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
            if (0U != congrats_decode(&s_congrats_state, p_dst_mono, AUDIO_FRAMES_PER_BLOCK))
            {
                return;
            }
            /* 内置语音被 CONGRATS_PCM_ENABLE 关掉了（见 congrats_pcm.h 里那段
             * 关于 160 KB 烧录上限的说明），退而放短提示音。 */
            idle_chime_fill(p_dst_mono);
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

    /* SSI 自己停了。欠载 / 溢出之后 FSP 的错误中断会先把 TEN/REN 关掉再报
     * IDLE，之后 write() 就一直失败 —— 重开的活儿交给音频线程（close/open
     * 不能在中断里做）。 */
    if (I2S_EVENT_IDLE == p_args->event)
    {
        s_last_tx_error = (uint32_t) FSP_ERR_UNDERFLOW;
        s_tx_faults++;
        s_streaming = false;
        return;
    }

    /* TX_EMPTY 时 DTC 已经把整块搬完了（RAM 里那块可以立刻重填，剩下的在
     * FIFO 里）。严格两块交替：**先把下一块装上 DTC，再去填刚发完的那块**。
     *
     * 这里刻意不依赖 RX：原来下一块 TX 是在 RX_FULL 里准备的，麦克风那一路
     * 一停，喇叭就跟着饿死。放音和收音必须各走各的。 */
    if (I2S_EVENT_TX_EMPTY == p_args->event)
    {
        uint32_t const finished = s_tx_active;
        uint32_t const next     = finished ^ 1U;
        s_tx_active = next;
        fsp_err_t const err = g_audio_i2s.p_api->write(g_audio_i2s.p_ctrl,
                                                       s_tx_audio[next],
                                                       AUDIO_BYTES_PER_BLOCK);
        g_es8311_diag[5] = (uint32_t) err;
        if (FSP_SUCCESS != err)
        {
            s_last_tx_error = (uint32_t) err;
            s_tx_faults++;
            s_streaming = false;
            return;
        }

        spk_pop_block(s_mono_scratch);
        int16_t * const p_out = s_tx_audio[finished];
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            p_out[2U * i]        = s_mono_scratch[i];
            p_out[(2U * i) + 1U] = s_mono_scratch[i];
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
            s_last_tx_error = (uint32_t) err;
            s_tx_faults++;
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

/* I2S 五根线的实际电平采样。
 *
 * 为什么需要它：驱动层的计数全是干净的（TX_EMPTY 和 RX_FULL 一样多、
 * IDLE=0、write 返回成功），但喇叭不出声、麦克风一直顶满量程。软件这一侧
 * 已经和参考实现逐字段对完了，剩下唯一没验证过的假设就是「这几根线真的
 * 接在这几个引脚上、而且真的在动」。
 *
 * R_IOPORT_PinRead 读的是 PIDR，引脚在外设模式下照样能读，所以采样不打断
 * SSI。采样是软件定时的，会和 510 kHz 的 BCLK 混叠，所以只看"有没有翻转"，
 * 不看占空比。 */
static bsp_io_port_pin_t const s_probe_pins[5] =
{
    BSP_IO_PORT_04_PIN_03, BSP_IO_PORT_04_PIN_04,
    BSP_IO_PORT_04_PIN_05, BSP_IO_PORT_04_PIN_06,
    BSP_IO_PORT_07_PIN_13,
};
static char const * const s_probe_names[5] =
{
    "P403 BCK", "P404 WS", "P405 DI", "P406 DO", "P713 MCK",
};

static void audio_probe_i2s_pins(char const * p_label, uint32_t pin_count, uint32_t samples)
{
    APP_PRINT("  %s:", p_label);
    for (uint32_t p = 0U; (p < pin_count) && (p < 5U); p++)
    {
        uint32_t highs = 0U;
        for (uint32_t i = 0U; i < samples; i++)
        {
            bsp_io_level_t level = BSP_IO_LEVEL_LOW;
            if (FSP_SUCCESS == R_IOPORT_PinRead(&g_ioport_ctrl, s_probe_pins[p], &level))
            {
                highs += (BSP_IO_LEVEL_HIGH == level) ? 1U : 0U;
            }
        }
        APP_PRINT("  %s=%lu/%lu", s_probe_names[p], (unsigned long) highs,
                  (unsigned long) samples);
    }
    APP_PRINT("\r\n");
}

/* SSIE 和四根 I2S 引脚的硅片实况。
 *
 * 为什么直接读寄存器而不是看代码：ES8311 那一侧的 I2C 回读在这块板上不可信
 * （跑起来之后 16 个寄存器只有几个能读回来，而且读回来的多半是 0xFF/0x7F 这种
 * 总线空闲值）。MCU 这一侧没有这个问题 —— SSICR/PFS 就在片内，读到什么就是
 * 什么。DC 辨认那两行要是对不上，先看这里再怀疑别的。 */
/* 把两块 TX 缓冲的头几个采样打出来。DC 那两秒里它们必须全是 0000
 * 或者全是 FFFF—— 先把“送出去的到底是什么”钉死，再去读引脚才有意义。 */
static void audio_dump_tx_buffers(void)
{
    APP_PRINT("    s_tx_audio[0]=%04x %04x %04x %04x  [1]=%04x %04x %04x %04x  active=%lu\r\n",
              (unsigned) (uint16_t) s_tx_audio[0][0], (unsigned) (uint16_t) s_tx_audio[0][1],
              (unsigned) (uint16_t) s_tx_audio[0][2], (unsigned) (uint16_t) s_tx_audio[0][3],
              (unsigned) (uint16_t) s_tx_audio[1][0], (unsigned) (uint16_t) s_tx_audio[1][1],
              (unsigned) (uint16_t) s_tx_audio[1][2], (unsigned) (uint16_t) s_tx_audio[1][3],
              (unsigned long) s_tx_active);
}

static void audio_dump_ssi_registers(void)
{
    uint32_t const ssicr = R_SSI0->SSICR;

    APP_PRINT("[SSIE 寄存器] SSICR=%08lx SSIFCR=%08lx SSISR=%08lx\r\n",
              (unsigned long) ssicr,
              (unsigned long) R_SSI0->SSIFCR,
              (unsigned long) R_SSI0->SSISR);
    APP_PRINT("  TEN=%u REN=%u MUEN=%u  CKDV=%u CKS=%u  SWL=%u DWL=%u FRM=%u\r\n",
              (unsigned) ((ssicr >> 1U) & 1U), (unsigned) (ssicr & 1U),
              (unsigned) ((ssicr >> 3U) & 1U), (unsigned) ((ssicr >> 4U) & 0xFU),
              (unsigned) ((ssicr >> 30U) & 1U), (unsigned) ((ssicr >> 16U) & 7U),
              (unsigned) ((ssicr >> 19U) & 7U), (unsigned) ((ssicr >> 22U) & 3U));
    APP_PRINT("  DEL=%u PDTA=%u SDTA=%u SPDP=%u LRCKP=%u BCKP=%u MST=%u\r\n",
              (unsigned) ((ssicr >> 8U) & 1U), (unsigned) ((ssicr >> 9U) & 1U),
              (unsigned) ((ssicr >> 10U) & 1U), (unsigned) ((ssicr >> 11U) & 1U),
              (unsigned) ((ssicr >> 12U) & 1U), (unsigned) ((ssicr >> 13U) & 1U),
              (unsigned) ((ssicr >> 14U) & 1U));
    APP_PRINT("  应为 TEN=1 REN=1 MUEN=0 CKDV=9(/12) CKS=1 SWL=1(16bit槽)"
              " DWL=1(16bit数据) DEL=0 MST=1，其余 0\r\n");

    APP_PRINT("[引脚 PFS] ");
    for (uint32_t p = 0U; p < 5U; p++)
    {
        uint32_t const pin = (uint32_t) s_probe_pins[p];
        uint32_t const pfs = R_PFS->PORT[pin >> 8U].PIN[pin & 0xFFU].PmnPFS;
        APP_PRINT("%s=%08lx(PMR=%u PSEL=%02x) ", s_probe_names[p],
                  (unsigned long) pfs, (unsigned) ((pfs >> 16U) & 1U),
                  (unsigned) ((pfs >> 24U) & 0x1FU));
    }
    APP_PRINT("\r\n");
}


/* 开机跑一次「停 MCLK -> 重启 ADC/PGA -> 恢复 MCLK」。
 *
 * 这一段是给**麦克风**用的：LRCK 停着的时候 ADC 滤波器里攒下的状态要清掉。
 * 但它会在放音已经起来之后把 codec 的 MCLK 断掉 20 多毫秒，对「先把喇叭弄
 * 响」这个目标只有风险没有收益（codec 侧的 DOUT 本来就是死的）。所以默认
 * 关掉；等放音确认没问题、要回头修麦克风的时候再打开。 */
#ifndef AUDIO_MIC_ADC_RESTART
 #define AUDIO_MIC_ADC_RESTART (0)
#endif

/* 四根 I2S 线的电气性质 —— 在 SSI 起来之前用 GPIO 量一次。
 *
 * 要回答的问题很具体：流跑起来之后 P405（MCU 的 I2S 数据输出）恒低，连送
 * 全 0xFFFF 都是 0/40000。这个 0 到底是**我们自己驱出来的**，还是**外面有
 * 东西把它按在地上**？
 *
 * 判读（每根线两次读数）：
 *   · 上拉=1、开漏拉低=0  -> 这根线是无源的（对端是 codec 的输入脚，或者干脆
 *                            没接）。那流跑起来时的 0 就是我们自己发的，
 *                            问题在 MCU 这一侧。
 *   · 上拉=0              -> 外面有东西强驱到地（codec 的输出脚接反了、
 *                            或者线插到 GND 上了）。这是接线问题，改寄存器
 *                            没有用。
 *
 * 全程只用「输入+上拉」和「开漏拉低」，不做推挽输出 —— 万一对端真是 codec
 * 的输出脚，推挽就是两个驱动器对打。 */
static void audio_probe_line_drive(void)
{
    uint32_t const od_low = IOPORT_CFG_NMOS_ENABLE |
                            IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                            IOPORT_CFG_PORT_OUTPUT_LOW;

    APP_PRINT("[I2S 线性质] 上拉 / 开漏拉低 各读一次（SSI 还没起）：\r\n");
    for (uint32_t p = 0U; p < 5U; p++)
    {
        bsp_io_level_t pulled = BSP_IO_LEVEL_LOW;
        bsp_io_level_t driven = BSP_IO_LEVEL_LOW;

        (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_probe_pins[p],
                               IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
        R_BSP_SoftwareDelay(200U, BSP_DELAY_UNITS_MICROSECONDS);
        (void) R_IOPORT_PinRead(&g_ioport_ctrl, s_probe_pins[p], &pulled);

        (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_probe_pins[p], od_low);
        R_BSP_SoftwareDelay(200U, BSP_DELAY_UNITS_MICROSECONDS);
        (void) R_IOPORT_PinRead(&g_ioport_ctrl, s_probe_pins[p], &driven);

        APP_PRINT("  %s: 上拉=%u 开漏拉低=%u  -> %s\r\n", s_probe_names[p],
                  (unsigned) pulled, (unsigned) driven,
                  (BSP_IO_LEVEL_HIGH == pulled) ? "无源（对端是输入脚或没接）"
                                                : "被外部按在低电平");
    }

    /* 恢复外设复用。MCK 那根是 GPT，别的四根是 SSIE。 */
    for (uint32_t p = 0U; p < 4U; p++)
    {
        (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_probe_pins[p],
                               IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                               IOPORT_PERIPHERAL_SSI);
    }
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_probe_pins[4],
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_GPT1);
}

/* 把 SSI 从头拉起来。
 *
 * reopen=true 时先 close 再 open：欠载/溢出之后 FSP 的错误中断已经把 TEN/REN
 * 关掉、并且把 SSISR 整个清了，而重新置位 TEN 要求 SSISR.IIRQ 读成 1 —— 那个
 * 标志正好在错误中断里被清掉了，所以单靠再调一次 write() 是起不来的。
 * open() 会走一遍 SSIFCR.SSIRST，FIFO 和所有状态位一起干净。 */
static fsp_err_t audio_stream_arm(bool reopen)
{
    if (reopen)
    {
        (void) g_audio_i2s.p_api->stop(g_audio_i2s.p_ctrl);
        R_BSP_SoftwareDelay(2U, BSP_DELAY_UNITS_MILLISECONDS);
        (void) g_audio_i2s.p_api->close(g_audio_i2s.p_ctrl);
        fsp_err_t const open_err = g_audio_i2s.p_api->open(g_audio_i2s.p_ctrl, g_audio_i2s.p_cfg);
        if (FSP_SUCCESS != open_err)
        {
            return open_err;
        }
        /* Philips I2S：LRCK 翻转到 MSB 之间空一个 BCLK。 */
        R_SSI0->SSICR_b.DEL = 0U;
    }

    /* 两块都先填好：TX_EMPTY 一来就要把另一块直接装上 DTC，中间不能有空档。 */
    for (uint32_t buffer = 0U; buffer < 2U; buffer++)
    {
        spk_pop_block(s_mono_scratch);
        int16_t * const p_out = s_tx_audio[buffer];
        for (uint32_t i = 0U; i < AUDIO_FRAMES_PER_BLOCK; i++)
        {
            p_out[2U * i]        = s_mono_scratch[i];
            p_out[(2U * i) + 1U] = s_mono_scratch[i];
        }
    }
    s_tx_active = 0U;
    s_rx_active = 0U;
    s_streaming = true;

    fsp_err_t const err = g_audio_i2s.p_api->writeRead(g_audio_i2s.p_ctrl,
                                                       s_tx_audio[s_tx_active],
                                                       s_rx_audio[s_rx_active],
                                                       AUDIO_BYTES_PER_BLOCK);
    g_es8311_diag[5] = (uint32_t) err;
    if (FSP_SUCCESS != err)
    {
        s_streaming = false;
    }
    return err;
}

/* 流停了就重开一次。限速一秒一次：codec 要是真挂了，不至于刷屏。 */
static void audio_restart_if_stopped(void)
{
    static uint32_t s_last_restart_tick;

    if (s_streaming)
    {
        return;
    }
    uint32_t const now = tx_time_get();
    if ((0U != s_restarts) && ((now - s_last_restart_tick) < TX_TIMER_TICKS_PER_SECOND))
    {
        return;
    }
    s_last_restart_tick = now;
    s_restarts++;
    fsp_err_t const err = audio_stream_arm(true);
    APP_PRINT("AUDIO: 流停了（last=0x%x faults=%lu），重开 SSI -> 0x%x（第 %lu 次）\r\n",
              (unsigned) s_last_tx_error, (unsigned long) s_tx_faults,
              (unsigned) err, (unsigned long) s_restarts);
}

#if AUDIO_STARTUP_DIAG
/* 等自检序列放到第 target_blocks 块。每块 20 ms，多给一倍余量当兜底，
 * 顺手把「流停了」的自愈也带上，免得卡在这里等一个永远不来的计数。 */
static void diag_wait_until(uint32_t target_blocks)
{
    uint32_t const budget_ticks = ((target_blocks * 40U * TX_TIMER_TICKS_PER_SECOND) / 1000U) +
                                  TX_TIMER_TICKS_PER_SECOND;
    uint32_t const deadline = tx_time_get() + budget_ticks;

    while ((s_diag_blocks < target_blocks) && (((int32_t) (tx_time_get() - deadline)) < 0))
    {
        audio_restart_if_stopped();
        tx_thread_sleep(1U);
    }
}
#endif

static void audio_thread_entry(ULONG input)
{
    FSP_PARAMETER_NOT_USED(input);

    /* 先量线，再动 codec 和 SSI。这一步必须在 SSI open 之前 —— SSI 一旦跑起来，
     * 这四根脚就是外设在推挽驱动，拿内部上拉去量它们没有意义。 */
    audio_probe_line_drive();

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

    err = audio_stream_arm(false);
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("AUDIO first writeRead failed: 0x%x\r\n", err);
    }
    else
    {
        /* 常亮 = codec 配好了而且第一次收发已经起来。 */
        (void) R_IOPORT_PinWrite(&g_ioport_ctrl, AUDIO_STATUS_LED, BSP_IO_LEVEL_HIGH);

#if AUDIO_MIC_ADC_RESTART
        /* BCLK/LRCK 起来之后重启一次 ADC/PGA：LRCK 停着的时候滤波器里攒下的
         * 状态要清掉，否则麦克风一直是死的（实测就是这样：数据在流、
         * 每包 640 字节一个不少，但幅度恒为 ±1 的抖动）。
         *
         * 麻烦在于这几条写必须在 LRCK 已经跑起来之后做，而那时 MCLK 也在跑 ——
         * 这块板上 MCK 和 SCL 是并排的杜邦线，6.12 MHz 一开 I2C 就 NAK
         * （实测 reg 0x0E 那条写返回 0x12 ABORTED，三次重试全挂）。
         *
         * 所以：把 MCLK 停 20 ms，趁 I2C 干净的窗口把 ADC 重启写完，再恢复。
         *
         * 默认关掉 —— 见 AUDIO_MIC_ADC_RESTART 上面的说明：这一段只对麦克风
         * 有用，却要在放音已经跑起来之后把 codec 的 MCLK 断掉二十几毫秒。 */
        R_BSP_SoftwareDelay(20U, BSP_DELAY_UNITS_MILLISECONDS);

        (void) g_audio_clock.p_api->stop(g_audio_clock.p_ctrl);
        R_BSP_SoftwareDelay(2U, BSP_DELAY_UNITS_MILLISECONDS);

        fsp_err_t const adc_err = es8311_codec_adc_restart_after_clocks();
        g_es8311_diag[4] = (uint32_t) adc_err;

        R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MILLISECONDS);
        (void) g_audio_clock.p_api->start(g_audio_clock.p_ctrl);

        if (FSP_SUCCESS != adc_err)
        {
            APP_PRINT("ES8311: ADC 重启失败 0x%x —— 麦克风可能没有信号\r\n", adc_err);
        }
#endif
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

    APP_PRINT("[I2S 引脚] 每根采样若干次（只看有没有翻转 —— 采样和 510 kHz 的\r\n");
    APP_PRINT("           BCLK 会混叠，占空比没有意义）：\r\n");
    audio_probe_i2s_pins("流跑起来之后", 5U, 4096U);
    audio_dump_ssi_registers();

#if AUDIO_STARTUP_DIAG
    APP_PRINT("[自检播放] 开始，约 14 秒；判读方法见 audio_service.c 顶部的说明。\r\n");
    APP_PRINT("  1) 静音 3 秒 —— 送精确的 0x0000。数字零不管 I2S 格式对不对，\r\n");
    APP_PRINT("     DAC 收到的都是直流零，**必然安静**。这 3 秒里还有沙沙声，\r\n");
    APP_PRINT("     就说明噪声不是我们送进去的数据产生的（最像 DSDIN 没接上）。\r\n");
    s_diag_started = true;
    diag_wait_until(DIAG_END_SILENCE);

    APP_PRINT("  2) 直流辨认 2 秒（听不见，只看引脚跟不跟着我们走）：\r\n");
    diag_wait_until(DIAG_END_SILENCE + (DIAG_BLOCKS_DC / 2U));
    audio_probe_i2s_pins("送 0x0000", 4U, 40000U);
    audio_dump_tx_buffers();
    diag_wait_until(DIAG_END_DC_LOW + (DIAG_BLOCKS_DC / 2U));
    audio_probe_i2s_pins("送 0xFFFF", 4U, 40000U);
    audio_dump_tx_buffers();
    APP_PRINT("     跟着变成 0/256 和 256/256 的那根才是 MCU 的 I2S 数据输出，\r\n");
    APP_PRINT("     按接线应该是 P405 DI；P406 DO 由 codec 驱动，不该跟着变。\r\n");
    diag_wait_until(DIAG_END_DC_HIGH);

    APP_PRINT("  3) 门控方波 8 秒 —— 440 Hz，响 0.5 秒停 0.5 秒，一共 8 次。\r\n");
    diag_wait_until(DIAG_END_TONE);
    APP_PRINT("[自检播放] 结束（faults=%lu restarts=%lu），转入正常播放。\r\n",
              (unsigned long) s_tx_faults, (unsigned long) s_restarts);
#endif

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


        /* 流停了就自愈。信号量超时 40 ms，所以即使麦克风那一路一个包
         * 也不来，这里照样每 40 ms 看一次。 */
        audio_restart_if_stopped();

        uint32_t const now = tx_time_get();
        if ((now - report_tick) >= (5U * TX_TIMER_TICKS_PER_SECOND))
        {
            uint32_t const peak = s_max_peak;
            s_max_peak = 0U;
            APP_PRINT("MR audio sent=%lu failed=%lu peak=%lu ovf=%lu under=%lu drop=%lu rx=%lu"
                      " tx=%lu faults=%lu restarts=%lu\r\n",
                      (unsigned long) s_mic_sent,
                      (unsigned long) s_mic_send_failed,
                      (unsigned long) peak,
                      (unsigned long) s_mic_overflow,
                      (unsigned long) s_spk_underrun,
                      (unsigned long) s_spk_dropped,
                      (unsigned long) s_i2s_event_counts[I2S_EVENT_RX_FULL],
                      (unsigned long) s_i2s_event_counts[I2S_EVENT_TX_EMPTY],
                      (unsigned long) s_tx_faults,
                      (unsigned long) s_restarts);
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
