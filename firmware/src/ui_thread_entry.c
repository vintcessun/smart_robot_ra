/* 触摸屏线程。
 *
 * 屏幕在这个工程里是"有则用之"的外设：接线固定但可能没插。所以这个线程
 * **绝不允许**在初始化失败时死循环或者 __BKPT —— 摄像头、以太网、ES8311
 * 三条线跟屏幕没有任何关系，屏幕缺席不该把整机拖下水。
 *
 * 探测不到就每 10 秒重试一次（插上去就自己起来），重试期间线程一直在睡。
 */
#include "ui_thread_entry.h"
#include "app_face_ui.h"
#include "common_utils.h"
#include "tx_api.h"

#define UI_THREAD_STACK_SIZE (6144U)
/* 12 = 低于 NetX IP(2)、音频(6)、控制口(10)，高于 USBX(14) 和视频发送(18)。
 *
 * 比视频高是安全的，前提是 ra8p1_touch_port.c 里的忙等已经换成信号量（已换）：
 * 换完之后 UI 线程 95% 时间在等信号量，占的是 SPI 总线不是 CPU。一次全屏填充
 * 480*320*2 = 300 KB @8.93 MHz 要 275 ms，但那 275 ms 里 CPU 是让出来的。 */
#define UI_THREAD_PRIORITY   (12U)

/* 探测不到屏幕时的重试间隔。 */
#define UI_RETRY_TICKS       (10U * TX_TIMER_TICKS_PER_SECOND)

static TX_THREAD s_ui_thread;
static ULONG     s_ui_stack[UI_THREAD_STACK_SIZE / sizeof(ULONG)];

static void ui_thread_entry(ULONG input)
{
    FSP_PARAMETER_NOT_USED(input);

    /* 让 USBX 那边的枚举先过去一点，避免开机瞬间几条总线一起挤。
     * 不再等网络 —— 屏幕和网络无关，user_thread 里已经把 UI 挪到
     * mr_transport_init() 之前启动了。 */
    tx_thread_sleep(300U);

    uint32_t attempt = 0U;
    for (;;)
    {
        attempt++;
        /* app_face_ui_run() 成功的话内部是死循环，不会返回。 */
        fsp_err_t const err = app_face_ui_run();

        APP_PRINT("UI: 触摸屏第 %lu 次启动失败 0x%x，%u 秒后重试"
                  "（屏幕没接的话这行会一直出现，不影响音视频）\r\n",
                  (unsigned long) attempt, err,
                  (unsigned) (UI_RETRY_TICKS / TX_TIMER_TICKS_PER_SECOND));
        tx_thread_sleep(UI_RETRY_TICKS);
    }
}

fsp_err_t ui_thread_start(void)
{
    static bool s_started;
    if (s_started)
    {
        return FSP_SUCCESS;
    }

    UINT const status = tx_thread_create(&s_ui_thread,
                                         (CHAR *) "UI touch",
                                         ui_thread_entry,
                                         0U,
                                         s_ui_stack,
                                         sizeof(s_ui_stack),
                                         UI_THREAD_PRIORITY,
                                         UI_THREAD_PRIORITY,
                                         1U,
                                         TX_AUTO_START);
    if (TX_SUCCESS != status)
    {
        return FSP_ERR_INTERNAL;
    }
    s_started = true;
    return FSP_SUCCESS;
}
