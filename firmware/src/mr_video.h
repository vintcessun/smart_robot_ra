/* MJPEG 整帧 -> MR v1 kind=1 分片 -> udp/8005。
 *
 * 取代原来的 ethernet_camera_run()：网络初始化搬到了 mr_transport.c，这里只剩
 * "从乒乓缓冲拿一帧、切片、发出去" 这一件事。
 */
#ifndef MR_VIDEO_H
#define MR_VIDEO_H

#include <stdbool.h>
#include <stdint.h>

/* 由 user_thread 调用，内部是死循环，不返回。 */
void mr_video_sender_run(void);

/* 控制口下发的两个开关（跨线程，用原子标志，不加锁）。 */
void mr_video_set_enabled(bool enabled);
void mr_video_set_divider(uint8_t divider);

#endif /* MR_VIDEO_H */
