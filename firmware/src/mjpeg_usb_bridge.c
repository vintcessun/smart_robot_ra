#include "mjpeg_usb_bridge.h"
#include "bsp_api.h"
#include <string.h>

static uint8_t g_frame_buffers[2][MJPEG_BRIDGE_BUFFER_SIZE] BSP_ALIGN_VARIABLE(32);
static volatile int32_t g_ready_index = -1;
static volatile uint32_t g_ready_size;
static volatile uint32_t g_ready_id;
static volatile uint32_t g_ready_timestamp_ms;
static volatile uint32_t g_next_frame_id;
static volatile uint32_t g_transport_drops;
static uint32_t g_capture_index;
static uint32_t g_capture_size;

void mjpeg_bridge_reset_capture(void)
{
    g_capture_size = 0U;
}

bool mjpeg_bridge_append(void const * data, uint32_t size)
{
    if ((NULL == data) || (size > (MJPEG_BRIDGE_BUFFER_SIZE - g_capture_size)))
    {
        g_capture_size = 0U;
        g_transport_drops++;
        return false;
    }

    memcpy(&g_frame_buffers[g_capture_index][g_capture_size], data, size);
    g_capture_size += size;
    return true;
}

bool mjpeg_bridge_publish(uint32_t timestamp_ms)
{
    bool published = false;
    FSP_CRITICAL_SECTION_DEFINE;
    FSP_CRITICAL_SECTION_ENTER;
    if ((g_ready_index < 0) && (g_capture_size > 4U))
    {
        g_ready_size = g_capture_size;
        g_ready_id = ++g_next_frame_id;
        g_ready_timestamp_ms = timestamp_ms;
        g_ready_index = (int32_t) g_capture_index;
        g_capture_index ^= 1U;
        published = true;
    }
    else
    {
        g_transport_drops++;
    }
    g_capture_size = 0U;
    FSP_CRITICAL_SECTION_EXIT;
    return published;
}

bool mjpeg_bridge_claim(uint8_t const ** data, uint32_t * size, uint32_t * frame_id, uint32_t * timestamp_ms)
{
    bool ready = false;
    FSP_CRITICAL_SECTION_DEFINE;
    FSP_CRITICAL_SECTION_ENTER;
    if (g_ready_index >= 0)
    {
        *data = g_frame_buffers[g_ready_index];
        *size = g_ready_size;
        *frame_id = g_ready_id;
        *timestamp_ms = g_ready_timestamp_ms;
        ready = true;
    }
    FSP_CRITICAL_SECTION_EXIT;
    return ready;
}

void mjpeg_bridge_release(void)
{
    FSP_CRITICAL_SECTION_DEFINE;
    FSP_CRITICAL_SECTION_ENTER;
    g_ready_index = -1;
    FSP_CRITICAL_SECTION_EXIT;
}

uint32_t mjpeg_bridge_transport_drops(void)
{
    return g_transport_drops;
}
