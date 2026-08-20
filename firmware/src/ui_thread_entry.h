/* 触摸屏线程。屏幕没接就自己让开，不影响音视频，见 .c 里的说明。 */
#ifndef UI_THREAD_ENTRY_H
#define UI_THREAD_ENTRY_H

#include <stdint.h>
#include "hal_data.h"

/* UI 线程的栈有多大。放在头里是为了让打印"用了多少/一共多少"的地方
 * （mr_ctrl.c）不用把这个数抄一遍。为什么是 12 KB 见 .c。 */
#define UI_THREAD_STACK_BYTES (12288U)

/* 建 UI 线程（优先级 12）并启动。 */
fsp_err_t ui_thread_start(void);

/* UI 线程的栈**历史最高**用了多少字节。
 *
 * 靠的是 ThreadX 自己在 tx_thread_create() 里把整块栈铺成的 0xEF：从最深处往回
 * 找第一个被动过的字。最深的一条路是华容道求提示时 IDA* 那 32 层递归 ——
 * ThreadX 默认不查栈溢出，溢出的表现是莫名其妙的 HardFault，所以这个数值得定期
 * 打出来看。 */
uint32_t ui_thread_stack_high_water(void);

#endif /* UI_THREAD_ENTRY_H */
