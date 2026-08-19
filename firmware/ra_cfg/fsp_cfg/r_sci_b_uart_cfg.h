/* generated configuration header file - do not edit */
/*
 * 手工维护（configuration.xml 里没有这个模块，见 touch_data.c 的说明）。
 *
 * 选项全部按"够用就好"来关：舵机总线只是 115200 8N1 的半双工点名，
 * 每次一个 10 字节以内的包。DTC/FIFO/流控/RS485 一个都用不上，而镜像离
 * J-Link 能写的 160 KB 上限只剩几 KB（见 tools/flash.ps1 顶上的说明），
 * 每个关掉的选项都是实打实省下来的 flash。
 */
#ifndef R_SCI_B_UART_CFG_H_
#define R_SCI_B_UART_CFG_H_
#ifdef __cplusplus
extern "C" {
#endif

#define SCI_B_UART_CFG_PARAM_CHECKING_ENABLE (BSP_CFG_PARAM_CHECKING_ENABLE)

/* 收发都要：发命令、读位置。 */
#define SCI_B_UART_CFG_TX_ENABLE (1)
#define SCI_B_UART_CFG_RX_ENABLE (1)

/* 每包最多 10 字节，中断里逐字节收发绰绰有余，不值得为它配一路 DTC。 */
#define SCI_B_UART_CFG_DTC_SUPPORTED (0)

/* SCI6 有 FIFO，但用不上：舵机回复只有 8 字节，而且要尽快看到。 */
#define SCI_B_UART_CFG_FIFO_SUPPORT (0)

/* 半双工总线靠 BusLinker 自动换向，没有 RTS/CTS，也不是 RS485 DE 那套。 */
#define SCI_B_UART_CFG_FLOW_CONTROL_SUPPORT (0)

#ifdef __cplusplus
}
#endif
#endif /* R_SCI_B_UART_CFG_H_ */
