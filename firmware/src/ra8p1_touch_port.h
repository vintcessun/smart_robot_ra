#ifndef RA8P1_TOUCH_PORT_H
#define RA8P1_TOUCH_PORT_H

#include <stddef.h>
#include <stdint.h>
#include "hal_data.h"
#include "touch_data.h"

fsp_err_t touch_port_init(void);
void touch_port_delay_ms(uint32_t delay_ms);

fsp_err_t touch_port_spi_write(uint8_t const * data, size_t length);
fsp_err_t touch_port_i2c_select(uint8_t address_7bit);
fsp_err_t touch_port_i2c_write(uint8_t const * data, size_t length, bool restart);
fsp_err_t touch_port_i2c_read(uint8_t * data, size_t length, bool restart);

fsp_err_t touch_port_pin_write(bsp_io_port_pin_t pin, bool high);
fsp_err_t touch_port_pin_output(bsp_io_port_pin_t pin, bool initial_high);
fsp_err_t touch_port_pin_input_pullup(bsp_io_port_pin_t pin);

void lcd_spi_callback(spi_callback_args_t * p_args);
void touch_i2c_callback(i2c_master_callback_args_t * p_args);

#endif
