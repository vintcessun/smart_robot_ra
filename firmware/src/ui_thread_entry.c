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

/* 12 KB。原来是 6 KB，够当时那版"画一张表情"用；现在屏幕上跑的是四个游戏，
 * 最深的一条路是华容道的"提示"按钮：
 *
 *     ui_thread_entry -> app_face_ui_run -> games_run -> puzzle_play
 *                     -> puzzle_hint -> search() 递归最深 32 层
 *
 * search() 的栈帧量出来是 96 字节（9 个寄存器 + sub sp,#60，见
 * arm-none-eabi-objdump -d src/game_puzzle_solver.o），32 层就是 3,072 字节，
 * 加上上面那串调用和 RTT 打印的局部缓冲，6 KB 只剩两千出头的余量 —— 而
 * ThreadX 默认不查栈溢出，真溢出了表现是莫名其妙的 HardFault，最难查的那一类。
 *
 * RAM 一点都不紧（1.9 MB 里用了 866 KB），多给 6 KB 是白送的。
 * 实际用了多少不用猜：ui_thread_stack_high_water() 量得出来。
 *
 * 具体的数在 ui_thread_entry.h（打印的地方要用），这里只取个短名字。 */
#define UI_THREAD_STACK_SIZE UI_THREAD_STACK_BYTES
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

/* 空闲栈的标记值。**这是 ThreadX 自己填的，不是我们填的**：
 * `tx_thread_create()` 里有一句
 *
 *     TX_MEMSET(stack_start, ((UCHAR) TX_STACK_FILL), stack_size);
 *
 * 把整块栈铺成 0xEF（tx_api.h:184），而且 tx_api.h:2160 明确禁止
 * `TX_DISABLE_STACK_FILLING`，所以这个填充是有保证的。
 *
 * 上一版这里自己染 0xA5A5A5A5，**染完就被 tx_thread_create 抹掉了** —— 于是
 * 扫描从第 0 个字就对不上，永远报"12288 / 12288 全用满"。烧到板子上第一次看
 * 日志就是这个数，一眼假。模拟器抓不到它：那边根本没有 ThreadX。 */
#define UI_STACK_FILL (0xEFEFEFEFUL)

uint32_t ui_thread_stack_high_water(void)
{
    /* 从栈底（数组开头，也就是**最深**处）往上找第一个被动过的字。
     *
     * 为什么要有这个：ThreadX 默认不查栈溢出，溢出的表现是莫名其妙的
     * HardFault ——「明明没改这块代码怎么就崩了」那一类。有了这个数，
     * "还剩多少"是量出来的，不是猜的。 */
    uint32_t untouched = 0U;
    while ((untouched < (UI_THREAD_STACK_SIZE / sizeof(ULONG))) &&
           (UI_STACK_FILL == (uint32_t) s_ui_stack[untouched]))
    {
        untouched++;
    }
    return (uint32_t) (UI_THREAD_STACK_SIZE - (untouched * sizeof(ULONG)));
}

fsp_err_t ui_thread_start(void)
{
    static bool s_started;
    if (s_started)
    {
        return FSP_SUCCESS;
    }

    /* 不用自己染色：tx_thread_create() 会把整块栈铺成 0xEF，见 UI_STACK_FILL。 */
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
