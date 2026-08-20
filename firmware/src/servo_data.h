/* 舵机总线的 FSP 实例声明（人工维护，见 servo_data.c 的说明）。 */
#ifndef SERVO_DATA_H
#define SERVO_DATA_H

#include <stdbool.h>
#include <stdint.h>
#include "bsp_api.h"
#include "r_uart_api.h"
#include "r_sci_b_uart.h"
#include "vector_data.h"

FSP_HEADER

/* LX-16A 总线：TXD8 = P805，RXD8 = P806（SCI8），115200 8N1。 */
extern const uart_instance_t     g_servo_uart;
extern sci_b_uart_instance_ctrl_t g_servo_uart_ctrl;
extern const uart_cfg_t          g_servo_uart_cfg;
extern sci_b_baud_setting_t      g_servo_uart_baud;

/* 回调实现在 servo_bus.c。 */
void servo_uart_callback(uart_callback_args_t * p_args);

FSP_FOOTER
#endif /* SERVO_DATA_H */
