#include "usb_stream_thread.h"
#include "mjpeg_usb_bridge.h"
#include "ux_system.h"
#include <string.h>

#define DEVICE_FRAME_LENGTH_HIGH_SPEED (103U)
#define DEVICE_FRAME_LENGTH_FULL_SPEED (93U)
#define STRING_FRAMEWORK_LENGTH        (105U)
#define LANGUAGE_ID_FRAMEWORK_LENGTH   (2U)
#define STREAM_CHUNK_SIZE              (16U * 1024U)

typedef struct __attribute__((packed)) mjpeg_wire_header
{
    uint8_t  magic[4];
    uint16_t version;
    uint16_t header_size;
    uint32_t frame_id;
    uint32_t payload_size;
    uint32_t timestamp_ms;
    uint16_t width;
    uint16_t height;
} mjpeg_wire_header_t;

extern uint8_t g_device_framework_full_speed[];
extern uint8_t g_device_framework_hi_speed[];
extern uint8_t g_language_id_framework[];
extern uint8_t g_string_framework[];
extern uint32_t usb_peri_usbx_initialize(uint32_t dcd_io);
extern volatile bool g_usbx_core_ready;

static UX_SLAVE_CLASS_CDC_ACM_PARAMETER g_cdc_parameter;
static volatile UX_SLAVE_CLASS_CDC_ACM * gp_cdc;

static void cdc_activate(void * instance)
{
    gp_cdc = (UX_SLAVE_CLASS_CDC_ACM *) instance;
}

static void cdc_deactivate(void * instance)
{
    FSP_PARAMETER_NOT_USED(instance);
    gp_cdc = UX_NULL;
}

static UINT device_status_callback(ULONG status)
{
    FSP_PARAMETER_NOT_USED(status);
    return UX_SUCCESS;
}

static bool __attribute__((unused)) cdc_write_all(uint8_t const * data, uint32_t size)
{
    while ((size > 0U) && (UX_NULL != gp_cdc))
    {
        ULONG actual = 0U;
        ULONG request = (size > STREAM_CHUNK_SIZE) ? STREAM_CHUNK_SIZE : size;
        UINT status = ux_device_class_cdc_acm_write((UX_SLAVE_CLASS_CDC_ACM *) gp_cdc,
                                                     (UCHAR *) data, request, &actual);
        if ((UX_SUCCESS != status) || (0U == actual))
        {
            return false;
        }
        data += actual;
        size -= (uint32_t) actual;
    }
    return (0U == size);
}

static bool __attribute__((unused)) usb_fs_device_initialize(void)
{
    UINT status = ux_device_stack_initialize(g_device_framework_hi_speed,
                                              DEVICE_FRAME_LENGTH_HIGH_SPEED,
                                              g_device_framework_full_speed,
                                              DEVICE_FRAME_LENGTH_FULL_SPEED,
                                              g_string_framework,
                                              STRING_FRAMEWORK_LENGTH,
                                              g_language_id_framework,
                                              LANGUAGE_ID_FRAMEWORK_LENGTH,
                                              device_status_callback);
    if (UX_SUCCESS != status)
    {
        return false;
    }

    memset(&g_cdc_parameter, 0, sizeof(g_cdc_parameter));
    g_cdc_parameter.ux_slave_class_cdc_acm_instance_activate = cdc_activate;
    g_cdc_parameter.ux_slave_class_cdc_acm_instance_deactivate = cdc_deactivate;
    status = ux_device_stack_class_register(_ux_system_slave_class_cdc_acm_name,
                                             _ux_device_class_cdc_acm_entry,
                                             1U, 0U, &g_cdc_parameter);
    if (UX_SUCCESS != status)
    {
        return false;
    }

    status = usb_peri_usbx_initialize(R_USB_FS0_BASE);
    if (UX_SUCCESS != status)
    {
        return false;
    }

    return (FSP_SUCCESS == R_USB_Open(&g_basic_fs_ctrl, &g_basic_fs_cfg));
}

/* USB-FS CDC-ACM MJPEG stream thread. */
void usb_stream_thread_entry(void)
{
    /* The merged application transports frames over Ethernet.  Keep the
     * generated USB-FS thread object, but do not let the old CDC path claim
     * the same double-buffered MJPEG frames as Ethernet. */
    tx_thread_suspend(tx_thread_identify());
}
