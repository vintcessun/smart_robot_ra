#include <string.h>
#if 0 /* Touch/LCD application is intentionally disabled in the standalone USB-HS UVC test. */
#include "gt911.h"
#include "ra8p1_touch_port.h"

#define GT911_REG_PRODUCT_ID            (0x8140U)
#define GT911_REG_STATUS                (0x814EU)
#define GT911_REG_POINT1                (0x8150U)

static uint8_t s_address = GT911_PRIMARY_ADDR;

static fsp_err_t write_register(uint16_t reg, uint8_t const * data, size_t length)
{
    if (length > 32U)
    {
        return FSP_ERR_INVALID_SIZE;
    }

    uint8_t buffer[34];
    buffer[0] = (uint8_t) (reg >> 8);
    buffer[1] = (uint8_t) reg;
    if ((length > 0U) && (NULL != data))
    {
        memcpy(&buffer[2], data, length);
    }
    return touch_port_i2c_write(buffer, length + 2U, false);
}

static fsp_err_t read_register(uint16_t reg, uint8_t * data, size_t length)
{
    uint8_t address[2] = {(uint8_t) (reg >> 8), (uint8_t) reg};
    fsp_err_t err = touch_port_i2c_write(address, sizeof(address), true);
    if (FSP_SUCCESS != err)
    {
        return err;
    }
    return touch_port_i2c_read(data, length, false);
}

static fsp_err_t hardware_reset(uint8_t address_7bit)
{
#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_CTP_INT, true), FSP_ERR_ABORTED);
#else
    (void) address_7bit;
#endif
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_CTP_RST, true), FSP_ERR_ABORTED);
    touch_port_delay_ms(20U);

    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_CTP_RST, false), FSP_ERR_ABORTED);
#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_CTP_INT, false), FSP_ERR_ABORTED);
#endif
    touch_port_delay_ms(20U);

#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_CTP_INT,
                                                         GT911_ALTERNATE_ADDR == address_7bit),
                     FSP_ERR_ABORTED);
#endif
    touch_port_delay_ms(20U);
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_CTP_RST, true), FSP_ERR_ABORTED);
    touch_port_delay_ms(20U);
#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_write(PIN_CTP_INT, false), FSP_ERR_ABORTED);
#endif
    touch_port_delay_ms(50U);

#if GT911_USE_INT_PIN
    return touch_port_pin_input_pullup(PIN_CTP_INT);
#else
    return FSP_SUCCESS;
#endif
}

static void map_raw_to_screen(uint16_t raw_x, uint16_t raw_y, uint16_t * x, uint16_t * y)
{
#if LCD_ORIENTATION == 0
    *x = raw_x;
    *y = raw_y;
#elif LCD_ORIENTATION == 1
    *x = (uint16_t) (319U - ((raw_x > 319U) ? 319U : raw_x));
    *y = (uint16_t) (479U - ((raw_y > 479U) ? 479U : raw_y));
#elif LCD_ORIENTATION == 2
    *x = raw_y;
    *y = (uint16_t) (319U - ((raw_x > 319U) ? 319U : raw_x));
#else
    *x = (uint16_t) (479U - ((raw_y > 479U) ? 479U : raw_y));
    *y = raw_x;
#endif
}

fsp_err_t gt911_init(void)
{
    uint8_t product_id[4] = {0};
    s_address = GT911_PRIMARY_ADDR;
    FSP_ERROR_RETURN(FSP_SUCCESS == hardware_reset(s_address), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_i2c_select(s_address), FSP_ERR_ABORTED);

    fsp_err_t err = read_register(GT911_REG_PRODUCT_ID, product_id, sizeof(product_id));
    if (FSP_SUCCESS != err)
    {
        s_address = GT911_ALTERNATE_ADDR;
        FSP_ERROR_RETURN(FSP_SUCCESS == hardware_reset(s_address), FSP_ERR_ABORTED);
        FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_i2c_select(s_address), FSP_ERR_ABORTED);
        err = read_register(GT911_REG_PRODUCT_ID, product_id, sizeof(product_id));
    }

    if (FSP_SUCCESS != err)
    {
        return err;
    }

    return ('9' == product_id[0]) ? FSP_SUCCESS : FSP_ERR_INVALID_DATA;
}

fsp_err_t gt911_read(gt911_data_t * output)
{
    if (NULL == output)
    {
        return FSP_ERR_INVALID_POINTER;
    }
    memset(output, 0, sizeof(*output));

    uint8_t status = 0U;
    fsp_err_t err = read_register(GT911_REG_STATUS, &status, 1U);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    uint8_t count = status & 0x0FU;
    if (0U == (status & 0x80U))
    {
        return FSP_SUCCESS;
    }

    if ((0U == count) || (count > GT911_MAX_TOUCH))
    {
        uint8_t zero = 0U;
        (void) write_register(GT911_REG_STATUS, &zero, 1U);
        return FSP_SUCCESS;
    }

    output->count = count;
    output->pressed = true;
    for (uint8_t i = 0U; i < count; i++)
    {
        uint8_t point[4];
        uint16_t reg = (uint16_t) (GT911_REG_POINT1 + ((uint16_t) i * 8U));
        err = read_register(reg, point, sizeof(point));
        if (FSP_SUCCESS != err)
        {
            return err;
        }

        uint16_t raw_x = (uint16_t) (((uint16_t) point[1] << 8) | point[0]);
        uint16_t raw_y = (uint16_t) (((uint16_t) point[3] << 8) | point[2]);
        map_raw_to_screen(raw_x, raw_y, &output->x[i], &output->y[i]);
    }

    uint8_t zero = 0U;
    return write_register(GT911_REG_STATUS, &zero, 1U);
}
#endif
