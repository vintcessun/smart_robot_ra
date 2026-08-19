/* 开机循环播放的提示音（IMA ADPCM 4 bit，16 kHz 单声道）。见 .c 里的说明。 */
#ifndef CONGRATS_PCM_H
#define CONGRATS_PCM_H

#include <stdint.h>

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
/* 解出 count 个采样到 p_dst；放完自动回到开头。返回实际解出的个数。 */
uint32_t congrats_decode(congrats_state_t * p_state, int16_t * p_dst, uint32_t count);

#endif /* CONGRATS_PCM_H */
