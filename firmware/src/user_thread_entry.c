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
#include "board_selftest.h"


extern TX_THREAD ra_usbx_host_uvc_camera;
/* User Thread entry function */
void user_thread_entry(void)
{
    /* TODO: add your own code here */
    UINT status  = 0;
    UINT tx_state;

    /* CPKHMI-RA8P1 V1.0: P407 drives the external JUSB 5 V VBUS switch.
     * The generic EK pin configuration does not enable this board-specific
     * supply, so assert it before the USBX Host thread starts enumerating. */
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
    APP_PRINT("[VBUS] P407 high; USBHS camera power enabled\r\n");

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

    /* 外接模块自检要在 mr_transport_init() 之前跑：那之后 RMAC 会接管
     * P414/P415，位翻转的 MDIO 就用不了了。 */
    board_selftest_run();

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
    fsp_err_t err = mr_ctrl_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("MR control thread start failed: 0x%x\r\n", err);
    }

    /* 音频自带一个线程，内部按 MCLK -> codec -> SSI 的顺序初始化。
     * 它失败不该拖垮视频，所以只记一行日志继续走。 */
    err = audio_service_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("Audio service start failed: 0x%x\r\n", err);
    }

    /* 触摸屏：屏幕可能压根没接，所以它自己会重试、失败也不影响别人。
     * 放在最后启动，让网络和音频先占住 CPU。 */
    err = ui_thread_start();
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("UI thread start failed: 0x%x\r\n", err);
    }

    /* 这个线程本身变成视频发送主循环。NetX 自己有更高优先级的 IP 线程，
     * UVC 采集也独立跑着，互不影响。 */
    mr_video_sender_run();
}
