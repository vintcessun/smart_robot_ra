/* 舵机总线（LX-16A / 幻尔总线舵机）的 FSP 实例：SCI8 当普通 UART 用。
 *
 * 和 ethernet_data.c / audio_data.c / touch_data.c 一样，是"看起来像 FSP 生成、
 * 实际人工维护"的文件。configuration.xml 里没有这个模块，Generate Project
 * Content 既生成不出来也会覆盖掉 —— 那两个 contentgen builder 已经从 .project
 * 里摘掉了。
 *
 * 引脚为什么是 P805/P806（2026-08-20 从 SCI6/P908/P909 搬过来）
 * ------------------------------------------------------------
 * ra_cfg.txt 里 P805 = "SCI8: TXD8"、P806 = "SCI8: RXD8"，而 **SCI8 全工程没有
 * 第二个使用者**（SCI1 被 GT911 触摸占着、SCI4 被 ST7796 屏幕占着）。
 *
 * 为什么从 P908/P909 搬走 —— 不是引脚不能用，是物理位置要命：
 * 扩展板正面那排排针丝印是 `906 307 908 909 907`，P908/P909 正好夹在 RMII 的
 * RXD0(P906) 和 RXD1(P907) 中间。2026-08-20 以太网两次断掉，根因都是碰这排排针
 * 把 RMII 收线带松了（现象：MDIO 读回 FFFF:FFFF、ip_rx 恒为 0，而发送侧
 * P306/P307/P310 在另一处，一根没事）。舵机线离开这排就没有这个耦合了。
 *
 * 两个脚原来在 EK 模板里是 GLCDC 的 LCD_TCON1/LCD_TCON0（并口屏），本工程屏幕走
 * SCI4 SPI，那套并口一个脚都没用，属于模板遗留。
 *
 * **接线前先确认板上的 SW4。** ra_cfg.txt 在这两个脚的备注栏里写的是
 * "See SW4 in manual" —— 板子上有个拨码开关会影响它们的走向，这一点软件看不出来，
 * 必须对着手册核一遍。
 *
 * 一并记下被排除的：P714/P715 是 SCI4 的 TXD4/RXD4，撞屏幕；
 * P001/P002/P003/P004/P514 在能力表里**没有任何 SCI 功能**，做不了 UART。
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
    .channel     = 8,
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
    .rxi_irq     = VECTOR_NUMBER_SCI8_RXI,
    .txi_irq     = VECTOR_NUMBER_SCI8_TXI,
    .tei_irq     = VECTOR_NUMBER_SCI8_TEI,
    .eri_irq     = VECTOR_NUMBER_SCI8_ERI,
};

const uart_instance_t g_servo_uart =
{
    .p_ctrl = &g_servo_uart_ctrl,
    .p_cfg  = &g_servo_uart_cfg,
    .p_api  = &g_uart_on_sci_b,
};
