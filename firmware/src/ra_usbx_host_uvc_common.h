/*
 * ra_usbx_host_uvc_common.h
 *
 *  Created on: 24-Nov-2022
 *      Author: chandrashekhar.d
 */

#ifndef RA_USBX_HOST_UVC_COMMON_H_
#define RA_USBX_HOST_UVC_COMMON_H_

#define ON                   (1U)
#define OFF                  (0U)
#define UX_ZERO              (0U)

#define BYTE_SIZE            (4U)

#define MEMPOOL_SIZE         (1024U*96)

#define JPEG_BUFFER_NUMBER   (2)
#define BUFFER_LEN           (2U)
#define UVC_VIDEO_PAYLOAD_HEADER_SIZE       (12)

/* Length of the header of each video data packet we send. */
#define VIDEO_PACKET_HEADER_LENGTH 22

#define CLASS_SPECIFIC_REQUEST   (1U)



#define USB_CAMERA_DEVICE_CONNECT_FLAG     ((ULONG)0x0001)
#define USB_CAMERA_DEVICE_REMOVED_FLAG     ((ULONG)0x0000)

#define ARR_EL_COUNT(array) (sizeof(array)/sizeof(array[0]))




#define EVENTFLAG_USB_DEVICE_INSERTED          (1U << 0)
#define EVENTFLAG_USB_DEVICE2_INSERTED         (1U << 1)
#define EVENTFLAG_USB_TRANSFER_REQUEST_DONE    (1U << 8)
#define EVENTFLAG_UVC_FRAME_DONE               (1U << 9)
#define EVENTFLAG_JPEG_DECODE_DONE             (1U << 10)

#define UVC_STREAM_HEADER_HEADERINFO_EOH       (1U << 7)
#define UVC_STREAM_HEADER_HEADERINFO_ERR       (1U << 6)
#define UVC_STREAM_HEADER_HEADERINFO_STI       (1U << 5)
#define UVC_STREAM_HEADER_HEADERINFO_RES       (1U << 4)
#define UVC_STREAM_HEADER_HEADERINFO_SCR       (1U << 3)
#define UVC_STREAM_HEADER_HEADERINFO_PTS       (1U << 2)
#define UVC_STREAM_HEADER_HEADERINFO_EOF       (1U << 1)
#define UVC_STREAM_HEADER_HEADERINFO_FID       (1U << 0)

#define UVC_JPEG_DATA_FLAG_SOF                 (1U << 2)
#define UVC_JPEG_DATA_FLAG_MID                 (1U << 1)
#define UVC_JPEG_DATA_FLAG_EOF                 (1U << 0)

/* 同时挂在 USBX 等时管道上的接收缓冲个数（每个 4096 字节，见
 * ra_usbx_host_uvc_camera_entry.c 的 g_uvc_transfer_buffers）。
 *
 * 原值 7 正好等于 USBX 那个环形队列的可用容量（UX_HOST_CLASS_VIDEO_
 * TRANSFER_REQUEST_COUNT 原为 8，可用 7），于是队列常满、23% 的重新入队
 * 直接失败，管道频繁跑空 —— 画面出条块，最后取流整个停住。详见
 * ux_host_class_video.h 里那段说明。
 *
 * 24 x 4096 = 96 KB，比原来的 28 KB 多 68 KB，这块板子余量足够。
 * 缓冲多 = 应用晚一点也不会让管道空掉，是治条块的关键。 */
#define MAX_NUM_BUFFERS  24

typedef struct uvc_stream_header_struct
{
    uint8_t bHeaderLength;
    uint8_t bmHeaderInfo;
    uint8_t dwPresentationTime[4];
    uint8_t scrSourceClock_SourceTimeClock[4];
    uint8_t scrSourceClock_SOFCounter[2];
} uvc_stream_header_t;

typedef struct jpeg_stream_struct
{
    void    * p_pointer;
    uint32_t  size;
    uint32_t  flag;
} jpeg_stream_t;


/* Function prototypes */
void ra_usbx_host_uvc_init(void);
void ra_usbx_host_uvc_un_init(void);
void uvc_err_status(void);

ULONG generic_to_usbx_format(ULONG generic_format);


#endif /* RA_USBX_HOST_UVC_COMMON_H_ */
