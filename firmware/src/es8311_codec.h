#ifndef ES8311_CODEC_H
#define ES8311_CODEC_H

#include "hal_data.h"
#include "audio_data.h"
#include <stdbool.h>

#define ES8311_I2C_ADDRESS (0x18U)

extern volatile uint32_t g_es8311_diag[16];
extern volatile uint32_t g_es8311_reg_snapshot[16];

fsp_err_t es8311_codec_control_init(void);
fsp_err_t es8311_codec_init_16k_i2s(void);
fsp_err_t es8311_codec_init_16k_24bit_i2s(void);
fsp_err_t es8311_codec_post_clock_enable(void);
fsp_err_t es8311_codec_adc_restart_after_clocks(void);
fsp_err_t es8311_codec_set_dac_volume(uint8_t volume);
fsp_err_t es8311_codec_mute(bool mute);

#endif
