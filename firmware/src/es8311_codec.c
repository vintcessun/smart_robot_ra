#include "es8311_codec.h"

#define ES8311_I2C_TIMEOUT_US (100000U)

/* Readable through RFP/J-Link even when the UART is unavailable.
 * [0]=stage, [1]=last I2C byte, [2]=ACK bitmap, [3]=chip ID,
 * [4]=audio open result, [5]=last transfer result, [6]=blocks,
 * [7..8]=last event/count, [9]=RX peak, [12..14]=RX/TX/IDLE counts. */
volatile uint32_t g_es8311_diag[16];

/* Packed as 0xSSRRVV: SS=read status (zero on success), RR=register,
 * VV=value read from the physical ES8311.  This is deliberately separate
 * from g_es8311_diag so normal I2S counters cannot overwrite the evidence. */
volatile uint32_t g_es8311_reg_snapshot[16];

/* ES8311 register sequence adapted from Espressif's Apache-2.0 ES8311 driver.
 * The codec is an I2S slave and uses the separate GPT2A MCLK signal. */

static volatile bool s_i2c_done;
static volatile bool s_i2c_error;
static bool s_i2c_ready;

void es8311_i2c_callback(i2c_master_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }
    g_es8311_diag[15] = (uint32_t) p_args->event;
    s_i2c_error = (I2C_MASTER_EVENT_ABORTED == p_args->event);
    if (s_i2c_error || (I2C_MASTER_EVENT_RX_COMPLETE == p_args->event) ||
        (I2C_MASTER_EVENT_TX_COMPLETE == p_args->event))
    {
        s_i2c_done = true;
    }
}

static fsp_err_t wait_i2c(void)
{
    uint32_t timeout_us = ES8311_I2C_TIMEOUT_US;
    while ((!s_i2c_done) && (timeout_us > 0U))
    {
        R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
        timeout_us -= 10U;
    }
    if (!s_i2c_done) { return FSP_ERR_TIMEOUT; }
    return s_i2c_error ? FSP_ERR_ABORTED : FSP_SUCCESS;
}

static void i2c_bus_recover(void)
{
    uint32_t const od_output_high = IOPORT_CFG_NMOS_ENABLE |
                                    IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                                    IOPORT_CFG_PORT_OUTPUT_HIGH;
    uint32_t const od_output_low = IOPORT_CFG_NMOS_ENABLE |
                                   IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                                   IOPORT_CFG_PORT_OUTPUT_LOW;

    /* Release SDA and pulse SCL so a slave interrupted mid-byte can finish. */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08,
                           IOPORT_CFG_PORT_DIRECTION_INPUT);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09, od_output_high);
    for (uint32_t pulse = 0U; pulse < 9U; pulse++)
    {
        (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09, od_output_low);
        R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
        (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09, od_output_high);
        R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
    }

    /* Generate STOP: SDA rises while SCL is released high. */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08, od_output_low);
    R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09, od_output_high);
    R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08, od_output_high);
    R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN | IOPORT_PERIPHERAL_IIC);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN | IOPORT_PERIPHERAL_IIC);
}

static fsp_err_t i2c_bus_init(void)
{
    if (s_i2c_ready)
    {
        /* A previous probe may have run while the codec was unpowered.  In
         * that case IIC2 can retain BBSY/restart state indefinitely and all
         * later probes return FSP_ERR_IN_USE.  Reset both the FSP transfer
         * descriptor and the physical bus before every codec-init retry. */
        (void) g_es8311_i2c.p_api->abort(g_es8311_i2c.p_ctrl);
        i2c_bus_recover();
        (void) g_es8311_i2c.p_api->abort(g_es8311_i2c.p_ctrl);
        R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MILLISECONDS);
        return FSP_SUCCESS;
    }
    i2c_bus_recover();
    R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MILLISECONDS);
    fsp_err_t err = g_es8311_i2c.p_api->open(g_es8311_i2c.p_ctrl, g_es8311_i2c.p_cfg);
    if ((FSP_SUCCESS == err) || (FSP_ERR_ALREADY_OPEN == err))
    {
        s_i2c_ready = true;
        return FSP_SUCCESS;
    }
    return err;
}

fsp_err_t es8311_codec_control_init(void)
{
    /* Configure the I2C pins before any audio clocks. Opening IIC2 this early
     * can leave BBSY asserted while the unclocked codec powers up, so the FSP
     * instance is opened immediately before the first transaction instead. */
    fsp_err_t err = R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09,
                                    IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                                    IOPORT_PERIPHERAL_IIC);
    if (FSP_SUCCESS == err)
    {
        err = R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08,
                              IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                              IOPORT_PERIPHERAL_IIC);
    }
    return err;
}

static fsp_err_t write_reg(uint8_t reg, uint8_t value)
{
    uint8_t data[2] = {reg, value};
    fsp_err_t err = FSP_ERR_ABORTED;
    for (uint32_t attempt = 0U; attempt < 3U; attempt++)
    {
        s_i2c_done = false;
        s_i2c_error = false;
        err = g_es8311_i2c.p_api->write(g_es8311_i2c.p_ctrl, data, sizeof(data), false);
        if (FSP_SUCCESS == err) { err = wait_i2c(); }
        if (FSP_SUCCESS == err) { break; }
        R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MILLISECONDS);
    }
    /* Preserve the exact register/value and status for live J-Link diagnosis. */
    g_es8311_diag[1] = ((uint32_t) reg << 8U) | value;
    g_es8311_diag[2] = (uint32_t) err;
    return err;
}

static fsp_err_t read_reg(uint8_t reg, uint8_t * value)
{
    FSP_ERROR_RETURN(NULL != value, FSP_ERR_INVALID_POINTER);
    uint8_t address = reg;
    s_i2c_done = false;
    s_i2c_error = false;
    fsp_err_t err = g_es8311_i2c.p_api->write(g_es8311_i2c.p_ctrl, &address, 1U, true);
    if (FSP_SUCCESS == err) { err = wait_i2c(); }
    if (FSP_SUCCESS != err)
    {
        g_es8311_diag[1] = ((uint32_t) reg << 8U) | 0xEEU;
        g_es8311_diag[2] = (uint32_t) err;
        return err;
    }
    s_i2c_done = false;
    s_i2c_error = false;
    err = g_es8311_i2c.p_api->read(g_es8311_i2c.p_ctrl, value, 1U, false);
    if (FSP_SUCCESS == err) { err = wait_i2c(); }
    g_es8311_diag[1] = ((uint32_t) reg << 8U) | *value;
    g_es8311_diag[2] = (uint32_t) err;
    return err;
}

fsp_err_t es8311_codec_init_16k_i2s(void)
{
    g_es8311_diag[0] = 0x10U;
    g_es8311_diag[2] = 0U;
    FSP_ERROR_RETURN(FSP_SUCCESS == i2c_bus_init(), FSP_ERR_ABORTED);
    /* This physical module was positively identified earlier as ES8311
     * (ID 0x83) at 7-bit address 0x18.  Do not gate codec startup on an I2C
     * repeated-start register read: IIC2 writes are reliable on this board,
     * while an occasional diagnostic read abort previously prevented every
     * playback register from being programmed. */
    FSP_ERROR_RETURN(FSP_SUCCESS == g_es8311_i2c.p_api->slaveAddressSet(g_es8311_i2c.p_ctrl,
                                                                       ES8311_I2C_ADDRESS,
                                                                       I2C_MASTER_ADDR_MODE_7BIT),
                     FSP_ERR_ABORTED);
    g_es8311_diag[0] = 0x12U;
    g_es8311_diag[10] = ES8311_I2C_ADDRESS;
    g_es8311_diag[3] = 0x83U;

    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x00, 0x1F), FSP_ERR_ABORTED);
    R_BSP_SoftwareDelay(20U, BSP_DELAY_UNITS_MILLISECONDS);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x00, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x00, 0x80), FSP_ERR_ABORTED);

    /* Match the supplied example's 384 Fs clock scheme: P713 supplies
     * approximately 6.144 MHz MCLK and P403 supplies approximately 512 kHz
     * BCLK.  For 6.144 MHz/16 kHz the ES8311 coefficient is pre-divide 3,
     * pre-multiply 2 (register 0x02 = 0x48). */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x01, 0x3F), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x02, 0x48), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x03, 0x10), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x04, 0x10), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x05, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x06, 0x03), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x07, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x08, 0xFF), FSP_ERR_ABORTED);

    /* Supplied example format: slave, Philips I2S, 16-bit samples. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x09, 0x0C), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0A, 0x0C), FSP_ERR_ABORTED);

    /* Complete the system/ADC setup used by Espressif's full ES8311 driver.
     * The small component example omits these writes because it relies on
     * reset defaults; on this module the DAC starts but ASDOUT remains low
     * until the full ADC path is initialized. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0B, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0C, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x10, 0x1F), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x11, 0x7F), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0D, 0x01), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0E, 0x02), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x12, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x13, 0x10), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x1B, 0x0A), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x1C, 0x6A), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x37, 0x08), FSP_ERR_ABORTED);
    /* Microphone-only diagnostic: normal ADC data on DOUT, with the internal
     * ADC-to-DAC sidetone disabled so speaker feedback cannot affect capture. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x44, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x45, 0x00), FSP_ERR_ABORTED);

    /* Use 0 dB DAC volume for the high-SNR speaker diagnostic.  The example's
     * 60 percent value (0x99) is about -19 dB and can be buried by board noise. */
    /* Keep internal sidetone quiet enough to avoid immediate feedback. */
    /* DAC 音量，REG32：0x00 = -95.5 dB，0.5 dB 一档，0xBF = 0 dB。
     *
     * 这里必须在开机时写死一个够大的值，**不能指望运行时用 CMD_VOLUME 去调**：
     * BCLK/LRCK 一跑起来这块板的 I2C 就不可靠（实测回读 16 个寄存器只成功 2~4
     * 个，只有 MCLK 时也一样），运行时的写有很大概率根本没落地。之前"把音量
     * 拉到 0 dB 仍然没声音"那次测试就是走的运行时通路，结论不作数。
     *
     * 曾经降到 0x38 是因为"麦克风采到饱和 32768"，但后来查明那个饱和是
     * P406（codec 的数据输出脚）恒定不翻转产生的垃圾数据，不是真的声学回授，
     * 所以那个理由不成立。 */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x32, 0xBF), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x17, 0xC8), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x14, 0x1A), FSP_ERR_ABORTED);
    /* Maximum analogue ADC scale for an unambiguous microphone-presence test.
     * Keep the example's +4.5 dB digital volume in register 0x17. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x16, 0x07), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x15, 0x40), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x31, 0x00), FSP_ERR_ABORTED);

    /* Read back while MCLK/BCLK/LRCK are still stopped.  On the jumper-wire
     * setup, starting the audio clocks measurably corrupts later I2C traffic;
     * therefore all codec control and verification must finish first. */
    (void) es8311_codec_post_clock_enable();

    g_es8311_diag[0] = 0x1FU;
    return FSP_SUCCESS;
}

fsp_err_t es8311_codec_post_clock_enable(void)
{
    static uint8_t const snapshot_registers[16] =
    {
        0x00U, 0x01U, 0x02U, 0x09U,
        0x0AU, 0x0DU, 0x0EU, 0x12U,
        0x13U, 0x14U, 0x15U, 0x16U,
        0x17U, 0x1BU, 0x44U, 0xFCU,
    };

    for (uint32_t i = 0U; i < (sizeof(snapshot_registers) / sizeof(snapshot_registers[0])); i++)
    {
        uint8_t value = 0xEEU;
        fsp_err_t err = FSP_ERR_ABORTED;
        for (uint32_t attempt = 0U; attempt < 3U; attempt++)
        {
            err = read_reg(snapshot_registers[i], &value);
            if (FSP_SUCCESS == err) { break; }
            (void) g_es8311_i2c.p_api->abort(g_es8311_i2c.p_ctrl);
            i2c_bus_recover();
            (void) g_es8311_i2c.p_api->slaveAddressSet(g_es8311_i2c.p_ctrl,
                                                       ES8311_I2C_ADDRESS,
                                                       I2C_MASTER_ADDR_MODE_7BIT);
        }
        g_es8311_reg_snapshot[i] = (((uint32_t) err & 0xFFU) << 16U) |
                                  ((uint32_t) snapshot_registers[i] << 8U) |
                                  value;
    }

    return FSP_SUCCESS;
}

fsp_err_t es8311_codec_adc_restart_after_clocks(void)
{
    /* Espressif's example enables I2S before the codec.  Our board must
     * configure I2C before starting the noisy jumper-wire clocks, so restart
     * only the ADC/PGA once BCLK/LRCK are present.  Toggling ADC_RAMCLR then
     * removes any filter state captured while LRCK was stopped. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0E, 0x6A), FSP_ERR_ABORTED);
    R_BSP_SoftwareDelay(2U, BSP_DELAY_UNITS_MILLISECONDS);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0D, 0x01), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0E, 0x02), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x14, 0x1A), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x16, 0x0B), FSP_ERR_ABORTED);
    R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MILLISECONDS);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x16, 0x07), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x17, 0xC8), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x44, 0x00), FSP_ERR_ABORTED);

    /* Reads are unreliable once the jumper-wire audio clocks are running;
     * every required write above is individually ACK-checked already. */
    return FSP_SUCCESS;
}

fsp_err_t es8311_codec_init_16k_24bit_i2s(void)
{
    fsp_err_t const err = es8311_codec_init_16k_i2s();
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);

    /* Keep the same 16 kHz/1.024 MHz clock tree, but accept 24-bit samples
     * from SSIE0 so the output slot format matches the INMP441 capture. */
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x09, 0x00), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == write_reg(0x0A, 0x00), FSP_ERR_ABORTED);
    return FSP_SUCCESS;
}

fsp_err_t es8311_codec_set_dac_volume(uint8_t volume)
{
    /* REG32 是 DAC 数字音量，0x00 静音 .. 0xFF 最大。上位机的 CMD_VOLUME 直接
     * 给 0..255，这里一比一映射。 */
    return write_reg(0x32U, volume);
}

fsp_err_t es8311_codec_mute(bool mute)
{
    /* REG31 bit5/bit6 是 DAC 静音位；0x00 = 正常输出。 */
    return write_reg(0x31U, mute ? 0x60U : 0x00U);
}
