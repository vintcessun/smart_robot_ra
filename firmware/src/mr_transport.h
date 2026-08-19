/* MR v1 over NetX Duo UDP：网络初始化与三条上/下行通道。
 *
 * 网络这一半（DP83848 早期 MDIO 探测、nx_ip_create、ARP/ICMP/UDP、ESWM 端口选择）
 * 是从 ethernet_camera.c 原样搬过来的，一行没改 —— 那部分已经调通，不要动它。
 * 改的只是：单个 "RUVC" socket 变成 video/audio/ctrl 三个 MR v1 socket。
 */
#ifndef MR_TRANSPORT_H
#define MR_TRANSPORT_H

#include <stdbool.h>
#include <stdint.h>
#include "nx_api.h"

typedef enum e_mr_channel
{
    MR_CHANNEL_VIDEO = 0,
    MR_CHANNEL_AUDIO = 1,
    MR_CHANNEL_CTRL  = 2,
} mr_channel_t;

/* 建包池、起 IP、开 ARP/ICMP/UDP、建三个 socket。成功返回 NX_SUCCESS。 */
UINT mr_transport_init(void);

/* 链路是否已经 up（发送前先问一句，省得白白 allocate 包）。 */
bool mr_transport_link_ready(void);

/* 上位机在多久没消息之后就认为它不在听了（毫秒）。上位机每 2 秒发一个 CMD_PING，3 秒只容一次丢包。
 * **不能设大**：上位机退出到下一个进程起来之间，板子会一直空发，
 * 而满速 1000+ 包/秒对着没人听的端口发，几秒就足够把 NAT 映射冲掉。 */
#define MR_CTRL_SILENCE_LIMIT_MS (3000U)

/* 上位机还在听吗？视频发送用它决定要不要推流，避免对着没在听的主机狂发 UDP
 * 把中间路由器的 NAT 映射冲掉。详见 mr_transport.c 里的说明。 */
bool mr_transport_pc_listening(void);

/* 发一个 MR v1 数据报。payload_len 必须 <= MR_MAX_PAYLOAD。
 * seq/frag/frags/ts_ms 由调用方给（视频要分片，音频和控制恒为 frag=0,frags=1）。*/
bool mr_send(mr_channel_t channel,
             uint8_t      kind,
             uint16_t     seq,
             uint8_t      frag,
             uint8_t      frags,
             uint32_t     ts_ms,
             void const * p_payload,
             uint32_t     payload_len);

/* 控制口收包（NX_NO_WAIT / 超时由调用方给）。收到后会顺手学习上位机地址。 */
UINT mr_ctrl_receive(NX_PACKET ** pp_packet, ULONG wait_option);

/* 给控制口挂接收通知回调（回调跑在 NetX IP 线程上，只该做投递）。 */
UINT mr_ctrl_set_receive_notify(VOID (* notify)(NX_UDP_SOCKET *));

/* 把 NetX 的 socket / IP / 包池计数器打到 RTT，用来区分
 * "应用以为发出去了" 和 "协议栈或驱动其实丢了"。 */
void mr_transport_dump_stats(void);

/* 板子开机到现在的毫秒数，用作 MR 包头的 ts_ms 和 PONG 的载荷。 */
uint32_t mr_uptime_ms(void);

#endif /* MR_TRANSPORT_H */
