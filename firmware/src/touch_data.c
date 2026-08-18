/* 触摸屏链路的 FSP 实例：SCI4 Simple SPI 驱 ST7796，SCI1 Simple I2C 驱 GT911。
 *
 * 和 ethernet_data.c / audio_data.c 一样，是"看起来像 FSP 生成、实际人工维护"
 * 的文件。configuration.xml 里没有这两个模块，Generate Project Content
 * 生成不出来也会覆盖掉 —— 那两个 contentgen builder 已经从 .project 里摘掉了。
 *
 * 数值原封不动来自已验证的 D:\RAProject\others\CPKHMI_RA8P1_TOUCH\ra_gen\hal_data.c。
 */
#include "touch_data.h"

sci_b_spi_instance_ctrl_t g_sci_spi4_ctrl;
const sci_b_spi_extended_cfg_t g_sci_spi4_cfg_extend =
{
    .clk_div = {.cks = 0, .brr = 6, .bgdm = 1}, /* 8.93 MHz */
    .clock_source      = (sci_b_spi_clock_source_t) 1,
    .rx_sampling_delay = SCI_B_SPI_RX_SAMPLING_DELAY_CYCLES_0,
    .tx_fifo_trigger   = SCI_B_SPI_TX_FIFO_TRIGGER_DISABLED,
};
const spi_cfg_t g_sci_spi4_cfg =
{
    .channel        = 4,
    .operating_mode = SPI_MODE_MASTER,
    .clk_phase      = SPI_CLK_PHASE_EDGE_EVEN,
    .clk_polarity   = SPI_CLK_POLARITY_LOW,
    .mode_fault     = SPI_MODE_FAULT_ERROR_DISABLE,
    .bit_order      = SPI_BIT_ORDER_MSB_FIRST,
    .p_transfer_tx  = NULL,
    .p_transfer_rx  = NULL,
    .p_callback     = lcd_spi_callback,
    .p_context      = NULL,
    .rxi_irq        = VECTOR_NUMBER_SCI4_RXI,
    .txi_irq        = VECTOR_NUMBER_SCI4_TXI,
    .tei_irq        = VECTOR_NUMBER_SCI4_TEI,
    .eri_irq        = VECTOR_NUMBER_SCI4_ERI,
    /* IPL 2 比音频(4)和以太网低。屏幕慢一点无所谓，音频欠载会有咔哒声。 */
    .rxi_ipl        = 2,
    .txi_ipl        = 2,
    .tei_ipl        = 2,
    .eri_ipl        = 2,
    .p_extend       = &g_sci_spi4_cfg_extend,
};
const spi_instance_t g_sci_spi4 =
{
    .p_ctrl = &g_sci_spi4_ctrl,
    .p_cfg  = &g_sci_spi4_cfg,
    .p_api  = &g_spi_on_sci_b,
};

sci_b_i2c_instance_ctrl_t g_i2c1_ctrl;
const sci_b_i2c_extended_cfg_t g_i2c1_cfg_extend =
{
    .clock_settings.bitrate_modulation = false,
    .clock_settings.brr_value          = 4,
    .clock_settings.clk_divisor_value  = 0,
    .clock_settings.mddr_value         = 255,
    .clock_settings.cycles_value       = 19,
    .clock_settings.snfr_value         = 1,
    /* PCLKB 62.5 MHz -> 实际 SCL 390 625 Hz */
    .clock_settings.clock_source       = SCI_B_I2C_CLOCK_SOURCE_PCLK,
};
const i2c_master_cfg_t g_i2c1_cfg =
{
    .channel       = 1,
    .rate          = I2C_MASTER_RATE_FAST,
    .slave         = 0x5D,
    .addr_mode     = I2C_MASTER_ADDR_MODE_7BIT,
    .p_transfer_tx = NULL,
    .p_transfer_rx = NULL,
    .p_callback    = touch_i2c_callback,
    .p_context     = NULL,
    /* SCI 的 Simple I2C 只用 TXI/TEI，没有独立的 RXI。 */
    .rxi_irq       = FSP_INVALID_VECTOR,
    .txi_irq       = VECTOR_NUMBER_SCI1_TXI,
    .tei_irq       = VECTOR_NUMBER_SCI1_TEI,
    .ipl           = 2,
    .p_extend      = &g_i2c1_cfg_extend,
};
const i2c_master_instance_t g_i2c1 =
{
    .p_ctrl = &g_i2c1_ctrl,
    .p_cfg  = &g_i2c1_cfg,
    .p_api  = &g_i2c_master_on_sci_b,
};
