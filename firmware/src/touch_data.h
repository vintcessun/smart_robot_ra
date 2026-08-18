/* 触摸屏链路的 FSP 实例声明（人工维护，见 touch_data.c 的说明）。 */
#ifndef TOUCH_DATA_H
#define TOUCH_DATA_H

#include <stdbool.h>
#include <stdint.h>
#include "bsp_api.h"
#include "r_spi_api.h"
#include "r_sci_b_spi.h"
#include "r_i2c_master_api.h"
#include "r_sci_b_i2c.h"
#include "vector_data.h"

FSP_HEADER

/* ST7796：CLK P514 / MOSI P714 / CS P515 / DC P402 / RST P511 */
extern const spi_instance_t     g_sci_spi4;
extern sci_b_spi_instance_ctrl_t g_sci_spi4_ctrl;
extern const spi_cfg_t          g_sci_spi4_cfg;

/* GT911：SCL P401 / SDA P400 / INT P006（IRQ11）/ RST 与 LCD 共用 P511 */
extern const i2c_master_instance_t g_i2c1;
extern sci_b_i2c_instance_ctrl_t   g_i2c1_ctrl;
extern const i2c_master_cfg_t      g_i2c1_cfg;

/* 回调实现在 ra8p1_touch_port.c。 */
void lcd_spi_callback(spi_callback_args_t * p_args);
void touch_i2c_callback(i2c_master_callback_args_t * p_args);

FSP_FOOTER
#endif /* TOUCH_DATA_H */
