#include "user_thread.h"
#include "common_utils.h"
#include "stdio.h"
#include "stdlib.h"
#include "ra_usbx_host_uvc_common.h"
#include "ethernet_camera.h"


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

    /* This thread becomes the Ethernet MJPEG sender.  NetX creates its own
     * higher-priority IP worker thread; UVC capture continues independently. */
    ethernet_camera_run();
}
