#include "ra_usbx_host_uvc_camera.h"
#include "ux_api.h"
#include "ux_host_class_video.h"
#include "ra_usbx_host_uvc_common.h"
#include "mjpeg_usb_bridge.h"
#include "common_utils.h"



#define VIDEO_DATA_NX_PACKET_PTR_OFFSET (VIDEO_PACKET_HEADER_LENGTH - UVC_VIDEO_PAYLOAD_HEADER_SIZE)

#define BANDWIDTH_SEL    (1)

UINT ra_ux_host_uvc_usr_event_notification(ULONG event, UX_HOST_CLASS * host_class, VOID * instance);
VOID ra_ux_host_uvc_transfer_completion_callback(UX_TRANSFER *transfer_request);


static void set_video_transfer_callback_get_usb_camera_config(void);
static void set_video_parameters_start_video(void);

void ra_usbx_uvc_class_specific_req(void);



ULONG                   desired_frame_interval;
ULONG                   desired_format;
ULONG                   desired_resolution_x;
ULONG                   desired_resolution_y;
volatile ULONG                   completed_transfer_index;

ULONG   event_fvlaue;
ULONG   max_buffer_size;

/* Mem-pool size of 18k is required for USBX host-class pre-built libraries
 * and it is valid only if it with default USBX configurations. */
static uint32_t g_ux_uvc_pool_memory[MEMPOOL_SIZE / BYTE_SIZE];

UX_HOST_CLASS_VIDEO  *volatile gp_ra_ux_video_host_class;

typedef struct st_uvc_completed_buffer
{
    uint8_t index;
    ULONG   length;
} uvc_completed_buffer_t;

/* 传输完成通知从回调传给取流线程的环形队列。
 * 必须跟得上同时在飞的缓冲数（MAX_NUM_BUFFERS = 24）—— 原值 4 是配 7 个缓冲的，
 * 缓冲提上去之后这里不跟着提，回调一次多投几个就会溢出
 * （g_uvc_diag_queue_overflow_count 会涨），溢出等于把一整个已收到的
 * 传输块丢掉，画面同样出条块。 */
#define UVC_COMPLETION_QUEUE_LENGTH (32U)
static volatile uvc_completed_buffer_t g_uvc_completed[UVC_COMPLETION_QUEUE_LENGTH];
static volatile uint8_t g_uvc_completed_write;
static volatile uint8_t g_uvc_completed_read;
volatile uint32_t g_uvc_diag_callback_count;
volatile uint32_t g_uvc_diag_processed_count;
volatile uint32_t g_uvc_diag_queue_overflow_count;
volatile uint32_t g_uvc_diag_requeue_fail_count;
volatile uint32_t g_uvc_diag_last_add_status;
volatile uint32_t g_uvc_diag_last_length;
volatile uint32_t g_uvc_diag_recovery_count;
volatile uint32_t g_uvc_diag_soft_recovery_count;
/* 成功挂上去的缓冲总数。用来把"环形队列失步"从推断变成测量：
 * 稳态下应当恒有 add_count == callback_count + MAX_NUM_BUFFERS
 * （启动挂满 MAX_NUM_BUFFERS 个，之后每完成一个补一个）。
 * 差值就是漂移量，差多少格 end_index 就领先多少格。 */
volatile uint32_t g_uvc_diag_add_count;
/* 完成回调里按指针认不出缓冲的次数（原来的写法遇到这种情况会静默丢掉一个缓冲）。 */
volatile uint32_t g_uvc_diag_index_miss_count;
/* 进入 requeue_transfer 的次数，和 processed_count 对比找漏掉的分支。 */
volatile uint32_t g_uvc_diag_enter_requeue;
/* 环失步后做"中止+全量重挂"自愈的次数。 */
volatile uint32_t g_uvc_diag_resync_count;
/* 完成通知顺序和挂回顺序不一致的次数。 */
volatile uint32_t g_uvc_diag_out_of_order;
/* 完成顺序的轮转下标，认不出指针时用它兜底。 */
static volatile uint8_t g_uvc_next_complete;
volatile uint32_t g_uvc_diag_ring_start;
volatile uint32_t g_uvc_diag_ring_end;

ULONG g_frame_intervals[16];

uvc_stream_header_t    *p_uvc_stream_header;
jpeg_stream_t           jpeg_stream;

_Bool g_detach_attach;

extern TX_THREAD ra_usbx_host_uvc_uninit_init;

/* 分辨率必须选摄像头描述符里真有的那一档，随便填 USBX 会拒绝 Probe/Commit。
 * 这颗摄像头 MJPEG 一共 7 档（开机日志会全部打出来）：
 *   1920x1080@333333  1280x720@166666  1280x1024@333333
 *   640x480@83263     800x600@166666   1024x768@333333   320x240@82987
 * 间隔单位是 100 ns，83263 约等于 120 fps。 */
#define PIC_WIDTH                       (320U)
#define PIC_HEIGHT                      (240U)
/* 30 fps（间隔单位 100 ns）。
 *
 * **不要用描述符里那个 82987（= 120 fps）。** 那个帧率下 USBX 主机端跟不上，
 * 会在一帧的中间丢掉负载，而 EOF 照常到达 —— 于是拼出来的 JPEG 外壳是完整的
 * （FFD8 开头、FFD9 结尾、能解码成 320x240），中间却有洞：画面上面一小截正常、
 * 下面全是绿色乱块，解码器报 "extraneous bytes before marker 0xd9" 和
 * "bad Huffman code"。实测 378 帧全都是这样。
 *
 * 描述符里 320x240 只列了 82987 一个间隔，所以下面的
 * PIC_DESCRIPTOR_FRAME_INTERVAL 保持 82987 不动，让代码走"先按描述符选中
 * 格式和帧，再单独发一次 Probe/Commit 设真实帧率"那条兜底路径。 */
/* 24 fps = 416666 x 100ns。用户的底线帧率就是 24。
 *
 * 这颗摄像头 320x240 只登记了 82987（约 120 fps）一档，2.4 MB/s 的等时流
 * 在这条链路上撑不住 —— 每帧中段的包会丢，画面下半部缺数据。UVC 的
 * Probe/Commit 通常接受描述符里没登记的间隔，下面的
 * PIC_DESCRIPTOR_FRAME_INTERVAL 保持 82987，让代码走"先按描述符选中格式和帧，
 * 再单独 Probe/Commit 设真实帧率"那条兜底路径。
 * 判据看 g_uvc_frame_count 的增长速率，不能看 PC 端到达速率。 */
/* 实测这颗摄像头**不接受**描述符里没登记的间隔：设成 416666(24fps) 之后
 * g_uvc_frame_count 仍然按约 85 fps 增长，Probe/Commit 的兜底路径对它无效。
 * 所以只能用它登记的 82987（约 120 fps）。降帧率这条路在这颗摄像头上走不通，
 * 要降只能换一档描述符里真有的分辨率（1024x768@30fps 等）。 */
#define PIC_FRAME_INTERVAL              (82987U)
#define PIC_DESCRIPTOR_FRAME_INTERVAL   (82987U)


#define PIC_FORMAT              UX_HOST_CLASS_VIDEO_VS_FORMAT_MJPEG

ULONG buffer_index;
UCHAR *buffer_ptr[MAX_NUM_BUFFERS];
/* 每个传输缓冲的大小。
 *
 * **必须等于协商出来的等时 payload（这颗摄像头是 1024）。** 原来是 4096，
 * 于是一次传输完成时缓冲里装着好几个 UVC 包，而下面的解析只剥掉**第一个**包
 * 的 12 字节头，把后面那些包的头当成 JPEG 数据一起塞进帧里，同时也漏掉了
 * 它们各自的 EOF/FID 标志。实测 completed_length 出现过 2156 字节，
 * 正好说明一个缓冲里不止一个包。 */
/* 试过按协商 payload 设成 1024（想验证"一个缓冲里装多个 UVC 包"的猜想），
 * 结果一帧都出不来 —— 24 个缓冲只剩 24 KB 缓冲量、约 8 ms，太薄了。
 * 要真验证那个猜想，得同时把缓冲个数提到近百，而环长度提到 64 时又会整体变差，
 * 所以先退回 4096。这条线索记在 docs/hardware-test-log.md 里备查。 */
#define UVC_TRANSFER_BUFFER_BYTES (4096U)
/* 等时端点每个包的最大字节数（ux_host_class_video_max_payload_get 实测 1024）。
 * 一个 4096 的传输缓冲里就是按这个步长排着最多 4 个 UVC 包。 */
#define UVC_ISO_PACKET_BYTES      (1024U)
/* 采集侧整帧抽取：每 N 帧只认真收 1 帧。摄像头固定约 85 fps，
 * 3 -> 约 28 fps，高于底线 24 fps。 */
#define UVC_CAPTURE_DIVIDER       (3U)
static UCHAR g_uvc_transfer_buffers[MAX_NUM_BUFFERS][UVC_TRANSFER_BUFFER_BYTES] BSP_ALIGN_VARIABLE(32);
UINT packetno=0;
volatile ULONG g_uvc_frame_count;
volatile ULONG g_uvc_last_frame_size;
volatile ULONG g_uvc_dropped_frame_count;
volatile bool g_usbx_core_ready;
ULONG cnt=0;

static uint32_t jpeg_payload_through_eoi(uint8_t const * data, uint32_t size)
{
    for (uint32_t i = 1U; i < size; i++)
    {
        if ((0xFFU == data[i - 1U]) && (0xD9U == data[i]))
        {
            return i + 1U;
        }
    }
    return 0U;
}



#if (CLASS_SPECIFIC_REQUEST == 1)
/*UVC Class Specific request*/
static UX_HOST_CLASS_VIDEO_PARAMETER_CHANNEL       g_channel_parameter;
static UX_ENDPOINT                                *gp_control_endpoint;
static UX_TRANSFER                                *gp_transfer_request;
static UINT                                        g_streaming_interface;
static UCHAR                                      *gp_control_buffer;
static UX_CONFIGURATION                           *gp_configuration;
static UX_INTERFACE                               *gp_interface_ptr;

#endif

///* USBX Host event notification callback function */

UINT ra_ux_host_uvc_usr_event_notification(ULONG event, UX_HOST_CLASS * host_class, VOID * instance)
{
    UINT status = UX_HOST_CLASS_INSTANCE_UNKNOWN;
    FSP_PARAMETER_NOT_USED(host_class);

    /* Callback user function for the USBX Host Class CDC-ACM. */
    if (UX_DEVICE_INSERTION == event) /* Check if there is a device insertion. */
    {
        if (UX_SUCCESS == _ux_utility_memory_compare(_ux_system_host_class_video_name, host_class,
                                                     _ux_utility_string_length_get(_ux_system_host_class_hub_name) ))
        {


            gp_ra_ux_video_host_class = (UX_HOST_CLASS_VIDEO *)instance;

            APP_PRINT("\r\n USB Camera Device is Connect \r\n");
            tx_event_flags_set(&g_usb_camera_device_connected_event_flags0, USB_CAMERA_DEVICE_CONNECT_FLAG, TX_OR);
            g_detach_attach = true;

        }
    }
    else if (UX_DEVICE_REMOVAL == event) /* Check if there is a device removal. */
    {

        if (UX_SUCCESS == _ux_utility_memory_compare(_ux_system_host_class_video_name, host_class,
                                                     _ux_utility_string_length_get(_ux_system_host_class_hub_name)))
        {
            gp_ra_ux_video_host_class = NULL;
            APP_PRINT("\r\n USB Camera Device is Removed \r\n");
            tx_event_flags_set(&g_usb_camera_device_connected_event_flags0, USB_CAMERA_DEVICE_REMOVED_FLAG, TX_AND);
            g_detach_attach = false;
        }
    }
    else
    {
        ((void)0);
    }


    return status;
}

UX_HOST_CLASS_VIDEO_PARAMETER_CHANNEL channel;

///* RA USBX Host UVC entry function */
void ra_usbx_host_uvc_camera_entry(void)
{
    /* TODO: add your own code here */
    UINT    status;

    UCHAR    is_eof;
    ULONG    cur_frame = 0;
    ULONG    frame_bytes_sent = 0;
    uint32_t ms_start = 0U;
    uint32_t ms_cur;
    uint32_t total_transfer = 0;
    uint32_t total_bytes = 0;
    bool capture_active = false;
    uint8_t capture_fid = 0U;
    uint32_t requeue_attempts = 0U;
    uint32_t capture_frame_seq = 0U;
    bool skip_this_frame = false;

    g_detach_attach = false;


    /* ux_system_initialization */
    status = ux_system_initialize(g_ux_uvc_pool_memory, MEMPOOL_SIZE, UX_NULL, UX_ZERO);
    if (UX_SUCCESS != status)
    {
        __BKPT(0);
    }

    /* initialize the ra usbx host uvc */
    ra_usbx_host_uvc_init();
    g_usbx_core_ready = true;

    APP_PRINT("\r\n RA USBX Host UVC Initialization Completed \r\n");

    if(g_basic0_cfg.usb_speed == 2)
    {
        APP_PRINT("\r\n CPKHMI-RA8P1 USBX Host UVC: USB 2.0 HIGH-SPEED controller selected\r\n");
    }
    else
    {
        APP_PRINT("\r\n ERROR: USB Full-Speed controller selected; camera capture is intentionally blocked.\r\n");
        while (1)
        {
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND);
        }
    }

    /* Wait for USB camera device connection status. */
    tx_event_flags_get (&g_usb_camera_device_connected_event_flags0, USB_CAMERA_DEVICE_CONNECT_FLAG, TX_OR, &event_fvlaue, TX_WAIT_FOREVER);
    tx_thread_sleep(100);


    g_detach_attach = false;



    APP_PRINT("\r\n%s %d\r\n",__FUNCTION__,__LINE__);
    /* register the ra ux host uvc transfer completion callback and Get usb camera configurations */
    set_video_transfer_callback_get_usb_camera_config();

    /*Set video parameter and start video streaming */
    set_video_parameters_start_video();
    APP_PRINT("\r\n%s %d\r\n",__FUNCTION__,__LINE__);


    while (1)
    {
        tx_event_flags_get (&g_usb_camera_device_connected_event_flags0, USB_CAMERA_DEVICE_CONNECT_FLAG, TX_OR, &event_fvlaue, TX_WAIT_FOREVER);
        APP_PRINT("\r\n%s %d\r\n",__FUNCTION__,__LINE__);
        if (gp_ra_ux_video_host_class != NULL)
        {
            while (1)
            {
                uint8_t completed_index;
                ULONG completed_length;

                /* A buffer is safe to read only after its exact transfer
                 * request has completed. */
                UINT const semaphore_status = tx_semaphore_get(&g_uvc_transfer_complete,
                                                                TX_TIMER_TICKS_PER_SECOND / 2U);
                if (TX_SUCCESS != semaphore_status)
                {
                    /* An isochronous pipe can stop producing completions after
                     * a transient scheduling/USB error.  Keep Ethernet alive
                     * and recover the UVC alternate setting without requiring
                     * the user to unplug the camera. */
                    g_uvc_diag_recovery_count++;
                    capture_active = false;
                    frame_bytes_sent = 0U;
                    mjpeg_bridge_reset_capture();

                    {
                        FSP_CRITICAL_SECTION_DEFINE;
                        FSP_CRITICAL_SECTION_ENTER;
                        g_uvc_completed_read = 0U;
                        g_uvc_completed_write = 0U;
                        FSP_CRITICAL_SECTION_EXIT;
                    }
                    while (TX_SUCCESS == tx_semaphore_get(&g_uvc_transfer_complete, TX_NO_WAIT))
                    {
                        /* Drain completion notifications generated by abort. */
                    }

                    /* First try to restart the idle pipe without changing the
                     * interface alternate setting.  This avoids a blocking
                     * stop/start sequence for a transient lost completion. */
                    status = ux_host_class_video_transfer_buffer_add(
                        gp_ra_ux_video_host_class, buffer_ptr[0]);
                    if (UX_SUCCESS == status)
                    {
                        g_uvc_diag_add_count++;
                        g_uvc_diag_soft_recovery_count++;
                        continue;
                    }

                    g_uvc_diag_requeue_fail_count++;
                    g_uvc_diag_last_add_status = status;
                    (void) ux_host_class_video_stop(gp_ra_ux_video_host_class);
                    tx_thread_sleep(2U);

                    status = ux_host_class_video_start(gp_ra_ux_video_host_class);
                    if (UX_SUCCESS == status)
                    {
                        for (UINT recovery_buffer = 0U;
                             recovery_buffer < ARR_EL_COUNT(buffer_ptr);
                             recovery_buffer++)
                        {
                            status = ux_host_class_video_transfer_buffer_add(
                                gp_ra_ux_video_host_class, buffer_ptr[recovery_buffer]);
                            if (UX_SUCCESS != status)
                            {
                                g_uvc_diag_requeue_fail_count++;
                                g_uvc_diag_last_add_status = status;
                            }
                            else
                            {
                                g_uvc_diag_add_count++;
                            }
                        }
                    }
                    else
                    {
                        g_uvc_diag_requeue_fail_count++;
                        g_uvc_diag_last_add_status = status;
                    }
                    continue;
                }
                {
                    FSP_CRITICAL_SECTION_DEFINE;
                    FSP_CRITICAL_SECTION_ENTER;
                    if (g_uvc_completed_read == g_uvc_completed_write)
                    {
                        FSP_CRITICAL_SECTION_EXIT;
                        continue;
                    }
                    completed_index  = g_uvc_completed[g_uvc_completed_read].index;
                    completed_length = g_uvc_completed[g_uvc_completed_read].length;
                    g_uvc_completed_read = (uint8_t) ((g_uvc_completed_read + 1U) % UVC_COMPLETION_QUEUE_LENGTH);
                    FSP_CRITICAL_SECTION_EXIT;
                }
                g_uvc_diag_processed_count++;
                g_uvc_diag_last_length = completed_length;

                if (0U != completed_length)
                {
                    if (ms_start == 0U)
                    {
                        ms_start = (uint32_t) ((tx_time_get() * 1000UL) / TX_TIMER_TICKS_PER_SECOND);
                    }

                /* 一个传输缓冲里可能装着**多个** UVC 包。
                 *
                 * 等时端点协商出来的 payload 是 1024 字节，而我们的缓冲是 4096，
                 * 所以 USBX 一次完成会把好几个包按 1024 的步长排在缓冲里，
                 * 每个包各自带 12 字节头。原来的代码只把缓冲首地址当成一个包、
                 * 只剥掉第一个头，于是后面那些包的头被当作 JPEG 数据塞进帧里
                 * （帧长度还是对的，但内容从某处开始全乱 —— 实测就是上面一条
                 * 正常、下面全是彩色条块），而且它们各自的 EOF/FID 标志也丢了。
                 *
                 * 这里按 1024 的步长逐包解析。最后一个包可能不满，用剩余长度截断。 */
                for (uint32_t pkt_off = 0U; pkt_off < completed_length; pkt_off += UVC_ISO_PACKET_BYTES)
                {
                    uint32_t const pkt_len = ((completed_length - pkt_off) > UVC_ISO_PACKET_BYTES)
                                             ? UVC_ISO_PACKET_BYTES : (completed_length - pkt_off);
                    if (pkt_len < 2U)
                    {
                        break;
                    }
                    p_uvc_stream_header = (uvc_stream_header_t *) (buffer_ptr[completed_index] + pkt_off);
                    if (p_uvc_stream_header->bmHeaderInfo & UVC_STREAM_HEADER_HEADERINFO_ERR)
                    {
                        capture_active = false;
                        frame_bytes_sent = 0U;
                        mjpeg_bridge_reset_capture();
                        g_uvc_dropped_frame_count++;
                        /* 只跳过这一个包 —— 原来是 goto requeue_transfer，会把同一个缓冲里后面几个好包一起丢掉。 */
                        continue;
                    }

                    uint32_t const header_length = p_uvc_stream_header->bHeaderLength;
                    if ((header_length < 2U) || (header_length > pkt_len))
                    {
                        capture_active = false;
                        frame_bytes_sent = 0U;
                        mjpeg_bridge_reset_capture();
                        g_uvc_dropped_frame_count++;
                        continue;
                    }

                    jpeg_stream.p_pointer = buffer_ptr[completed_index] + pkt_off + header_length;
                    jpeg_stream.size      = pkt_len - header_length;

                    if (0 != jpeg_stream.size)
                    {
                        uint8_t const packet_fid =
                            (uint8_t) (p_uvc_stream_header->bmHeaderInfo & UVC_STREAM_HEADER_HEADERINFO_FID);
                        uint8_t const * payload = (uint8_t const *) jpeg_stream.p_pointer;
                        bool const is_sof = (jpeg_stream.size >= 2U) &&
                                            (0xFFU == payload[0]) && (0xD8U == payload[1]);
                        is_eof = !!(p_uvc_stream_header->bmHeaderInfo & UVC_STREAM_HEADER_HEADERINFO_EOF);

                        /* FID toggles for every new frame.  If it changes
                         * before EOF, discard the incomplete frame. */
                        if (capture_active && (packet_fid != capture_fid))
                        {
                            capture_active = false;
                            frame_bytes_sent = 0U;
                            mjpeg_bridge_reset_capture();
                            g_uvc_dropped_frame_count++;
                        }

                        if (is_sof)
                        {
                            if (capture_active && (frame_bytes_sent > 0U))
                            {
                                g_uvc_dropped_frame_count++;
                            }
                            mjpeg_bridge_reset_capture();
                            frame_bytes_sent = 0U;
                            capture_fid = packet_fid;
                            capture_active = true;

                            /* 采集侧的整帧抽取。
                             *
                             * 这颗摄像头 320x240 只有 82987（约 120 fps）一档，
                             * 不接受别的间隔（实测设 24 fps 无效，仍按 85 fps 出帧）。
                             * 2 MB/s 的等时流我们接不住，丢的是**帧内部**的包 ——
                             * EOF 照常到，于是发出去的是"外壳完整、中间有洞"的 JPEG，
                             * 画面下半部缺数据。
                             *
                             * 与其每一帧都收一半，不如**整帧整帧地丢**：只认真收
                             * 1/UVC_CAPTURE_DIVIDER 帧，被丢的那些连 memcpy 都省掉，
                             * 线程就有余力把要留的那一帧完整收下来。
                             * 85/3 ≈ 28 fps，高于底线 24 fps。 */
                            capture_frame_seq++;
                            skip_this_frame = (0U != (capture_frame_seq % UVC_CAPTURE_DIVIDER));
                        }

                        if (capture_active)
                        {
                            uint32_t append_size = jpeg_stream.size;
                            if (is_eof)
                            {
                                append_size = jpeg_payload_through_eoi(payload, jpeg_stream.size);
                                if (0U == append_size)
                                {
                                    capture_active = false;
                                    frame_bytes_sent = 0U;
                                    mjpeg_bridge_reset_capture();
                                    g_uvc_dropped_frame_count++;
                                    continue;
                                }
                            }

                            if (skip_this_frame)
                            {
                                /* 这一帧整帧丢掉：不 memcpy、不发布，只把 EOF 走完，
                                 * 好让 FID/边界状态保持正确。 */
                                if (is_eof)
                                {
                                    capture_active = false;
                                    frame_bytes_sent = 0U;
                                }
                                continue;
                            }

                            if (!mjpeg_bridge_append(payload, append_size))
                            {
                                capture_active = false;
                                frame_bytes_sent = 0U;
                                g_uvc_dropped_frame_count++;
                                continue;
                            }
                            frame_bytes_sent += append_size;

                            if (is_eof)
                            {
                                ms_cur = (uint32_t) ((tx_time_get() * 1000UL) / TX_TIMER_TICKS_PER_SECOND);
                                (void) mjpeg_bridge_publish(ms_cur);
                                cur_frame++;
                                total_transfer++;
                                total_bytes += frame_bytes_sent;
                                g_uvc_last_frame_size = frame_bytes_sent;
                                g_uvc_frame_count++;
                                capture_active = false;
                                frame_bytes_sent = 0U;
                            }
                        }
                    }
                }   /* 逐包循环结束 */
                }

requeue_transfer:
                /* 进入重新挂回的次数。稳态下必须等于 processed_count ——
                 * 每取出一个完成通知就必须挂回一个缓冲。两者的差就是漏掉的分支。 */
                g_uvc_diag_enter_requeue++;
                /* 连续失败计数：USBX 那个等时请求环会和现实失步，失步之后
                 * transfer_buffer_add 永远返回 UX_MEMORY_ARRAY_FULL，这个 do/while
                 * 就变成死循环 —— 实测取流线程就是这么卡死的。
                 *
                 * 实测证据（冻结时读板上计数器）：
                 *   enter_requeue == processed（每个完成通知都进了这里，没有漏分支）
                 *   真实在飞缓冲 = add_count - callback_count = 8
                 *   而环的索引却是 start+1 == end，判定为满
                 * 也就是说索引和现实差了三十多格。索引只由 add（推进 start）和
                 * 完成回调（推进 end）改动，两者本该 1:1，实测就是会漂。
                 *
                 * 与其继续追那几格是怎么漂的，这里用 USBX 自己提供的接口做自愈：
                 * ABORT_IN_PIPE 会中止所有已挂的请求并把两个索引**一起归零**
                 * （见 ux_host_class_video_ioctl.c），归零之后重新挂满所有缓冲，
                 * 环和现实就重新对齐了。 */
                requeue_attempts = 0U;
                do
                {
                    status = ux_host_class_video_transfer_buffer_add(gp_ra_ux_video_host_class,
                                                                      buffer_ptr[completed_index]);
                    if (status != UX_SUCCESS)
                    {
                        g_uvc_diag_requeue_fail_count++;
                        g_uvc_diag_last_add_status = status;
                        /* 把 USBX 那个环形队列的生产/消费指针记下来 —— 失败时只有
                         * 这两个数能说明是队列真的满了，还是消费端 end_index
                         * 卡住不再推进了（见 ux_host_class_video_transfer_request_callback.c：
                         * 端点状态一旦不是 PENDING 就直接 return，end_index 从此不动）。 */
                        if (NULL != gp_ra_ux_video_host_class)
                        {
                            g_uvc_diag_ring_start =
                                gp_ra_ux_video_host_class->ux_host_class_video_transfer_request_start_index;
                            g_uvc_diag_ring_end =
                                gp_ra_ux_video_host_class->ux_host_class_video_transfer_request_end_index;
                        }
                        tx_thread_sleep(1U);

                        /* 连续 20 次（约 20 ms）挂不上就认定环已失步，做一次
                         * 中止 + 全量重挂。20 ms 远长于正常的一次瞬时排队，
                         * 又远短于让管道饿死所需的时间。 */
                        requeue_attempts++;
                        if ((requeue_attempts >= 20U) && (NULL != gp_ra_ux_video_host_class))
                        {
                            requeue_attempts = 0U;
                            g_uvc_diag_resync_count++;

                            (void) _ux_host_class_video_ioctl(gp_ra_ux_video_host_class,
                                                              UX_HOST_CLASS_VIDEO_IOCTL_ABORT_IN_PIPE,
                                                              UX_NULL);

                            /* 中止之后在飞的传输全没了，我们自己的记账也要清干净：
                             * 完成环、信号量、以及采集中的半截帧。 */
                            capture_active = false;
                            frame_bytes_sent = 0U;
                            mjpeg_bridge_reset_capture();
                            {
                                FSP_CRITICAL_SECTION_DEFINE;
                                FSP_CRITICAL_SECTION_ENTER;
                                g_uvc_completed_read = 0U;
                                g_uvc_completed_write = 0U;
                                g_uvc_next_complete = 0U;
                                FSP_CRITICAL_SECTION_EXIT;
                            }
                            while (TX_SUCCESS == tx_semaphore_get(&g_uvc_transfer_complete, TX_NO_WAIT))
                            {
                                /* 丢掉中止过程中产生的完成通知。 */
                            }

                            for (uint32_t rb = 0U; rb < ARR_EL_COUNT(buffer_ptr); rb++)
                            {
                                if (UX_SUCCESS == ux_host_class_video_transfer_buffer_add(
                                        gp_ra_ux_video_host_class, buffer_ptr[rb]))
                                {
                                    g_uvc_diag_add_count++;
                                }
                            }
                            /* 重挂完就别再纠结这一个缓冲了，回到主循环等新的完成通知。 */
                            status = UX_SUCCESS;
                        }
                    }
                    else
                    {
                        g_uvc_diag_add_count++;
                    }
                } while ((status != UX_SUCCESS) && (NULL != gp_ra_ux_video_host_class));

                ms_cur = (uint32_t) ((tx_time_get() * 1000UL) / TX_TIMER_TICKS_PER_SECOND);
                if ((ms_cur - ms_start) >= 5000U && cur_frame > 0U)
                {
                    APP_PRINT("UVC-HS MJPEG: %u KB/s, %u fps, %ux%u, last=%u bytes, dropped=%u\r\n",
                              (total_bytes / 1024U) * 1000U / (ms_cur - ms_start),
                              total_transfer * 1000U / (ms_cur - ms_start),
                              PIC_WIDTH, PIC_HEIGHT, g_uvc_last_frame_size, g_uvc_dropped_frame_count);
                    ms_start = 0U;
                    total_transfer = 0U;
                    total_bytes = 0U;
                }
            }
        }
        else
        {
            tx_thread_sleep (100);
        }
    }

}



void ra_usbx_host_uvc_init(void)
{
    UINT status = UX_SUCCESS;

    // host stack initialization
    status = ux_host_stack_initialize (ra_ux_host_uvc_usr_event_notification);
    if (status != UX_SUCCESS)
    {
        uvc_err_status();
    }
    /*Start the USB module by calling open function */
    status = g_usb_on_usb.open(&g_basic0_ctrl, &g_basic0_cfg);
    if (status != UX_SUCCESS)
    {
        uvc_err_status();
    }
}

void ra_usbx_host_uvc_un_init(void)
{
    UINT status = UX_SUCCESS;

    /*Invoke host un-initializes function*/
    status = ux_host_stack_uninitialize();
    if (status != UX_SUCCESS)
    {
        uvc_err_status();
    }
    /*Stop the USB module by calling close function */
    status = g_usb_on_usb.close(&g_basic0_ctrl);
    if (status != UX_SUCCESS)
    {
        uvc_err_status();
    }

}
/* LED error indication */
void uvc_err_status(void)
{
    /* Error Indication */
    APP_PRINT("uvc error!\r\n");
    tx_thread_sleep(5);
}

VOID ra_ux_host_uvc_transfer_completion_callback(UX_TRANSFER *transfer_request)
{
    g_uvc_diag_callback_count++;
    g_uvc_diag_last_length = transfer_request->ux_transfer_request_actual_length;
    uint8_t buffer_index_found = MAX_NUM_BUFFERS;
    for (uint8_t i = 0U; i < MAX_NUM_BUFFERS; i++)
    {
        if (transfer_request->ux_transfer_request_data_pointer == buffer_ptr[i])
        {
            buffer_index_found = i;
            break;
        }
    }

    /* 认不出这个缓冲时**不能直接返回**。
     *
     * 原来的写法是：指针匹配不上就什么都不做。但 USBX 在调用我们之前**已经把
     * end_index 推进了**，而我们不入环、不发信号量，取流线程也就永远不会把这块
     * 缓冲重新挂回去 —— 每发生一次，在飞的缓冲就永久少一个。实测
     * add_count 比 (processed_count + MAX_NUM_BUFFERS) 少 17，在飞缓冲从 24 掉到
     * 4，管道越来越细：先是等时负载中途丢失（画面条块），掉到 0 就彻底冻死。
     *
     * 指针为什么会对不上：USBX 对等时传输会在传输过程中推进
     * ux_transfer_request_data_pointer，回来时它不再等于我们登记的缓冲首地址。
     *
     * 改法：USBX 是按提交顺序完成的，我们也按同样顺序重新挂回去，所以完成顺序
     * 就是缓冲的轮转顺序。匹配不上时退回用这个轮转下标，账就不会错。 */
    if (buffer_index_found >= MAX_NUM_BUFFERS)
    {
        g_uvc_diag_index_miss_count++;
        buffer_index_found = g_uvc_next_complete;
    }
    else if (buffer_index_found != g_uvc_next_complete)
    {
        /* 完成通知**乱序**了：我们按固定顺序把缓冲挂回去，完成顺序本该一致。
         * 不一致意味着取流线程会按错误顺序把 4 KB 的块拼进 JPEG —— 语法仍然
         * 合法（libjpeg 不报错），但画面是一条条错开的色带。 */
        g_uvc_diag_out_of_order++;
    }
    g_uvc_next_complete = (uint8_t) ((buffer_index_found + 1U) % MAX_NUM_BUFFERS);

    uint8_t const next = (uint8_t) ((g_uvc_completed_write + 1U) % UVC_COMPLETION_QUEUE_LENGTH);
    if (next != g_uvc_completed_read)
    {
        g_uvc_completed[g_uvc_completed_write].index  = buffer_index_found;
        g_uvc_completed[g_uvc_completed_write].length = transfer_request->ux_transfer_request_actual_length;
        g_uvc_completed_write = next;
        tx_semaphore_put(&g_uvc_transfer_complete);
    }
    else
    {
        g_uvc_diag_queue_overflow_count++;
    }
}




/* register the ra ux host uvc transfer completion callback and Get usb camera configurations*/
static void set_video_transfer_callback_get_usb_camera_config(void)
{

    /* Wait for USB camera device connection status. */
    tx_event_flags_get (&g_usb_camera_device_connected_event_flags0, USB_CAMERA_DEVICE_CONNECT_FLAG, TX_OR, &event_fvlaue, TX_WAIT_FOREVER);
    tx_thread_sleep(100);

    /* register the ra ux host uvc transfer completion callback*/
    ux_host_class_video_transfer_callback_set(gp_ra_ux_video_host_class, &ra_ux_host_uvc_transfer_completion_callback);
    tx_thread_sleep(100);



    APP_PRINT("\r\n Get usb camera configurations and Send to Video App \r\n");

    tx_thread_sleep(100);
    /* The verbose class-control dump is not required for streaming and fills
     * the small RTT buffer before negotiation diagnostics are printed. */
}


static void set_video_parameters_start_video(void)
{

    UINT status;
    UINT   i;


    while(true)
    {
        APP_PRINT("UVC descriptors: formats=%lu\r\n",
                  (unsigned long) gp_ra_ux_video_host_class->ux_host_class_video_number_formats);
        for (ULONG fi = 1U; fi <= gp_ra_ux_video_host_class->ux_host_class_video_number_formats; fi++)
        {
            UX_HOST_CLASS_VIDEO_PARAMETER_FORMAT_DATA fd = {0};
            fd.ux_host_class_video_parameter_format_requested = fi;
            UINT fd_status = _ux_host_class_video_format_data_get(gp_ra_ux_video_host_class, &fd);
            APP_PRINT(" fmt%lu st=%x subtype=%lu frames=%lu\r\n",
                      (unsigned long) fi, fd_status,
                      (unsigned long) fd.ux_host_class_video_parameter_format_subtype,
                      (unsigned long) fd.ux_host_class_video_parameter_number_frame_descriptors);
            if ((UX_SUCCESS == fd_status) &&
                (UX_HOST_CLASS_VIDEO_VS_FORMAT_MJPEG == fd.ux_host_class_video_parameter_format_subtype))
            {
                for (ULONG fri = 1U; fri <= fd.ux_host_class_video_parameter_number_frame_descriptors; fri++)
                {
                    UX_HOST_CLASS_VIDEO_PARAMETER_FRAME_DATA fr = {0};
                    fr.ux_host_class_video_parameter_frame_requested = fri;
                    UINT fr_status = _ux_host_class_video_frame_data_get(gp_ra_ux_video_host_class, &fr);
                    APP_PRINT("  frame%lu st=%x %lux%lu def=%lu type=%lu first=%lu\r\n",
                              (unsigned long) fri, fr_status,
                              (unsigned long) fr.ux_host_class_video_parameter_frame_width,
                              (unsigned long) fr.ux_host_class_video_parameter_frame_height,
                              (unsigned long) fr.ux_host_class_video_parameter_default_frame_interval,
                              (unsigned long) fr.ux_host_class_video_parameter_frame_interval_type,
                              (unsigned long) ((UX_SUCCESS == fr_status) ?
                                  _ux_utility_long_get(fr.ux_host_class_video_parameter_frame_intervals) : 0U));
                }
            }
        }
//        desired_format = UX_HOST_CLASS_VIDEO_VS_FORMAT_UNCOMPRESSED;//UX_HOST_CLASS_VIDEO_VS_FORMAT_MJPEG;

//        desired_resolution_x = 320;
//        desired_resolution_y = 240;
//        desired_frame_interval = 333333;
        desired_format = PIC_FORMAT;
        desired_resolution_x = PIC_WIDTH;
        desired_resolution_y = PIC_HEIGHT;
        desired_frame_interval = PIC_FRAME_INTERVAL;
        APP_PRINT("\r\n video parameters:\r\n Desired_format = %d.\r\n Resolution X = %d.\r\n Resolution Y = %d. \r\n Frame interval = %d. \r\n",
                desired_format, desired_resolution_x, desired_resolution_y, desired_frame_interval);
        /* Set video parameters. */
        status = ux_host_class_video_frame_parameters_set(gp_ra_ux_video_host_class,
                                                          desired_format,
                                                          desired_resolution_x,
                                                          desired_resolution_y,
                                                          desired_frame_interval);
        if ((UX_SUCCESS != status) &&
            (PIC_FRAME_INTERVAL != PIC_DESCRIPTOR_FRAME_INTERVAL))
        {
            /* USBX rejects discrete intervals not listed in the frame
             * descriptor. Select the advertised format/frame first, then
             * let channel_start issue a real Probe/Commit for 30 fps. */
            status = ux_host_class_video_frame_parameters_set(gp_ra_ux_video_host_class,
                                                              desired_format,
                                                              desired_resolution_x,
                                                              desired_resolution_y,
                                                              PIC_DESCRIPTOR_FRAME_INTERVAL);
            if (UX_SUCCESS == status)
            {
                gp_ra_ux_video_host_class->ux_host_class_video_current_frame_interval =
                    PIC_FRAME_INTERVAL;
            }
        }
        if(status != UX_SUCCESS)
        {
            APP_PRINT ("failed to set video parameters: 0x%x\n", status);
        }

        /* Find out the maximum memory buffer size for the video configuration
         * set above. */
        max_buffer_size = ux_host_class_video_max_payload_get(gp_ra_ux_video_host_class);
        APP_PRINT ("\r\n Max Pay load Get: %d\r\n", max_buffer_size);


#if(BANDWIDTH_SEL)
        {
            /* Start the channel. */

            /* Setting these to zero is a hack since we're mixing old and new APIs (new API does this and is required for reads). */
            gp_ra_ux_video_host_class -> ux_host_class_video_transfer_request_start_index = 0;
            gp_ra_ux_video_host_class -> ux_host_class_video_transfer_request_end_index = 0;

            channel.ux_host_class_video_parameter_format_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_format;
            channel.ux_host_class_video_parameter_frame_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame;
            channel.ux_host_class_video_parameter_frame_interval_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame_interval;
            channel.ux_host_class_video_parameter_channel_bandwidth_selection = 1024;

            status = _ux_host_class_video_ioctl(gp_ra_ux_video_host_class, UX_HOST_CLASS_VIDEO_IOCTL_CHANNEL_START, &channel);
            if(status)
            {

                APP_PRINT ("failed to start video: 0x%x\n", status);
                status = _ux_host_class_video_ioctl(gp_ra_ux_video_host_class, UX_HOST_CLASS_VIDEO_IOCTL_CHANNEL_STOP, &channel);
                tx_thread_sleep(10);
                continue;
            }
            else
            {
                break;
            }

        }

#else
        {
            status = ux_host_class_video_start(gp_ra_ux_video_host_class);
            if (status != UX_SUCCESS)
            {

                APP_PRINT("failed to start video: 0x%x\n", status);

                status = ux_host_class_video_stop(gp_ra_ux_video_host_class);
                if (status)
                {
                    APP_PRINT ("failed to stop channel: 0x%x\n", status);
                }
                /* Setting these to zero is a hack since we're mixing old and new APIs (new API does this and is required for reads). */
                gp_ra_ux_video_host_class -> ux_host_class_video_transfer_request_start_index = 0;
                gp_ra_ux_video_host_class -> ux_host_class_video_transfer_request_end_index = 0;

                channel.ux_host_class_video_parameter_format_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_format;
                channel.ux_host_class_video_parameter_frame_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame;
                channel.ux_host_class_video_parameter_frame_interval_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame_interval;
                channel.ux_host_class_video_parameter_channel_bandwidth_selection = 1024;

                status = _ux_host_class_video_ioctl(gp_ra_ux_video_host_class, UX_HOST_CLASS_VIDEO_IOCTL_CHANNEL_START, &channel);
                if(status)
                {

                    APP_PRINT ("failed to start video: 0x%x\n", status);
                    status = _ux_host_class_video_ioctl(gp_ra_ux_video_host_class, UX_HOST_CLASS_VIDEO_IOCTL_CHANNEL_STOP, &channel);
                    tx_thread_sleep(10);
                    continue;
                }

            }
            else
            {
                break;
            }
        }
#endif
    }

    /* Clear semaphore to zero; this ensures that while reading transfer requests, we don't trick ourselves into thinking we read one. */
    for(i = 0; i < (UINT)ARR_EL_COUNT(buffer_ptr); i++)
        tx_semaphore_get(&g_uvc_transfer_complete, 100);

    completed_transfer_index = 0;
    g_uvc_completed_read = 0U;
    g_uvc_completed_write = 0U;
    for (i = 0U; i < ARR_EL_COUNT(buffer_ptr); i++)
    {
        buffer_ptr[i] = &g_uvc_transfer_buffers[i][0];
    }
    APP_PRINT ("Video Streaming Started, negotiated payload=%lu...\r\n ",
               (unsigned long) ux_host_class_video_max_payload_get(gp_ra_ux_video_host_class));

    /* 把 USBX 那个等时请求环的两个索引强行对齐到 0 —— **这一步是必须的**。
     *
     * 环是这么用的：ux_host_class_video_transfer_buffer_add() 推进
     * start_index（生产），完成回调 _ux_host_class_video_transfer_request_callback()
     * 推进 end_index（消费），而 add 判满的条件是 start+1 == end。
     *
     * 问题出在启动次序上：ux_host_class_video_start() 会把两个索引清零，但
     * **清零之前已经提交给硬件的那些传输，它们的完成回调是在清零之后才到的**，
     * 每来一个 end_index 就前进一格，却没有任何 add 与之配对。上面那段
     * "drain 信号量" 又把这些完成通知丢掉了，所以应用也不会补回来。
     * 结果 end 永久领先 start，最终 start+1 == end 恒成立 ——
     * 之后每一次 add 都返回 UX_MEMORY_ARRAY_FULL，取流彻底死掉。
     *
     * 实测（J-Link 直读活着的结构体，偏移取自 DWARF）：
     *   开机 20 秒   start=22 end=24
     *   再过 25 秒   start=37 end=38   <- 写指针落到读指针后面
     *   再过 25 秒   start=37 end=38   <- 一格没动，冻死
     * 对应的应用侧计数是 requeue_fail 一路涨到 39 万次、错误码全是 0x1A。
     *
     * 在这里清零是安全的：此刻管道里一个我们自己的传输都还没提交
     * （下面那个 for 才提交），而清零之前的残留完成通知刚被 drain 掉。 */
    gp_ra_ux_video_host_class->ux_host_class_video_transfer_request_start_index = 0;
    gp_ra_ux_video_host_class->ux_host_class_video_transfer_request_end_index   = 0;

    /* Send all of our transfer requests to USBX. */
    for (i = 0; i < ARR_EL_COUNT(buffer_ptr); i++)
    {
        status = _ux_host_class_video_transfer_buffer_add(gp_ra_ux_video_host_class, buffer_ptr[i]);
        if (status != UX_SUCCESS)
        {
            APP_PRINT ("failed to add buffer using ux_host_class_video_transfer_buffer_add API:\n");
        }
        else
        {
            g_uvc_diag_add_count++;
        }
    }


}



void ra_usbx_uvc_class_specific_req(void)
{

#if (CLASS_SPECIFIC_REQUEST == 1)
    UINT status;
    UINT uvc_specific_req[6] = {(UINT)UX_HOST_CLASS_VIDEO_GET_INFO,(UINT)UX_HOST_CLASS_VIDEO_GET_CUR,(UINT)UX_HOST_CLASS_VIDEO_GET_MIN,(UINT)UX_HOST_CLASS_VIDEO_GET_MAX,(UINT)UX_HOST_CLASS_VIDEO_GET_RES,(UINT)0};

    /* Get current parameters from the video instance.  */
    g_channel_parameter.ux_host_class_video_parameter_format_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_format;
    g_channel_parameter.ux_host_class_video_parameter_frame_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame;
    g_channel_parameter.ux_host_class_video_parameter_frame_interval_requested = gp_ra_ux_video_host_class -> ux_host_class_video_current_frame_interval;
    g_channel_parameter.ux_host_class_video_parameter_channel_bandwidth_selection = 0;

    /* We found the alternate setting for the sampling values demanded, now we need
        to search its container.  */
    gp_configuration =        gp_ra_ux_video_host_class -> ux_host_class_video_streaming_interface -> ux_interface_configuration;
    gp_interface_ptr =        gp_configuration -> ux_configuration_first_interface;

    /* We need to get the default control endpoint transfer request pointer.  */
    gp_control_endpoint =  &gp_ra_ux_video_host_class -> ux_host_class_video_device -> ux_device_control_endpoint;
    gp_transfer_request =  &gp_control_endpoint -> ux_endpoint_transfer_request;

    /* Get the interface number of the video streaming interface.  */
    g_streaming_interface =  gp_ra_ux_video_host_class -> ux_host_class_video_streaming_interface -> ux_interface_descriptor.bInterfaceNumber;

    /* Scan all interfaces.  */
    while (gp_interface_ptr != UX_NULL)
    {

        /* We search for both the right interface and alternate setting.  */
        if ((gp_interface_ptr -> ux_interface_descriptor.bInterfaceNumber == g_streaming_interface) &&
                (gp_interface_ptr -> ux_interface_descriptor.bAlternateSetting == 0))
        {

            /* We have found the right interface/alternate setting combination
               The stack will select it for us.  */
            status =  _ux_host_stack_interface_setting_select(gp_interface_ptr);

            /* If the alternate setting for the streaming interface could be selected, we memorize it.  */
            if (status == UX_SUCCESS)
            {

                /* Memorize the interface.  */
                gp_ra_ux_video_host_class -> ux_host_class_video_streaming_interface =  gp_interface_ptr;

                /* There is no endpoint for the alternate setting 0.  */
                gp_ra_ux_video_host_class -> ux_host_class_video_isochronous_endpoint = UX_NULL;

            }
        }

        /* Move to next interface.  */
        gp_interface_ptr =  gp_interface_ptr -> ux_interface_next_interface;
    }



    /* Need to allocate memory for the control_buffer.  */
    gp_control_buffer =  _ux_utility_memory_allocate(UX_SAFE_ALIGN, UX_CACHE_SAFE_MEMORY, UX_HOST_CLASS_VIDEO_PROBE_COMMIT_LENGTH);
    if (gp_control_buffer != UX_NULL)
    {

        *(gp_control_buffer + UX_HOST_CLASS_VIDEO_PROBE_COMMIT_FORMAT_INDEX) = (UCHAR)g_channel_parameter.ux_host_class_video_parameter_format_requested;
        *(gp_control_buffer + UX_HOST_CLASS_VIDEO_PROBE_COMMIT_FRAME_INDEX) = (UCHAR)g_channel_parameter.ux_host_class_video_parameter_frame_requested;

        _ux_utility_long_put(gp_control_buffer + UX_HOST_CLASS_VIDEO_PROBE_COMMIT_FRAME_INTERVAL,
                g_channel_parameter.ux_host_class_video_parameter_frame_interval_requested);

        APP_PRINT ("\r\n VideoStreaming Interface Control Selectors \r\n");
        for (UINT i = 0; (0U != uvc_specific_req[i]); i++)
        {
            /* Create a transfer request for the SET_CUR_buffer request.  */
            gp_transfer_request -> ux_transfer_request_data_pointer =      gp_control_buffer;
            if(i == 0)
            {
                gp_transfer_request -> ux_transfer_request_requested_length =  1;
                APP_PRINT("GET_INFO Request: \r\n");
            }
            else
            {
                if(i == 1)
                {
                    APP_PRINT("GET_CUR Request: \r\n");
                }else if (i == 2)
                {
                    APP_PRINT("GET_MIN Request: \r\n");
                }
                else if (i == 3)
                {
                    APP_PRINT("GET_MAX Request: \r\n");
                }
                else
                {
                    APP_PRINT("GET_RES Request:\r\n");
                }
                gp_transfer_request -> ux_transfer_request_requested_length = UX_HOST_CLASS_VIDEO_PROBE_COMMIT_LENGTH;
            }
            gp_transfer_request -> ux_transfer_request_function =          uvc_specific_req[i];
            gp_transfer_request -> ux_transfer_request_type =              UX_REQUEST_IN | UX_REQUEST_TYPE_CLASS | UX_REQUEST_TARGET_INTERFACE;
            gp_transfer_request -> ux_transfer_request_value =             UX_HOST_CLASS_VIDEO_VS_PROBE_CONTROL << 8;
            gp_transfer_request -> ux_transfer_request_index =             g_streaming_interface;

            /* Send request to HCD layer.  */
            status =  _ux_host_stack_transfer_request(gp_transfer_request);
            if (status == UX_SUCCESS)
            {

                for (ULONG j = 0; j < gp_transfer_request -> ux_transfer_request_requested_length; j++)
                {
                    APP_PRINT ("0X%x ",*(gp_control_buffer+j));
                }
                APP_PRINT("\r\n");
                tx_thread_sleep(100);

            }
            else
            {
                APP_PRINT ("ux_host_stack_transfer_request failed \r\n");
            }

            tx_thread_sleep(100);

        }

        APP_PRINT ("\r\nExposure Time (Absolute) Control \r\n");
        for (UINT i = 0; (0U != uvc_specific_req[i]); i++)
        {
            /* Create a transfer request for the GET_INFO request.  */
            gp_transfer_request -> ux_transfer_request_data_pointer =      gp_control_buffer;
            if (i == 0)
            {
                gp_transfer_request -> ux_transfer_request_requested_length =  1;
                APP_PRINT("GET_INFO Request: \r\n");
            }
            else
            {
                if(i == 1)
                {
                    APP_PRINT("GET_CUR Request: \r\n");
                }else if (i == 2)
                {
                    APP_PRINT("GET_MIN Request: \r\n");
                }
                else if (i == 3)
                {
                    APP_PRINT("GET_MAX Request: \r\n");
                }
                else
                {
                    APP_PRINT("GET_RES Request: \r\n");
                }
                gp_transfer_request -> ux_transfer_request_requested_length =  4;
            }
            gp_transfer_request -> ux_transfer_request_function =          uvc_specific_req[i];
            gp_transfer_request -> ux_transfer_request_type =              UX_REQUEST_IN | UX_REQUEST_TYPE_CLASS | UX_REQUEST_TARGET_INTERFACE;
            gp_transfer_request -> ux_transfer_request_value =             0x400;
            gp_transfer_request -> ux_transfer_request_index =             0x100;

            /* Send request to HCD layer.  */
            status =  _ux_host_stack_transfer_request(gp_transfer_request);
            if (status == UX_SUCCESS)
            {
                for (ULONG j = 0; j < gp_transfer_request -> ux_transfer_request_requested_length; j++)
                {
                    APP_PRINT ("0X%x ",*(gp_control_buffer+j));
                }
                APP_PRINT("\r\n");
                tx_thread_sleep(100);
            }
            else
            {
                APP_PRINT ("ux_host_stack_transfer_request failed \r\n");
            }

            tx_thread_sleep(100);
        }

        tx_thread_sleep(200);

    }
    else
    {
        APP_PRINT ("failed to allocate memory\r\n");

    }
#else
    (void)0;

#endif
}
