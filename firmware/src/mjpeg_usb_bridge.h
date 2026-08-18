#ifndef MJPEG_USB_BRIDGE_H
#define MJPEG_USB_BRIDGE_H

#include <stdbool.h>
#include <stdint.h>

#define MJPEG_BRIDGE_WIDTH       (320U)
#define MJPEG_BRIDGE_HEIGHT      (240U)
#define MJPEG_BRIDGE_BUFFER_SIZE (256U * 1024U)

void mjpeg_bridge_reset_capture(void);
bool mjpeg_bridge_append(void const * data, uint32_t size);
bool mjpeg_bridge_publish(uint32_t timestamp_ms);
bool mjpeg_bridge_claim(uint8_t const ** data, uint32_t * size, uint32_t * frame_id, uint32_t * timestamp_ms);
void mjpeg_bridge_release(void);
uint32_t mjpeg_bridge_transport_drops(void);

#endif
