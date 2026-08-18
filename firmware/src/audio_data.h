/* ES8311 音频链路的 FSP 实例声明。
 *
 * 和 ethernet_data.h 一样，这是一份"看起来像 FSP 生成、实际人工维护"的文件：
 * configuration.xml 里没有 SSI/IIC/GPT/DTC 这些模块，点 Generate Project Content
 * 生成不出来，也会把它覆盖掉。别点。
 *
 * 实例定义整体来自 D:\RAProject\others\tmp\es8311_startup_fix\hal_data.c，
 * 那份配置已经在这块板上出过声、采过音。
 */
#ifndef AUDIO_DATA_H
#define AUDIO_DATA_H

#include <stdbool.h>
#include <stdint.h>
#include "bsp_api.h"
#include "r_i2c_master_api.h"
#include "r_iic_master.h"
#include "r_i2s_api.h"
#include "r_ssi.h"
#include "r_timer_api.h"
#include "r_gpt.h"
#include "r_transfer_api.h"
#include "r_dtc.h"

FSP_HEADER

/* ES8311 控制口：IIC2 (P708 SDA / P709 SCL)，7 位地址 0x18。 */
extern const i2c_master_instance_t g_es8311_i2c;
extern iic_master_instance_ctrl_t  g_es8311_i2c_ctrl;
extern const i2c_master_cfg_t      g_es8311_i2c_cfg;

/* 音频主时钟：GPT ch2 PWM -> GTIOC2A。这个引脚是 P713（模块的 MCK），
 * 同一个信号在片内直接就是 SSIE 的 AUDIO_CLK。 */
extern const timer_instance_t g_audio_clock;
extern gpt_instance_ctrl_t    g_audio_clock_ctrl;
extern const timer_cfg_t      g_audio_clock_cfg;

/* SSIE0 全双工：BCK P403 / LRCK P404 / TXD P405 / RXD P406。 */
extern const i2s_instance_t g_audio_i2s;
extern ssi_instance_ctrl_t  g_audio_i2s_ctrl;
extern const i2s_cfg_t      g_audio_i2s_cfg;

extern const transfer_instance_t g_audio_i2s_tx;
extern const transfer_instance_t g_audio_i2s_rx;

/* 回调：实现分别在 es8311_codec.c 和 audio_service.c。 */
void es8311_i2c_callback(i2c_master_callback_args_t * p_args);
void audio_i2s_callback(i2s_callback_args_t * p_args);

FSP_FOOTER
#endif /* AUDIO_DATA_H */
