#include "user_thread.h"
#include "common_utils.h"
#include "stdio.h"
#include "stdlib.h"
#include "ra_usbx_host_uvc_common.h"
#include "mr_transport.h"
#include "mr_video.h"
#include "mr_ctrl.h"
#include "audio_service.h"
#include "ui_thread_entry.h"
#include "motion.h"
#include "servo_bus.h"
#include "board_selftest.h"


/* 诊断开关：置 1 时**不给摄像头上电、不启 UVC 线程**。
 *
 * 为什么要这个：整块板 + USB 摄像头（HS，实测 2345 KB/s / 98 fps，是全系统最大
 * 的电流负载）+ DP83848 + ES8311 现在全挂在 JDBG 那一个 USB 口上供电
 * （硬件文档 03_hardware.adoc:190 写明 JLink-OB 的 Type-C 给核心板供 5V）。
 * 而实测现象正好是"轻载的东西还活着、重载的东西不工作"：
 *   · DP83848 上那颗独立晶振照常输出 50 MHz，但 PHY 本体不应答 MDIO
 *   · ES8311 的 LDO 输出（VDD33）撑得住 I2C 上拉，但 codec 不 ACK
 * 这是欠压/掉压的典型样子。把最大的负载摘掉再测一遍就能证实或证伪。
 *
 * 证实了的话解法是给 JUSB 口单独供电（全景照片里那个充电宝多半就是干这个的）。
 */
#define DIAG_NO_CAMERA (0)

/* 音频服务总开关，见下面 audio_service_start() 处的说明。 */
#ifndef AUDIO_SERVICE_ENABLE
 #define AUDIO_SERVICE_ENABLE (0)
#endif

extern TX_THREAD ra_usbx_host_uvc_camera;
/* User Thread entry function */
void user_thread_entry(void)
{
    /* TODO: add your own code here */
    UINT status  = 0;
    UINT tx_state;

#if DIAG_NO_CAMERA
    FSP_PARAMETER_NOT_USED(tx_state);
    APP_PRINT("\r\n[诊断模式] 摄像头不上电、UVC 线程不启动 —— "
              "这一版只用来看卸掉最大负载之后以太网和音频是否活过来\r\n");
    /* P407 保持低电平：JUSB 的 5V 开关关着，摄像头一点电都不吃。 */
    status = R_IOPORT_PinCfg(&g_ioport_ctrl,
                             BSP_IO_PORT_04_PIN_07,
                             IOPORT_CFG_DRIVE_HIGH |
                             IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                             IOPORT_CFG_PORT_OUTPUT_LOW);
    if (FSP_SUCCESS != status)
    {
        APP_PRINT("[诊断模式] P407 拉低失败: 0x%x\r\n", status);
    }
    /* 给电源一点时间稳下来再测 */
    tx_thread_sleep(500U);
#else
    /* CPKHMI-RA8P1 V1.0: P407 drives the external JUSB 5 V VBUS switch.
     * The generic EK pin configuration does not enable this board-specific
     * supply, so assert it before the USBX Host thread starts enumerating.
     *
     * 先拉低 300 ms 再拉高，给摄像头做一次真正的上电时序。暖复位（调试器的
     * reset、重新烧录）不会断 JUSB 的 5V，摄像头还保持着上一次的枚举状态，
     * USBX 再枚举就时成时不成 —— 实测反复复位之后
     * "USB Camera Device is Connect" 经常不出现，视频就停在 0 fps。 */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl,
                           BSP_IO_PORT_04_PIN_07,
                           IOPORT_CFG_DRIVE_HIGH |
                           IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_LOW);
    tx_thread_sleep(300U);

    status = R_IOPORT_PinCfg(&g_ioport_ctrl,
                             BSP_IO_PORT_04_PIN_07,
                             IOPORT_CFG_DRIVE_HIGH |
                             IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                             IOPORT_CFG_PORT_OUTPUT_HIGH);
    if (FSP_SUCCESS != status)
    {
        APP_PRINT("CPKHMI JUSB VBUS enable failed: 0x%x\r\n", status);
        __BKPT(0);
    }
    tx_thread_sleep(100U);
    APP_PRINT("[VBUS] P407 低 300ms -> 高；USBHS 摄像头已重新上电\r\n");

    status =  tx_thread_info_get(&ra_usbx_host_uvc_camera, TX_NULL, &tx_state, TX_NULL, TX_NULL, TX_NULL, TX_NULL, TX_NULL, TX_NULL);
    if (TX_SUCCESS != status)
    {
        /* error */
        __BKPT(0);
    }
    /* Check the UVC function thread state */
    if (TX_SUSPENDED == tx_state)
    {
        /* resume the Thread */
        tx_thread_resume(&ra_usbx_host_uvc_camera);
    }
    else
    {
        /*  Trap error */

        APP_PRINT(" tx_thread_resume(&ra_usbx_host_uvc_camera) = %d\r\n", tx_state);
    }
#endif

    /* 外接模块自检要在 mr_transport_init() 之前跑：那之后 RMAC 会接管
     * P414/P415，位翻转的 MDIO 就用不了了。 */
#if BOARD_SELFTEST_ENABLE
    board_selftest_run();
#endif

    /* 触摸屏先起来 —— 它和网络没有任何关系，不该跟着网络一起等。
     *
     * mr_transport_init() 里 DHCP 最长要等 40 秒，拿不到还要接着扫网段；
     * UI 排在它后面的时候，实测板子跑了一分多钟屏幕上一个像素都没画
     * （J-Link 读 s_ui_events_ready 一直是 0）。UI 线程优先级 12 比这个
     * 线程(18)高，启动后会立刻抢过去，但它 95% 时间在等 SPI 信号量，
     * 不会影响后面网络的初始化。
     *
     * 屏幕可能压根没接，所以它自己会重试、失败也不影响别人。 */
    fsp_err_t err = ui_thread_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("UI thread start failed: 0x%x\r\n", err);
    }


    /* 舵机总线也不依赖网络，同样放在网络前面 —— 这样即使以太网没通，
     * RTT 里也能看到 SCI8 有没有正常打开。它自带一个线程，收到命令才动总线。 */
    err = motion_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("Motion thread start failed: 0x%x\r\n", err);
    }

    /* 开机扫一遍舵机总线。
     *
     * **必须在 mr_transport_init() 之前、而且在本线程里同步跑完。** 原因是实测出来的：
     * 网线没插（更准确说是 DP83848 模块没有 50 MHz 参考时钟）时，NetX 起来之后
     * rmac_do_link() -> r_layer3_switch_update_etha_operation_mode() 会卡在
     * `FSP_HARDWARE_REGISTER_WAIT(EAMS_b.OPS, mode)` 这个**没有超时**的硬件等待上
     * （r_layer3_switch.c:1699）。那段代码跑在 NetX IP 线程、优先级 2，会把整块板
     * 压死 —— 优先级 16 的舵机线程一次都轮不到。
     *
     * 第一版把扫描放在舵机线程里，现象就是只打出"开始"那一行然后再无输出；
     * J-Link 挂起连采三次，PC 都在 0x02022476~0x0202247C 之间打转、SP/LR 不变。
     * 放到网络前面同步跑完，就跟以太网通不通彻底无关了。
     *
     * **2026-08-20 起默认关闭**，因为它已经完成使命了：那一轮用它把舵机从"只移植
     * 不实测"验到了真机 —— 10 个关节（id 11~15、21~25）连续 19 轮全部答话、
     * tx_err 恒 0，详见 hardware-test-log 第十三轮。
     *
     * 现在真接了舵机，开着它的代价是实打实的：开机先背靠背连发 20,000 个广播 LED
     * 控制包（会闪舵机自己的灯约 12 秒），再逐个 id 扫 20 轮，一共占住总线约 25 秒
     * 才轮到网络初始化。而且镜像余量已经很紧。
     *
     * 什么时候再打开：换了舵机接线/引脚、或者又出现"发了没反应"的时候，改成 1
     * 重烧一遍即可。判据看 RTT 里的 `在线个数` —— 只有它 >0 才算真有舵机答话，
     * tx/rx_bytes 涨都不算。 */
#ifndef SERVO_BOOT_SCAN
 #define SERVO_BOOT_SCAN (0)
#endif
#if SERVO_BOOT_SCAN
    (void) servo_bus_scan(1U, 30U, 20U);
#endif

    /* 网络必须最先起来：控制线程和音频线程都要往 socket 上发东西。 */
    UINT const net_status = mr_transport_init();
    if (NX_SUCCESS != net_status)
    {
        APP_PRINT("MR transport init failed: 0x%x\r\n", net_status);
        while (true)
        {
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND);
        }
    }

    /* 控制口先起来 —— 上位机靠这条线上的 PONG 才认得出这块板，
     * 认不出来就什么下行命令都不会发过来。 */
    err = mr_ctrl_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("MR control thread start failed: 0x%x\r\n", err);
    }

    /* 音频自带一个线程，内部按 MCLK -> codec -> SSI 的顺序初始化。
     * 它失败不该拖垮视频，所以只记一行日志继续走。 */
    /* 音频总开关。ES8311 那条链路曾经为了不干扰网络/摄像头的调试被关掉过
     * （喇叭出来是杂音，见 docs/hardware-test-log.md 第四轮）。现在回头查放音，
     * 必须打开—— 否则 audio_service.c 里的自检序列根本不会跑。
     * 要专心调网络的时候把上面那个宏改回 0 就行。 */
#if AUDIO_SERVICE_ENABLE
    err = audio_service_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("Audio service start failed: 0x%x\r\n", err);
    }
#else
    APP_PRINT("[配置] 音频已禁用（AUDIO_SERVICE_ENABLE=0）\r\n");
#endif

    /* 这个线程本身变成视频发送主循环。NetX 自己有更高优先级的 IP 线程，
     * UVC 采集也独立跑着，互不影响。 */
    mr_video_sender_run();
}
