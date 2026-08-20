/* LX-16A（幻尔）总线舵机协议 —— 走 SCI8 UART，115200 8N1。
 *
 * 从 ESP32 那版固件的 src/servo.rs 逐条搬过来的，命令值、参数范围、包格式
 * 完全一致。协议原始出处是参考工程的 servo.md。
 *
 *     包：55 55 ID Length Cmd Params... Checksum
 *     Length   = 参数字节数 + 3
 *     Checksum = ~(ID + Length + Cmd + Params...) & 0xFF
 *     多字节小端
 *
 * 总线是**单线半双工**（外面那块 BusLinker 自动换向），所以：
 *   · 发完必须等真的发完（TX complete）才能指望对面回话；
 *   · 我们自己发出去的字节会**从 RX 回环**回来，解析回复时要跳过 —— 靠
 *     "回复包的参数个数和请求包不一样"自然滤掉，见 servo_read_reply()。
 *
 * 本板还没接舵机硬件，这一版是**只移植不实测**（用户明确要求）。所以：
 *   · 所有发送都不阻塞在"等回复"上，读位置有 20 ms 超时；
 *   · 总线没接时读会超时返回 false，不会卡住调用者。
 */
#ifndef SERVO_BUS_H
#define SERVO_BUS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "hal_data.h"

/* 广播 id：所有舵机都执行，没有一个回话。 */
#define SERVO_BROADCAST_ID          (0xFEU)

/* 命令值（完整表见参考工程的 servo.md 第 5 节）。 */
#define SERVO_MOVE_TIME_WRITE       (0x01U)
#define SERVO_MOVE_TIME_READ        (0x02U)
#define SERVO_MOVE_TIME_WAIT_WRITE  (0x07U)
#define SERVO_MOVE_TIME_WAIT_READ   (0x08U)
#define SERVO_MOVE_START            (0x0BU)
#define SERVO_MOVE_STOP             (0x0CU)
#define SERVO_ID_WRITE              (0x0DU)
#define SERVO_ID_READ               (0x0EU)
#define SERVO_ANGLE_OFFSET_ADJUST   (0x11U)
#define SERVO_ANGLE_OFFSET_WRITE    (0x12U)
#define SERVO_ANGLE_OFFSET_READ     (0x13U)
#define SERVO_ANGLE_LIMIT_WRITE     (0x14U)
#define SERVO_ANGLE_LIMIT_READ      (0x15U)
#define SERVO_VIN_LIMIT_WRITE       (0x16U)
#define SERVO_VIN_LIMIT_READ        (0x17U)
#define SERVO_TEMP_MAX_LIMIT_WRITE  (0x18U)
#define SERVO_TEMP_MAX_LIMIT_READ   (0x19U)
#define SERVO_TEMP_READ             (0x1AU)
#define SERVO_VIN_READ              (0x1BU)
#define SERVO_POS_READ              (0x1CU)
#define SERVO_OR_MOTOR_MODE_WRITE   (0x1DU)
#define SERVO_OR_MOTOR_MODE_READ    (0x1EU)
#define SERVO_LOAD_OR_UNLOAD_WRITE  (0x1FU)
#define SERVO_LOAD_OR_UNLOAD_READ   (0x20U)
#define SERVO_LED_CTRL_WRITE        (0x21U)
#define SERVO_LED_CTRL_READ         (0x22U)
#define SERVO_LED_ERROR_WRITE       (0x23U)
#define SERVO_LED_ERROR_READ        (0x24U)
#define SERVO_DIS_READ              (0x30U)

/* 这个协议里最长的包：头(2) + ID + Length + Cmd + 4 个参数 + 校验和。 */
#define SERVO_MAX_PACKET            (10U)

/* 位置 0..1000 对应 0..240 度（0.24 度一格）。和 MR_POS_MAX 是同一个量。 */
#define SERVO_POS_MAX               (1000U)
#define SERVO_TIME_MAX_MS           (30000U)

/* 报警灯掩码，或起来用。 */
#define SERVO_LED_ERROR_OVER_TEMP   (1U << 0)
#define SERVO_LED_ERROR_VOLTAGE     (1U << 1)
#define SERVO_LED_ERROR_STALL       (1U << 2)

/* ---------------------------------------------------------------- 包处理 */

/* 校验和：对 ID..最后一个参数求和取反（头和校验和自己不算）。 */
uint8_t servo_checksum(uint8_t const * p_payload, uint32_t len);

/* 把一个包序列化进 p_buf（至少 SERVO_MAX_PACKET 字节），返回包长。
 * p_params 最多 4 字节，超了返回 0。 */
uint32_t servo_build_packet(uint8_t * p_buf, uint8_t id, uint8_t cmd,
                            uint8_t const * p_params, uint32_t param_len);

/* 检查一个完整回复包的头、长度和校验和。 */
bool servo_validate_packet(uint8_t const * p_packet, uint32_t len);

/* --------------------------------------------------------- 回复的组帧 */

/* 逐字节喂进来，凑齐一个校验过的包就返回它的长度，否则返回 0。
 * 无效字节会让它退回去重新找包头 —— 半双工总线上回环、断包、噪声都很常见。
 *
 * 导出来（而不是藏在 .c 里）是为了能在电脑上直接测：见
 * tools/servo_packet_test/。板上还没接舵机，这是唯一能验的一层。 */
typedef struct st_servo_accumulator
{
    uint8_t  buf[SERVO_MAX_PACKET + 8U];
    uint32_t len;
} servo_accumulator_t;

void     servo_accumulator_reset(servo_accumulator_t * p_acc);
uint32_t servo_accumulator_push(servo_accumulator_t * p_acc, uint8_t byte);

/* ------------------------------------------------------------------ 总线 */

/* 总线扫描：往 first_id..last_id 逐个发"读位置"请求，谁答话就算在线。
 *
 * 这是接上硬件那天的第一条命令，也是网络不通时唯一能判断舵机这一侧通没通的
 * 办法。跑 rounds 轮是为了让人**用眼睛**看：一轮 30 个 id 只要半秒多，
 * 盯不住 BusLinker 的灯；多跑几轮就是持续的闪。
 *
 * 返回最后一轮答话的个数。自己会调 servo_bus_init()，不用先开总线。 */
uint32_t servo_bus_scan(uint8_t first_id, uint8_t last_id, uint32_t rounds);

/* 打开 SCI8，按当前 PCLK 现算 115200 的分频。可以重复调用。 */
fsp_err_t servo_bus_init(void);

/* 总线是否已经打开（没打开时上层直接丢命令，不会阻塞）。 */
bool servo_bus_ready(void);

/* 转到 units（0..1000）位置，用 time_ms（0..30000）走完。 */
fsp_err_t servo_move_time_write(uint8_t id, uint16_t units, uint16_t time_ms);

/* 预装一个动作，等 servo_move_start() 才起步 —— 整帧同时起步靠这个。 */
fsp_err_t servo_move_time_wait_write(uint8_t id, uint16_t units, uint16_t time_ms);

/* 让预装的动作起步（id 用 SERVO_BROADCAST_ID 就是全体同时起步）。 */
fsp_err_t servo_move_start(uint8_t id);

/* 立刻停在当前位置。 */
fsp_err_t servo_move_stop(uint8_t id);

/* 上电保持力矩 / 掉电可手掰。 */
fsp_err_t servo_load_or_unload(uint8_t id, bool load);

/* 舵机上那颗 LED。 */
fsp_err_t servo_led_ctrl(uint8_t id, bool on);

/* 读当前位置。总线没接或者舵机不答，20 ms 后返回 false。
 * 位置可能是负的（角度偏置校准之后零点附近会越界），这里夹到 0。 */
bool servo_read_position(uint8_t id, uint16_t * p_units);

/* 读输入电压（mV）和温度（摄氏度），同样带超时。 */
bool servo_read_vin(uint8_t id, uint16_t * p_millivolts);
bool servo_read_temperature(uint8_t id, uint8_t * p_celsius);

/* 诊断计数器，J-Link 直接读得到。
 *
 * 每一个都**只有一个写者**，这是刻意的：`x++` 是读-改-写三步，两个上下文同时
 * 加会丢计数。原来 g_servo_tx_errors 是中断和线程两边都加的（中断里报硬件帧
 * 错误、线程里报 write() 被拒和完成超时），既有竞争，两种完全不同的故障还混在
 * 一个数里 —— 现在拆成两个，谁写谁清清楚楚：
 *
 *     g_servo_tx_errors    只有中断写：硬件报的帧错误/校验错/溢出/BREAK
 *                          -> 线接错了、波特率不对、总线上有干扰
 *     g_servo_tx_failures  只有舵机线程写：write() 被拒，或者发完没等到完成中断
 *                          -> 驱动层的问题（没打开、忙、时钟没起来）
 */
extern volatile uint32_t g_servo_tx_packets;   /* 舵机线程写 */
extern volatile uint32_t g_servo_tx_errors;    /* 中断写 */
extern volatile uint32_t g_servo_tx_failures;  /* 舵机线程写 */
extern volatile uint32_t g_servo_rx_bytes;     /* 中断写 */
extern volatile uint32_t g_servo_rx_frames;    /* 舵机线程写 */
extern volatile uint32_t g_servo_read_timeouts;/* 舵机线程写 */

#endif /* SERVO_BUS_H */
