/* 开机循环播放的提示音（IMA ADPCM 4 bit，16 kHz 单声道）。见 .c 里的说明。 */
#ifndef CONGRATS_PCM_H
#define CONGRATS_PCM_H

#include <stdint.h>

/* 总开关。置 0 之后那个 9920 字节的 ADPCM 表根本不进镜像，congrats_decode()
 * 直接返回 0，调用方自己决定放什么。
 *
 * 为什么现在默认是 0：Keil 自带的那份 J-Link（V7.92m）对 RA8P1 的 MRAM
 * 只能读写 0x02000000..0x02027FFF（160 KB）—— 实测：0x02027F00 读得出来，
 * 0x02028000 就 "Could not read memory"，而烧录时报 "Verification failed"。
 * 把音频服务打开之后整个镜像是 170168 字节，正好超出 6.3 KB，而这张表
 * 是单一最大的一块（10390 字节）。
 *
 * 真正的解法是把烧录工具换成当前版本的 SEGGER J-Link 或者 Renesas Flash
 * Programmer（芯片本身有 1 MB）。换完之后把这里改回 1，开机提示语就回来了。 */
#ifndef CONGRATS_PCM_ENABLE
 #define CONGRATS_PCM_ENABLE (0)
#endif

/* 整段有多少个采样（解码后）。 */
extern const uint32_t g_congrats_pcm_samples;

/* ADPCM 是有状态的，解码器状态放调用方，方便多处独立播放。 */
typedef struct st_congrats_state
{
    uint32_t pos;         /* 下一个要解的采样序号 */
    int32_t  predictor;
    int32_t  index;
} congrats_state_t;

void     congrats_reset(congrats_state_t * p_state);
/* 解出 count 个采样到 p_dst；放完自动回到开头。返回实际解出的个数，
 * CONGRATS_PCM_ENABLE=0 时恒为 0（一个采样都没写，缓冲区不动）。 */
uint32_t congrats_decode(congrats_state_t * p_state, int16_t * p_dst, uint32_t count);

#endif /* CONGRATS_PCM_H */
