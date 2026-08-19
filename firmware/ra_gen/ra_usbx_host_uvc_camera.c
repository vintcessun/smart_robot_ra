/* generated thread source file - do not edit */
#include "ra_usbx_host_uvc_camera.h"

TX_THREAD ra_usbx_host_uvc_camera;
                void ra_usbx_host_uvc_camera_create(void);
                static void ra_usbx_host_uvc_camera_func(ULONG thread_input);
                static uint8_t ra_usbx_host_uvc_camera_stack[0x5000] BSP_PLACE_IN_SECTION(BSP_UNINIT_SECTION_PREFIX ".stack.ra_usbx_host_uvc_camera") BSP_ALIGN_VARIABLE(BSP_STACK_ALIGNMENT);
                void tx_startup_err_callback(void * p_instance, void * p_data);
                void tx_startup_common_init(void);
usb_instance_ctrl_t g_basic0_ctrl;

#if !defined(NULL)
extern usb_descriptor_t NULL;
#endif
#define RA_NOT_DEFINED (1)
            const usb_cfg_t g_basic0_cfg =
            {
                .usb_mode  = USB_MODE_HOST,
                .usb_speed = USB_SPEED_HS,
                .module_number = 1,
                .type = USB_CLASS_HUVC,
#if defined(NULL)
                .p_usb_reg = NULL,
#else
                .p_usb_reg = &NULL,
#endif
                .usb_complience_cb = NULL,
#if defined(VECTOR_NUMBER_USBFS_INT)
                .irq       = VECTOR_NUMBER_USBFS_INT,
#else
                .irq       = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBFS_RESUME)
                .irq_r     = VECTOR_NUMBER_USBFS_RESUME,
#else
                .irq_r     = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBFS_FIFO_0)
                .irq_d0    = VECTOR_NUMBER_USBFS_FIFO_0,
#else
                .irq_d0    = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBFS_FIFO_1)
                .irq_d1    = VECTOR_NUMBER_USBFS_FIFO_1,
#else
                .irq_d1    = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBHS_USB_INT_RESUME)
                .hsirq     = VECTOR_NUMBER_USBHS_USB_INT_RESUME,
#else
                .hsirq     = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBHS_FIFO_0)
                .hsirq_d0  = VECTOR_NUMBER_USBHS_FIFO_0,
#else
                .hsirq_d0  = FSP_INVALID_VECTOR,
#endif
#if defined(VECTOR_NUMBER_USBHS_FIFO_1)
                .hsirq_d1  = VECTOR_NUMBER_USBHS_FIFO_1,
#else
                .hsirq_d1  = FSP_INVALID_VECTOR,
#endif
                .ipl       = (12),
                .ipl_r     = (12),
                .ipl_d0    = (12),
                .ipl_d1    = (12),
                .hsipl     = (12),
                .hsipl_d0  = (12),
                .hsipl_d1  = (12),
#if (BSP_CFG_RTOS == 0) && defined(USB_CFG_HMSC_USE)
                .p_usb_apl_callback = NULL,
#else
                .p_usb_apl_callback = NULL,
#endif
#if defined(NULL)
                .p_context = NULL,
#else
                .p_context = (void *) &NULL,
#endif
#if (RA_NOT_DEFINED == RA_NOT_DEFINED)
#else
                .p_transfer_tx = &RA_NOT_DEFINED,
#endif
#if (RA_NOT_DEFINED == RA_NOT_DEFINED)
#else
                .p_transfer_rx = &RA_NOT_DEFINED,
#endif
            };
#undef RA_NOT_DEFINED

/* Instance structure to use this module. */
const usb_instance_t g_basic0 =
{
    .p_ctrl        = &g_basic0_ctrl,
    .p_cfg         = &g_basic0_cfg,
    .p_api         = &g_usb_on_usb,
};


extern bool         g_fsp_common_initialized;
                extern uint32_t     g_fsp_common_thread_count;
                extern TX_SEMAPHORE g_fsp_common_initialized_semaphore;

                void ra_usbx_host_uvc_camera_create (void)
                {
                    /* Increment count so we will know the number of ISDE created threads. */
                    g_fsp_common_thread_count++;

                    /* Initialize each kernel object. */
                    

                    UINT err;
                    err = tx_thread_create(
                        &ra_usbx_host_uvc_camera,
                        (CHAR *)"RA8P1 USBX Host UVC",
                        ra_usbx_host_uvc_camera_func,
                        (ULONG) NULL,
                        &ra_usbx_host_uvc_camera_stack,
                        0x5000,
                        /* 优先级 14 -> 1（阈值同改）。
                         *
                         * USB 等时传输是这套系统里最硬的实时约束：7 x 4096 的接收缓冲在 2 MB/s
                         * 下只有 14 ms 余量，线程被抢占超过这个时间缓冲就空了，而等时传输**没有
                         * 重传**，丢了就是永久丢 —— 表现就是帧中段缺数据、画面下半损坏。
                         * NetX 的 IP 线程是优先级 2，视频满速时每秒上千个包，一直在抢占它。
                         * 视频晚几毫秒无所谓，采集晚几毫秒就是永久丢数据，所以采集必须排在前面。 */
                        14,
                        14,
                        1,
                        TX_DONT_START
                    );
                    if (TX_SUCCESS != err) {
                        tx_startup_err_callback(&ra_usbx_host_uvc_camera, 0);
                    }
                }

                static void ra_usbx_host_uvc_camera_func (ULONG thread_input) {
                    /* Not currently using thread_input. */
                    FSP_PARAMETER_NOT_USED(thread_input);

                    /* Initialize common components */
                    tx_startup_common_init();

                    /* Initialize each module instance. */
                    

                    /* Enter user code for this thread. */
                    ra_usbx_host_uvc_camera_entry();
                }
