#if 0 /* Touch/LCD application is intentionally disabled in the standalone USB-HS UVC test. */
#include "ra8p1_touch_port.h"
#include "board_config.h"

static volatile bool s_spi_done;
static volatile bool s_spi_error;
static volatile bool s_i2c_done;
static volatile bool s_i2c_error;

void lcd_spi_callback(spi_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }

    s_spi_error = (SPI_EVENT_TRANSFER_COMPLETE != p_args->event);
    s_spi_done = true;
}

void touch_i2c_callback(i2c_master_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }

    if ((I2C_MASTER_EVENT_TX_COMPLETE == p_args->event) ||
        (I2C_MASTER_EVENT_RX_COMPLETE == p_args->event))
    {
        s_i2c_error = false;
        s_i2c_done = true;
    }
    else if (I2C_MASTER_EVENT_ABORTED == p_args->event)
    {
        s_i2c_error = true;
        s_i2c_done = true;
    }
}

void touch_port_delay_ms(uint32_t delay_ms)
{
    R_BSP_SoftwareDelay(delay_ms, BSP_DELAY_UNITS_MILLISECONDS);
}

static fsp_err_t wait_flag(volatile bool * done, volatile bool * error, uint32_t timeout_ms)
{
    while ((!*done) && (timeout_ms > 0U))
    {
        touch_port_delay_ms(1U);
        timeout_ms--;
    }

    if (!*done)
    {
        return FSP_ERR_TIMEOUT;
    }

    return *error ? FSP_ERR_ABORTED : FSP_SUCCESS;
}

fsp_err_t touch_port_init(void)
{
    fsp_err_t err = LCD_SPI_INSTANCE.p_api->open(LCD_SPI_INSTANCE.p_ctrl, LCD_SPI_INSTANCE.p_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        return err;
    }

    err = TOUCH_I2C_INSTANCE.p_api->open(TOUCH_I2C_INSTANCE.p_ctrl, TOUCH_I2C_INSTANCE.p_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        return err;
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_DC, false), FSP_ERR_ABORTED);
#if LCD_USE_BLK_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_BLK, false), FSP_ERR_ABORTED);
#endif
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_CS, true), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_RST, true), FSP_ERR_ABORTED);
#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_input_pullup(PIN_CTP_INT), FSP_ERR_ABORTED);
#endif

    return FSP_SUCCESS;
}

fsp_err_t touch_port_spi_write(uint8_t const * data, size_t length)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    s_spi_done = false;
    s_spi_error = false;
    fsp_err_t err = touch_port_pin_write(PIN_LCD_CS, false);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    err = LCD_SPI_INSTANCE.p_api->write(LCD_SPI_INSTANCE.p_ctrl,
                                                   data,
                                                   (uint32_t) length,
                                                   SPI_BIT_WIDTH_8_BITS);
    if (FSP_SUCCESS != err)
    {
        (void) touch_port_pin_write(PIN_LCD_CS, true);
        return err;
    }

    err = wait_flag(&s_spi_done, &s_spi_error, LCD_SPI_TIMEOUT_MS);
    fsp_err_t cs_err = touch_port_pin_write(PIN_LCD_CS, true);
    return (FSP_SUCCESS == err) ? cs_err : err;
}

fsp_err_t touch_port_i2c_select(uint8_t address_7bit)
{
    return TOUCH_I2C_INSTANCE.p_api->slaveAddressSet(TOUCH_I2C_INSTANCE.p_ctrl,
                                                     address_7bit,
                                                     I2C_MASTER_ADDR_MODE_7BIT);
}

fsp_err_t touch_port_i2c_write(uint8_t const * data, size_t length, bool restart)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    s_i2c_done = false;
    s_i2c_error = false;
    fsp_err_t err = TOUCH_I2C_INSTANCE.p_api->write(TOUCH_I2C_INSTANCE.p_ctrl,
                                                    (uint8_t *) data,
                                                    (uint32_t) length,
                                                    restart);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    return wait_flag(&s_i2c_done, &s_i2c_error, TOUCH_I2C_TIMEOUT_MS);
}

fsp_err_t touch_port_i2c_read(uint8_t * data, size_t length, bool restart)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    s_i2c_done = false;
    s_i2c_error = false;
    fsp_err_t err = TOUCH_I2C_INSTANCE.p_api->read(TOUCH_I2C_INSTANCE.p_ctrl,
                                                   data,
                                                   (uint32_t) length,
                                                   restart);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    return wait_flag(&s_i2c_done, &s_i2c_error, TOUCH_I2C_TIMEOUT_MS);
}

fsp_err_t touch_port_pin_write(bsp_io_port_pin_t pin, bool high)
{
    return R_IOPORT_PinWrite(&g_ioport_ctrl, pin, high ? BSP_IO_LEVEL_HIGH : BSP_IO_LEVEL_LOW);
}

fsp_err_t touch_port_pin_output(bsp_io_port_pin_t pin, bool initial_high)
{
    uint32_t cfg = IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                   (initial_high ? IOPORT_CFG_PORT_OUTPUT_HIGH : IOPORT_CFG_PORT_OUTPUT_LOW);
    return R_IOPORT_PinCfg(&g_ioport_ctrl, pin, cfg);
}

fsp_err_t touch_port_pin_input_pullup(bsp_io_port_pin_t pin)
{
    return R_IOPORT_PinCfg(&g_ioport_ctrl,
                           pin,
                           IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
}
#endif
