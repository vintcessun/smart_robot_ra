/* 舵机总线（LX-16A / 幻尔总线舵机）的 FSP 实例：SCI6 当普通 UART 用。
 *
 * 和 ethernet_data.c / audio_data.c / touch_data.c 一样，是"看起来像 FSP 生成、
 * 实际人工维护"的文件。configuration.xml 里没有这个模块，Generate Project
 * Content 既生成不出来也会覆盖掉 —— 那两个 contentgen builder 已经从 .project
 * 里摘掉了。
 *
 * 引脚为什么是 P908/P909
 * ----------------------
 * 从 ra_cfg.txt 的引脚能力表里挑的（SCI6: TXD6 = P301/P908，RXD6 = P302/P909）：
 *
 *   · SCI1 被 GT911 触摸占了，SCI4 被 ST7796 占了，SCI3 的 RXD 落在 P408（USB HS
 *     D+）和 P905（RMII REF50CK）上，两个都用着；SCI2 的引脚一组是 P406（SSIE0
 *     的 DO），另一组 P801/P802 是 OSPI 外部 flash，都不能碰；
 *   · **P908/P909 在 EK 的引脚表里压根没有条目**，也就是谁都没在用；
 *   · 扩展板正面那排排针上就印着 906 / 307 / 908 / 909 / 907，是引出来的。
 *
 * 备选是 P301（TXD6）/ P302（RXD6）—— 那两个在 EK 模板里是 SDRAM 的 DQ1/DQ0，
 * 本工程没用 SDRAM。真要换只改 pin_data.c 两行。
 *
 * 波特率不写死寄存器：R_SCI_B_UART_BaudCalculate() 按当前 PCLK 现算，见
 * servo_bus.c 的 servo_bus_init()。手抄一组 brr/cks 换个时钟树就错。
 */
#include "servo_data.h"

sci_b_uart_instance_ctrl_t g_servo_uart_ctrl;

/* Open 之前由 servo_bus_init() 用 BaudCalculate 填好。 */
sci_b_baud_setting_t g_servo_uart_baud;

const sci_b_uart_extended_cfg_t g_servo_uart_cfg_extend =
{
    .clock                = SCI_B_UART_CLOCK_INT,
    .rx_edge_start        = SCI_B_UART_START_BIT_FALLING_EDGE,
    .noise_cancel         = SCI_B_UART_NOISE_CANCELLATION_DISABLE,
    .p_baud_setting       = &g_servo_uart_baud,
    .rx_fifo_trigger      = SCI_B_UART_RX_FIFO_TRIGGER_MAX,
    .flow_control         = SCI_B_UART_FLOW_CONTROL_RTS,
    .flow_control_pin     = (bsp_io_port_pin_t) UINT16_MAX,
    .rs485_setting        =
    {
        .enable           = SCI_B_UART_RS485_DISABLE,
        .polarity         = SCI_B_UART_RS485_DE_POLARITY_HIGH,
        .assertion_time   = 1,
        .negation_time    = 1,
    },
    .delay_cycles         = 0,
};

const uart_cfg_t g_servo_uart_cfg =
{
    .channel     = 6,
    .data_bits   = UART_DATA_BITS_8,
    .parity      = UART_PARITY_OFF,
    .stop_bits   = UART_STOP_BITS_1,
    .p_callback  = servo_uart_callback,
    .p_context   = NULL,
    .p_extend    = &g_servo_uart_cfg_extend,
    .p_transfer_tx = NULL,
    .p_transfer_rx = NULL,
    .rxi_ipl     = 3,
    .txi_ipl     = 3,
    .tei_ipl     = 3,
    .eri_ipl     = 3,
    .rxi_irq     = VECTOR_NUMBER_SCI6_RXI,
    .txi_irq     = VECTOR_NUMBER_SCI6_TXI,
    .tei_irq     = VECTOR_NUMBER_SCI6_TEI,
    .eri_irq     = VECTOR_NUMBER_SCI6_ERI,
};

const uart_instance_t g_servo_uart =
{
    .p_ctrl = &g_servo_uart_ctrl,
    .p_cfg  = &g_servo_uart_cfg,
    .p_api  = &g_uart_on_sci_b,
};
