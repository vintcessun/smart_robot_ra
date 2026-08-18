/* generated thread header file - do not edit */
#ifndef RA_USBX_HOST_UVC_CAMERA_H_
#define RA_USBX_HOST_UVC_CAMERA_H_
#include "bsp_api.h"
                #include "tx_api.h"
                #include "hal_data.h"
                #ifdef __cplusplus
                extern "C" void ra_usbx_host_uvc_camera_entry(void);
                #else
                extern void ra_usbx_host_uvc_camera_entry(void);
                #endif
#include "r_usb_basic.h"
#include "r_usb_basic_api.h"
#include "ux_api.h"
#include "ux_host_class_video.h"
FSP_HEADER
/* Basic on USB Instance. */
extern const usb_instance_t g_basic0;

/** Access the USB instance using these structures when calling API functions directly (::p_api is not used). */
extern usb_instance_ctrl_t g_basic0_ctrl;
extern const usb_cfg_t g_basic0_cfg;

#ifndef NULL
void NULL(void *);
#endif

#if 0 == BSP_CFG_RTOS
#ifndef NULL
void NULL(usb_callback_args_t *);
#endif
#endif

#if 2 == BSP_CFG_RTOS
#ifndef NULL
void NULL(usb_event_info_t *, usb_hdl_t, usb_onoff_t);
#endif
#endif
/** Printer Driver on USB Instance. */
FSP_FOOTER
#endif /* RA_USBX_HOST_UVC_CAMERA_H_ */
