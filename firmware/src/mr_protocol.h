/* MR v1 线协议 —— 板子 <-> 上位机的字节格式。
 *
 * 这是 server/robot_server/transports/mr_protocol.py 的 C 镜像。两边必须逐字节
 * 一致；改任何一边，另一边和 tools/check_protocol_mirror.py 都要跟着改。
 *
 *     偏移 长度 字段
 *     0    2    magic   = "MR"
 *     2    1    version = 1
 *     3    1    kind    1=视频 2=音频 3=控制
 *     4    2    seq     每种 kind 各自的帧计数，小端，自然回绕
 *     6    1    frag    本帧内的分片序号，从 0
 *     7    1    frags   本帧总分片数 (>=1)
 *     8    4    ts_ms   板子开机毫秒数，小端
 *     12   ..   payload
 *
 * 为什么要应用层分片：靠 IP 分片的话丢一个分片整帧就没了，而且对面不一定做
 * IP 重组。上位机的 Reassembler 按 seq 收齐分片再解码。
 */
#ifndef MR_PROTOCOL_H
#define MR_PROTOCOL_H

#include <stdint.h>

#define MR_MAGIC_0      ('M')
#define MR_MAGIC_1      ('R')
#define MR_VERSION      (1U)
#define MR_HEADER_LEN   (12U)
#define MR_MAX_PAYLOAD  (1400U)
#define MR_MAX_DATAGRAM (MR_HEADER_LEN + MR_MAX_PAYLOAD)

#define MR_KIND_VIDEO   (1U)
#define MR_KIND_AUDIO   (2U)
#define MR_KIND_CONTROL (3U)

/* 上位机端口。板子的本地端口取同号，便于抓包对照。 */
#define MR_PORT_VIDEO   (8005U)   /* 视频上行：被上位机认成 A/V 角色 */
#define MR_PORT_AUDIO   (8016U)   /* 麦克风上行：机器人板的 ES8311 那一路 */
#define MR_PORT_CTRL    (2233U)   /* 控制口，双向 */

/* 控制字：上位机 -> 板子最高位为 0，板子 -> 上位机的回复/事件最高位为 1。 */
#define MR_CMD_PLAY           (0x01U)  /* payload 是 PCM（16k/16bit/mono/LE） */
#define MR_CMD_STOP           (0x02U)
#define MR_CMD_VOLUME         (0x03U)
#define MR_CMD_PING           (0x04U)
#define MR_CMD_VIDEO_ENABLE   (0x05U)
#define MR_CMD_MIC_ENABLE     (0x06U)
#define MR_CMD_SPEAKING       (0x07U)  /* 1 = 模型开口，0 = 说完 */
#define MR_CMD_FACE           (0x08U)  /* 1 字节表情下标 */
#define MR_CMD_GAME           (0x09U)  /* 1 字节游戏下标，0xFF = 回菜单 */
#define MR_CMD_SERVO          (0x0AU)  /* id(1) + 位置(2 LE) + 时长ms(2 LE) */
#define MR_CMD_SERVO_FRAME    (0x0BU)  /* 时长(2 LE) + 关节数(1) + N*(id(1)+位置(2 LE)) */
#define MR_CMD_VIDEO_DIVIDER  (0x0CU)  /* 1 字节 N：每 N 帧只发 1 帧 */
#define MR_CMD_SERVO_READ     (0x0DU)  /* 个数(1) + N*id(1) */
#define MR_CMD_SERVO_STATE    (0x8DU)  /* 板->PC：个数(1) + N*(id(1)+位置(2 LE)) */
#define MR_CMD_PONG           (0x84U)  /* 板->PC：4 字节 uptime_ms（LE） */

/* 板->PC 的诊断上报：刚发完的那一帧的 CRC32。
 *
 * 载荷 = u16 seq（LE）+ u32 crc32（LE）+ u32 frame_bytes（LE），共 10 字节。
 * CRC 是对**板子实际送进分片器的那段字节**算的。上位机把分片拼好之后自己再算一遍：
 *   两边一致 -> 传输没问题，画面坏是在采集那一端（USB/乒乓缓冲）就坏了；
 *   两边不同 -> 是传输把数据弄坏的。
 * 走控制口是为了完全不动视频的线上格式，服务端解析不受影响；30 fps 下也就
 * 30 个小包每秒，可以忽略。 */
#define MR_CMD_FRAME_CRC      (0x8CU)
#define MR_CMD_WAKE           (0x90U)  /* 板->PC：唤醒事件 */

#define MR_GAME_MENU          (0xFFU)

/* 舵机相关的量程约束（本板没有舵机硬件，留着是为了三份镜像对得上）。 */
#define MR_MAX_JOINTS         (24U)
#define MR_POS_MAX            (1000U)  /* LX-16A 原始刻度，0..1000 对应 0..240 度 */
#define MR_TIME_MAX_MS        (30000U)

/* 屏幕上的小游戏，顺序即下标。本版固件不渲染，留着保持契约。 */
#define MR_GAME_COUNT         (4U)

/* 12 字节包头。RA8P1 是小端 Cortex-M85，直接赋值即可，不需要字节序转换。 */
typedef struct __attribute__((packed)) st_mr_header
{
    uint8_t  magic[2];
    uint8_t  version;
    uint8_t  kind;
    uint16_t seq;
    uint8_t  frag;
    uint8_t  frags;
    uint32_t ts_ms;
} mr_header_t;

_Static_assert(sizeof(mr_header_t) == MR_HEADER_LEN, "MR v1 header must be 12 bytes");

static inline void mr_header_fill(mr_header_t * p_header,
                                  uint8_t       kind,
                                  uint16_t      seq,
                                  uint8_t       frag,
                                  uint8_t       frags,
                                  uint32_t      ts_ms)
{
    p_header->magic[0] = MR_MAGIC_0;
    p_header->magic[1] = MR_MAGIC_1;
    p_header->version  = MR_VERSION;
    p_header->kind     = kind;
    p_header->seq      = seq;
    p_header->frag     = frag;
    p_header->frags    = frags;
    p_header->ts_ms    = ts_ms;
}

#endif /* MR_PROTOCOL_H */
