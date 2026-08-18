/* ES8311 音频实例，来自 tmp\es8311_startup_fix\hal_data.c 中已验证的配置。
 * 只保留本工程用得到的三组：IIC2 控制口、GPT2 音频时钟、SSIE0 全双工 + 两路 DTC。
 * （原文件里还有 WiFi SPI、SSIE1 的第二支麦克风、屏幕的 SCI4/SCI1，这版不用。） */
#include "audio_data.h"

iic_master_instance_ctrl_t g_es8311_i2c_ctrl;
const iic_master_extended_cfg_t g_es8311_i2c_cfg_extend =
{
    .timeout_mode    = IIC_MASTER_TIMEOUT_MODE_LONG,
    .timeout_scl_low = IIC_MASTER_TIMEOUT_SCL_LOW_ENABLED,
    /* PCLKB=62.5 MHz. Divider 16 and BRL/BRH=19 gives about 97.7 kHz
     * before rise/fall time, safely inside ES8311 standard-mode timing. */
    .clock_settings =
    {
        .cks_value  = 4,
        .brh_value  = 19,
        .brl_value  = 19,
        .sddl_value = 0,
        .dlcs_value = false,
    },
    .smbus_operation = false,
};
const i2c_master_cfg_t g_es8311_i2c_cfg =
{
    .channel        = 2,
    .rate           = I2C_MASTER_RATE_STANDARD,
    .slave          = 0x18,
    .addr_mode      = I2C_MASTER_ADDR_MODE_7BIT,
    .ipl            = 4,
    .rxi_irq        = VECTOR_NUMBER_IIC2_RXI,
    .txi_irq        = VECTOR_NUMBER_IIC2_TXI,
    .tei_irq        = VECTOR_NUMBER_IIC2_TEI,
    .eri_irq        = VECTOR_NUMBER_IIC2_ERI,
    .p_transfer_tx  = NULL,
    .p_transfer_rx  = NULL,
    .p_callback     = es8311_i2c_callback,
    .p_context      = NULL,
    .p_extend       = &g_es8311_i2c_cfg_extend,
};
const i2c_master_instance_t g_es8311_i2c =
{
    .p_ctrl = &g_es8311_i2c_ctrl,
    .p_cfg  = &g_es8311_i2c_cfg,
    .p_api  = &g_i2c_master_on_iic,
};

gpt_instance_ctrl_t g_audio_clock_ctrl;
const gpt_extended_cfg_t g_audio_clock_extend =
{
    .gtioca = {.output_enabled = true,  .stop_level = GPT_PIN_LEVEL_LOW},
    .gtiocb = {.output_enabled = false, .stop_level = GPT_PIN_LEVEL_LOW},
    .start_source          = GPT_SOURCE_NONE,
    .stop_source           = GPT_SOURCE_NONE,
    .clear_source          = GPT_SOURCE_NONE,
    .count_up_source       = GPT_SOURCE_NONE,
    .count_down_source     = GPT_SOURCE_NONE,
    .capture_a_source      = GPT_SOURCE_NONE,
    .capture_b_source      = GPT_SOURCE_NONE,
    .capture_a_ipl         = BSP_IRQ_DISABLED,
    .capture_b_ipl         = BSP_IRQ_DISABLED,
    .compare_match_c_ipl   = BSP_IRQ_DISABLED,
    .compare_match_d_ipl   = BSP_IRQ_DISABLED,
    .compare_match_e_ipl   = BSP_IRQ_DISABLED,
    .compare_match_f_ipl   = BSP_IRQ_DISABLED,
    .capture_a_irq         = FSP_INVALID_VECTOR,
    .capture_b_irq         = FSP_INVALID_VECTOR,
    .compare_match_c_irq   = FSP_INVALID_VECTOR,
    .compare_match_d_irq   = FSP_INVALID_VECTOR,
    .compare_match_e_irq   = FSP_INVALID_VECTOR,
    .compare_match_f_irq   = FSP_INVALID_VECTOR,
    .capture_filter_gtioca = GPT_CAPTURE_FILTER_NONE,
    .capture_filter_gtiocb = GPT_CAPTURE_FILTER_NONE,
    .p_pwm_cfg             = NULL,
    .gtior_setting.gtior   = 0U,
    .gtioca_polarity       = GPT_GTIOC_POLARITY_NORMAL,
    .gtiocb_polarity       = GPT_GTIOC_POLARITY_NORMAL,
};
const timer_cfg_t g_audio_clock_cfg =
{
    .mode = TIMER_MODE_PWM,
    /* Match the supplied ES8311 example's 384 Fs clock tree.  With the
     * 300 MHz GPT clock, 49 counts gives 6.122449 MHz MCLK.  SSIE /12 gives
     * 510.204 kHz BCLK and 15.944 kHz LRCK while preserving the exact
     * MCLK:BCLK:LRCK ratio of 384:32:1. */
    .period_counts     = 49U,
    .source_div        = TIMER_SOURCE_DIV_1,
    .duty_cycle_counts = 24U,
    /* RA8P1 SSIE internal AUDIO_CLK is hard-wired to GTIOC2A. */
    .channel           = 2,
    .cycle_end_ipl     = BSP_IRQ_DISABLED,
    .cycle_end_irq     = FSP_INVALID_VECTOR,
    .p_callback        = NULL,
    .p_context         = NULL,
    .p_extend          = &g_audio_clock_extend,
};
const timer_instance_t g_audio_clock =
{
    .p_ctrl = &g_audio_clock_ctrl,
    .p_cfg  = &g_audio_clock_cfg,
    .p_api  = &g_timer_on_gpt,
};

DTC_TRANSFER_INFO_ALIGNMENT transfer_info_t g_audio_i2s_tx_info = {0};
dtc_instance_ctrl_t g_audio_i2s_tx_ctrl;
const dtc_extended_cfg_t g_audio_i2s_tx_extend = {.activation_source = VECTOR_NUMBER_SSI0_TXI};
const transfer_cfg_t g_audio_i2s_tx_cfg =
{
    .p_info   = &g_audio_i2s_tx_info,
    .p_extend = &g_audio_i2s_tx_extend,
};
const transfer_instance_t g_audio_i2s_tx =
{
    .p_ctrl = &g_audio_i2s_tx_ctrl,
    .p_cfg  = &g_audio_i2s_tx_cfg,
    .p_api  = &g_transfer_on_dtc,
};

DTC_TRANSFER_INFO_ALIGNMENT transfer_info_t g_audio_i2s_rx_info = {0};
dtc_instance_ctrl_t g_audio_i2s_rx_ctrl;
const dtc_extended_cfg_t g_audio_i2s_rx_extend = {.activation_source = VECTOR_NUMBER_SSI0_RXI};
const transfer_cfg_t g_audio_i2s_rx_cfg =
{
    .p_info   = &g_audio_i2s_rx_info,
    .p_extend = &g_audio_i2s_rx_extend,
};
const transfer_instance_t g_audio_i2s_rx =
{
    .p_ctrl = &g_audio_i2s_rx_ctrl,
    .p_cfg  = &g_audio_i2s_rx_cfg,
    .p_api  = &g_transfer_on_dtc,
};

ssi_instance_ctrl_t g_audio_i2s_ctrl;
const ssi_extended_cfg_t g_audio_i2s_cfg_extend =
{
    .audio_clock   = SSI_AUDIO_CLOCK_INTERNAL,
    .bit_clock_div = SSI_CLOCK_DIV_12,
};
const i2s_cfg_t g_audio_i2s_cfg =
{
    /* 通道必须是 0：SSIE1 的收发中断不能同时开（FSP 模块约束），全双工只能用 0。 */
    .channel        = 0,
    .pcm_width      = I2S_PCM_WIDTH_16_BITS,
    .operating_mode = I2S_MODE_MASTER,
    .word_length    = I2S_WORD_LENGTH_16_BITS,
    .ws_continue    = I2S_WS_CONTINUE_ON,
    .p_callback     = audio_i2s_callback,
    .p_context      = NULL,
    .p_extend       = &g_audio_i2s_cfg_extend,
    .txi_irq        = VECTOR_NUMBER_SSI0_TXI,
    .rxi_irq        = VECTOR_NUMBER_SSI0_RXI,
    .int_irq        = VECTOR_NUMBER_SSI0_INT,
    /* 三个中断的优先级必须相同（FSP 模块约束）。 */
    .txi_ipl        = 4,
    .rxi_ipl        = 4,
    .idle_err_ipl   = 4,
    .p_transfer_tx  = &g_audio_i2s_tx,
    .p_transfer_rx  = &g_audio_i2s_rx,
};
const i2s_instance_t g_audio_i2s =
{
    .p_ctrl = &g_audio_i2s_ctrl,
    .p_cfg  = &g_audio_i2s_cfg,
    .p_api  = &g_i2s_on_ssi,
};
