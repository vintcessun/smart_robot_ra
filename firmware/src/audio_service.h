/* ES8311 全双工音频服务。
 *
 * 麦克风：SSIE0 RX -> 每 20 ms 一块 -> MR v1 kind=2 -> udp/8016
 * 喇叭：  控制口 CMD_PLAY -> 播放抖动环 -> SSIE0 TX
 *
 * 驱动本体（codec 寄存器序列、启动顺序、I2C 总线恢复）来自
 * D:\RAProject\others\tmp\es8311_startup_fix，那份代码已经在这块板上验证过。
 */
#ifndef AUDIO_SERVICE_H
#define AUDIO_SERVICE_H

#include <stdbool.h>
#include <stdint.h>
#include "hal_data.h"
#include "audio_data.h"

/* 每块 20 ms @ 16 kHz = 320 帧。一块 RX 正好凑成一个 MR 音频包（320*2 = 640 B）。 */
#define AUDIO_FRAMES_PER_BLOCK  (320U)
#define AUDIO_MONO_BYTES_PER_BLOCK (AUDIO_FRAMES_PER_BLOCK * sizeof(int16_t))

/* 建线程并启动音频。线程内部按 MCLK -> codec -> SSI 的顺序初始化。 */
fsp_err_t audio_service_start(void);

/* 下行放音：把一段 16 kHz/16-bit/mono/LE 的 PCM 塞进播放环。
 * 环满时丢最老的数据（宁可丢一小段也不要阻塞控制线程）。 */
void audio_playback_push(void const * p_pcm, uint32_t bytes);

/* 控制口收到 CMD_PLAY 时走这个：除了灌数据，还会打个时间戳让内置提示音让路。 */
void audio_playback_push_from_network(void const * p_pcm, uint32_t bytes);

/* CMD_STOP：清空播放环，喇叭立刻安静。 */
void audio_playback_flush(void);

/* CMD_VOLUME：0..255 写进 ES8311 的 DAC 音量寄存器（0x32）。 */
void audio_set_volume(uint8_t volume);

/* CMD_MIC_ENABLE：关掉之后仍然收 RX（时钟不能停），只是不再往网上发。 */
void audio_set_mic_enabled(bool enabled);

/* CMD_SPEAKING：模型正在出话。半双工档下用它把麦克风上行整段闸掉，
 * 免得把喇叭自己的声音采回去。 */
void audio_set_speaking(bool speaking);

#endif /* AUDIO_SERVICE_H */
