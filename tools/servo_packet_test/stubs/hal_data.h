/* 在电脑上编译 firmware/src/servo_bus.c 用的最小桩件。
 *
 * 舵机硬件还没接，能验的只有纯逻辑那几层：组包、校验和、回复组帧。这些桩件
 * 只提供 servo_bus.c 引用到的类型和符号，**不模拟任何行为** —— 需要行为的
 * 那几个（open/write/BaudCalculate）在 main.c 里给假实现。
 */
#ifndef HAL_DATA_H_STUB
#define HAL_DATA_H_STUB

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

typedef int32_t fsp_err_t;

#define FSP_SUCCESS              (0)
#define FSP_ERR_INTERNAL         (1)
#define FSP_ERR_NOT_OPEN         (2)
#define FSP_ERR_INVALID_ARGUMENT (3)
#define FSP_ERR_TIMEOUT          (4)
#define FSP_ERR_ABORTED          (5)
#define FSP_ERR_ALREADY_OPEN     (6)

#define FSP_PARAMETER_NOT_USED(p) ((void) (p))

/* ---- ThreadX ---- */
typedef unsigned int  UINT;
typedef unsigned long ULONG;
typedef long          LONG;
typedef char          CHAR;

#define TX_SUCCESS      (0U)
#define TX_NO_WAIT      (0UL)
#define TX_WAIT_FOREVER (0xFFFFFFFFUL)

typedef struct { unsigned long count; } TX_SEMAPHORE;

UINT  tx_semaphore_create(TX_SEMAPHORE * p, CHAR * name, ULONG initial);
UINT  tx_semaphore_get(TX_SEMAPHORE * p, ULONG wait);
UINT  tx_semaphore_put(TX_SEMAPHORE * p);
ULONG tx_time_get(void);
UINT  tx_thread_sleep(ULONG ticks);

/* ---- UART 接口 ---- */
typedef enum
{
    UART_EVENT_RX_COMPLETE = 0,
    UART_EVENT_TX_COMPLETE,
    UART_EVENT_RX_CHAR,
    UART_EVENT_ERR_PARITY,
    UART_EVENT_ERR_FRAMING,
    UART_EVENT_ERR_OVERFLOW,
    UART_EVENT_BREAK_DETECT,
    UART_EVENT_TX_DATA_EMPTY,
} uart_event_t;

typedef struct
{
    uint32_t     channel;
    uint32_t     data;
    uart_event_t event;
    void       * p_context;
} uart_callback_args_t;

typedef struct
{
    uint32_t baudrate_bits;
} sci_b_baud_setting_t;

typedef struct st_uart_api
{
    fsp_err_t (* open)(void * p_ctrl, void const * p_cfg);
    fsp_err_t (* write)(void * p_ctrl, uint8_t const * p_src, uint32_t bytes);
} uart_api_t;

typedef struct
{
    void       * p_ctrl;
    void const * p_cfg;
    uart_api_t const * p_api;
} uart_instance_t;

fsp_err_t R_SCI_B_UART_BaudCalculate(uint32_t baudrate, bool modulation,
                                     uint32_t error_x_1000,
                                     sci_b_baud_setting_t * const p_setting);

typedef struct { int dummy; } sci_b_uart_instance_ctrl_t;
typedef struct { int dummy; } uart_cfg_t;

extern const uart_instance_t g_servo_uart;
extern sci_b_baud_setting_t  g_servo_uart_baud;

/* ---- 日志 ---- */
#define APP_PRINT(...) printf(__VA_ARGS__)

#endif /* HAL_DATA_H_STUB */
