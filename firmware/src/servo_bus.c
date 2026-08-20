#include "servo_bus.h"
#include "servo_data.h"
#include "common_utils.h"
#include "tx_api.h"
#include <string.h>

/* 舵机总线的固定波特率，协议写死的。 */
#define SERVO_BAUD_RATE        (115200U)
/* BaudCalculate 能接受的误差，千分之。5% 是 FSP 例程的常用值。 */
#define SERVO_BAUD_ERROR_X1000 (5000U)

/* 一个舵机最多等多久回话。115200 下一帧回复 8 字节约 0.7 ms，20 ms 是很宽的
 * 余量；24 个关节全不答也才 480 ms，不会把动作队列堵太久。 */
#define SERVO_READ_TIMEOUT_MS  (20U)

/* 发送完成最多等多久。10 字节 @115200 约 0.9 ms。 */
#define SERVO_TX_TIMEOUT_MS    (20U)

/* 收到的字节先进这个环，再由调用线程慢慢解析。
 * 生产者只有 RXI 中断，消费者只有舵机线程，所以不用加锁 —— 但下标必须是
 * volatile，而且写入顺序是"先写数据再推进 head"。 */
#define SERVO_RX_RING_BYTES    (64U)

static uint8_t           s_rx_ring[SERVO_RX_RING_BYTES];
static volatile uint32_t s_rx_head;
static uint32_t          s_rx_tail;

static TX_SEMAPHORE  s_tx_done;
static bool          s_ready;
static volatile bool s_tx_error;

volatile uint32_t g_servo_tx_packets;
volatile uint32_t g_servo_tx_errors;
volatile uint32_t g_servo_tx_failures;
volatile uint32_t g_servo_rx_bytes;
volatile uint32_t g_servo_rx_frames;
volatile uint32_t g_servo_read_timeouts;

/* ---------------------------------------------------------------- 包处理 */

uint8_t servo_checksum(uint8_t const * p_payload, uint32_t len)
{
    uint8_t sum = 0U;
    for (uint32_t i = 0U; i < len; i++)
    {
        sum = (uint8_t) (sum + p_payload[i]);
    }
    return (uint8_t) ~sum;
}

uint32_t servo_build_packet(uint8_t * p_buf, uint8_t id, uint8_t cmd,
                            uint8_t const * p_params, uint32_t param_len)
{
    if ((NULL == p_buf) || (param_len > 4U) || ((param_len > 0U) && (NULL == p_params)))
    {
        return 0U;
    }

    p_buf[0] = 0x55U;
    p_buf[1] = 0x55U;
    p_buf[2] = id;
    p_buf[3] = (uint8_t) (param_len + 3U);
    p_buf[4] = cmd;
    for (uint32_t i = 0U; i < param_len; i++)
    {
        p_buf[5U + i] = p_params[i];
    }

    uint32_t const total = 6U + param_len;
    p_buf[total - 1U] = servo_checksum(&p_buf[2], total - 3U);
    return total;
}

bool servo_validate_packet(uint8_t const * p_packet, uint32_t len)
{
    if ((NULL == p_packet) || (len < 6U) ||
        (0x55U != p_packet[0]) || (0x55U != p_packet[1]) ||
        (len != ((uint32_t) p_packet[3] + 3U)))
    {
        return false;
    }
    return (p_packet[len - 1U] == servo_checksum(&p_packet[2], len - 3U));
}

/* ------------------------------------------------------------ 收发底层 */

void servo_uart_callback(uart_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }

    switch (p_args->event)
    {
        case UART_EVENT_RX_CHAR:
        {
            /* 没挂 Read()、也没配 DTC 的时候，FSP 每收到一个字节就用这个事件
             * 把它交上来。环满了丢新的：丢最老的会把一个包从中间撕开，而
             * 上层每次读之前本来就会先清空环。 */
            uint32_t const head = s_rx_head;
            uint32_t const next = (head + 1U) % SERVO_RX_RING_BYTES;
            if (next != s_rx_tail)
            {
                s_rx_ring[head] = (uint8_t) p_args->data;
                s_rx_head       = next;
            }
            g_servo_rx_bytes++;
            break;
        }

        case UART_EVENT_TX_COMPLETE:
            s_tx_error = false;
            (void) tx_semaphore_put(&s_tx_done);
            break;

        case UART_EVENT_ERR_PARITY:
        case UART_EVENT_ERR_FRAMING:
        case UART_EVENT_ERR_OVERFLOW:
        case UART_EVENT_BREAK_DETECT:
            /* 这个标志必须置上：不置的话 servo_send() 末尾那句
             * `s_tx_error ? ABORTED : SUCCESS` 永远走 SUCCESS，总线接错线、
             * 波特率不对全都会被报成"发送成功"。 */
            s_tx_error = true;
            g_servo_tx_errors++;
            break;

        default:
            break;
    }
}

static void rx_flush(void)
{
    s_rx_tail = s_rx_head;
}

static bool rx_pop(uint8_t * p_byte)
{
    if (s_rx_tail == s_rx_head)
    {
        return false;
    }
    *p_byte   = s_rx_ring[s_rx_tail];
    s_rx_tail = (s_rx_tail + 1U) % SERVO_RX_RING_BYTES;
    return true;
}

fsp_err_t servo_bus_init(void)
{
    if (s_ready)
    {
        return FSP_SUCCESS;
    }

    if (TX_SUCCESS != tx_semaphore_create(&s_tx_done, (CHAR *) "servo tx", 0U))
    {
        return FSP_ERR_INTERNAL;
    }

    /* 波特率现算，不手抄寄存器：时钟树一动，手抄的那组 brr/cks 就错了，
     * 而且错法是"能跑但全是帧错误"，很难查。 */
    fsp_err_t err = R_SCI_B_UART_BaudCalculate(SERVO_BAUD_RATE,
                                               false,
                                               SERVO_BAUD_ERROR_X1000,
                                               &g_servo_uart_baud);
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("SERVO: 算 %u 波特率失败 0x%x\r\n", (unsigned) SERVO_BAUD_RATE, err);
        return err;
    }

    err = g_servo_uart.p_api->open(g_servo_uart.p_ctrl, g_servo_uart.p_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        APP_PRINT("SERVO: SCI8 打开失败 0x%x\r\n", err);
        return err;
    }

    rx_flush();
    s_ready = true;
    APP_PRINT("SERVO: 总线就绪 SCI8 %u 8N1（TXD8=P805 / RXD8=P806）\r\n",
              (unsigned) SERVO_BAUD_RATE);
    return FSP_SUCCESS;
}

bool servo_bus_ready(void)
{
    return s_ready;
}

/* 组包 + 发出去 + 等真的发完。半双工总线上"等发完"不是可选项：
 * TDR 还没排空就去收，收到的全是自己。 */
static fsp_err_t servo_send(uint8_t id, uint8_t cmd,
                            uint8_t const * p_params, uint32_t param_len)
{
    if (!s_ready)
    {
        return FSP_ERR_NOT_OPEN;
    }
    if ((id > SERVO_BROADCAST_ID) || (param_len > 4U))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    uint8_t        packet[SERVO_MAX_PACKET];
    uint32_t const len = servo_build_packet(packet, id, cmd, p_params, param_len);
    if (0U == len)
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    while (TX_SUCCESS == tx_semaphore_get(&s_tx_done, TX_NO_WAIT)) { }
    s_tx_error = false;

    fsp_err_t err = g_servo_uart.p_api->write(g_servo_uart.p_ctrl, packet, len);
    if (FSP_SUCCESS != err)
    {
        /* 线程侧的失败记在 failures 里，不记在 errors 里 —— errors 是中断独占
         * 的，两边都加会丢计数（见 servo_bus.h 顶上那段）。 */
        g_servo_tx_failures++;
        return err;
    }

    if (TX_SUCCESS != tx_semaphore_get(&s_tx_done, SERVO_TX_TIMEOUT_MS))
    {
        g_servo_tx_failures++;
        return FSP_ERR_TIMEOUT;
    }

    g_servo_tx_packets++;
    return s_tx_error ? FSP_ERR_ABORTED : FSP_SUCCESS;
}

/* --------------------------------------------------------- 回复的组帧 */

/* 结构体和这两个函数的声明在 servo_bus.h —— 导出来是为了能在电脑上单测，
 * 见头文件里的说明。 */
void servo_accumulator_reset(servo_accumulator_t * p_acc)
{
    p_acc->len = 0U;
}

uint32_t servo_accumulator_push(servo_accumulator_t * p_acc, uint8_t byte)
{
    switch (p_acc->len)
    {
        case 0U:
        case 1U:
            if (0x55U == byte)
            {
                p_acc->buf[p_acc->len] = byte;
                p_acc->len++;
            }
            else
            {
                p_acc->len = 0U;
            }
            return 0U;

        case 2U:
            /* ID。容忍多出来的一个 0x55：连着三个 0x55 之后我们仍然站在包头上。 */
            if (0x55U == byte)
            {
                return 0U;
            }
            p_acc->buf[2] = byte;
            p_acc->len    = 3U;
            return 0U;

        case 3U:
            /* Length 必须放得进缓冲。 */
            if ((byte < 3U) || (byte > (uint8_t) (sizeof(p_acc->buf) - 3U)))
            {
                p_acc->len = 0U;
                return 0U;
            }
            p_acc->buf[3] = byte;
            p_acc->len    = 4U;
            return 0U;

        default:
        {
            p_acc->buf[p_acc->len] = byte;
            p_acc->len++;
            uint32_t const total = (uint32_t) p_acc->buf[3] + 3U;
            if (p_acc->len < total)
            {
                return 0U;
            }
            p_acc->len = 0U;
            if (servo_validate_packet(p_acc->buf, total))
            {
                g_servo_rx_frames++;
                return total;
            }
            return 0U;
        }
    }
}

/* 发一条读命令，等它的回复，把参数拷进 p_params。
 *
 * 半双工总线会把我们自己发出去的请求包原样回环回来。不需要专门滤掉：请求包的
 * 参数个数是 0（Length=3），回复包是 n（Length=n+3），下面那个长度检查天然就把
 * 回环那条挡住了。 */
static bool servo_request(uint8_t id, uint8_t cmd, uint8_t * p_params, uint32_t expect)
{
    if (!s_ready)
    {
        return false;
    }

    rx_flush();
    if (FSP_SUCCESS != servo_send(id, cmd, NULL, 0U))
    {
        return false;
    }

    servo_accumulator_t acc;
    servo_accumulator_reset(&acc);

    ULONG const deadline = tx_time_get() + SERVO_READ_TIMEOUT_MS;
    while (((LONG) (tx_time_get() - deadline)) < 0)
    {
        uint8_t byte;
        bool    got_any = false;
        while (rx_pop(&byte))
        {
            got_any = true;
            uint32_t const total = servo_accumulator_push(&acc, byte);
            if ((0U != total) &&
                (acc.buf[4] == cmd) &&
                ((uint32_t) acc.buf[3] == (expect + 3U)))
            {
                memcpy(p_params, &acc.buf[5], expect);
                return true;
            }
        }
        if (!got_any)
        {
            tx_thread_sleep(1U);
        }
    }

    g_servo_read_timeouts++;
    return false;
}

/* ------------------------------------------------------------------ 动作 */

fsp_err_t servo_move_time_write(uint8_t id, uint16_t units, uint16_t time_ms)
{
    if ((units > SERVO_POS_MAX) || (time_ms > SERVO_TIME_MAX_MS))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }
    uint8_t const params[4] =
    {
        (uint8_t) (units & 0xFFU), (uint8_t) (units >> 8),
        (uint8_t) (time_ms & 0xFFU), (uint8_t) (time_ms >> 8)
    };
    return servo_send(id, SERVO_MOVE_TIME_WRITE, params, sizeof(params));
}

fsp_err_t servo_move_time_wait_write(uint8_t id, uint16_t units, uint16_t time_ms)
{
    if ((units > SERVO_POS_MAX) || (time_ms > SERVO_TIME_MAX_MS))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }
    uint8_t const params[4] =
    {
        (uint8_t) (units & 0xFFU), (uint8_t) (units >> 8),
        (uint8_t) (time_ms & 0xFFU), (uint8_t) (time_ms >> 8)
    };
    return servo_send(id, SERVO_MOVE_TIME_WAIT_WRITE, params, sizeof(params));
}

fsp_err_t servo_move_start(uint8_t id)
{
    return servo_send(id, SERVO_MOVE_START, NULL, 0U);
}

fsp_err_t servo_move_stop(uint8_t id)
{
    return servo_send(id, SERVO_MOVE_STOP, NULL, 0U);
}

fsp_err_t servo_load_or_unload(uint8_t id, bool load)
{
    uint8_t const param = (uint8_t) (load ? 1U : 0U);
    return servo_send(id, SERVO_LOAD_OR_UNLOAD_WRITE, &param, 1U);
}

fsp_err_t servo_led_ctrl(uint8_t id, bool on)
{
    /* 协议是反的：0 = 常亮，1 = 灭。 */
    uint8_t const param = (uint8_t) (on ? 0U : 1U);
    return servo_send(id, SERVO_LED_CTRL_WRITE, &param, 1U);
}

bool servo_read_position(uint8_t id, uint16_t * p_units)
{
    uint8_t data[2];
    if ((NULL == p_units) || (!servo_request(id, SERVO_POS_READ, data, sizeof(data))))
    {
        return false;
    }
    int16_t const raw = (int16_t) ((uint16_t) data[0] | ((uint16_t) data[1] << 8));
    /* 位置可能是负的（角度偏置校准之后零点附近会越界）。夹到 0 而不是当成读
     * 失败：舵机确实答了，只是它停在行程端点。 */
    *p_units = (raw < 0) ? 0U : (uint16_t) raw;
    return true;
}

bool servo_read_vin(uint8_t id, uint16_t * p_millivolts)
{
    uint8_t data[2];
    if ((NULL == p_millivolts) || (!servo_request(id, SERVO_VIN_READ, data, sizeof(data))))
    {
        return false;
    }
    *p_millivolts = (uint16_t) ((uint16_t) data[0] | ((uint16_t) data[1] << 8));
    return true;
}

bool servo_read_temperature(uint8_t id, uint8_t * p_celsius)
{
    uint8_t data[1];
    if ((NULL == p_celsius) || (!servo_request(id, SERVO_TEMP_READ, data, sizeof(data))))
    {
        return false;
    }
    *p_celsius = data[0];
    return true;
}

/* ------------------------------------------------------------------ 扫描 */

uint32_t servo_bus_scan(uint8_t first_id, uint8_t last_id, uint32_t rounds)
{
    fsp_err_t const open_err = servo_bus_init();
    if (FSP_SUCCESS != open_err)
    {
        APP_PRINT("SERVO扫描: 总线打不开 0x%x\r\n", open_err);
        return 0U;
    }

    APP_PRINT("SERVO扫描: id %u..%u，共 %lu 轮，SCI8 115200 8N1。"
              "盯着 BusLinker 的灯看。\r\n",
              (unsigned) first_id, (unsigned) last_id, (unsigned long) rounds);

    /* 先来一段**背靠背连发**，专门给人用眼睛看。
     *
     * 为什么要单独一段：下面那个扫描每发一个 6 字节请求（约 520 us）就要等
     * 20 ms 的回复超时，占空比只有约 1.5%。实测用 J-Link 连采 800 次 P805 的
     * PIDR，只有 12 次是低电平 —— 数字上完全正确，但串在信号线上的指示灯只有
     * 1.5% 的时间有电流，肉眼看就是"不亮"。
     *
     * 这里发的是 LED 控制包（广播 0xFE）：写命令、没有回复要等，所以一条发完
     * 立刻发下一条，占空比能到 90% 以上，灯是实打实亮着的。而且它**不产生任何
     * 机械动作** —— 哪天真接了舵机也只会闪舵机自己的小灯，不会甩关节。 */
    APP_PRINT("SERVO扫描: 先背靠背连发 %lu 个包（约 %lu 秒，占空比 >90%%），"
              "这一段灯应该是**持续亮着**的。\r\n",
              (unsigned long) (rounds * 1000U), (unsigned long) (rounds * 1000U * 70U / 115200U));
    for (uint32_t i = 0U; i < (rounds * 1000U); i++)
    {
        (void) servo_led_ctrl(SERVO_BROADCAST_ID, (0U == (i & 1U)));
    }
    APP_PRINT("SERVO扫描: 连发结束 tx=%lu tx_err=%lu；接着逐个 id 扫描。\r\n",
              (unsigned long) g_servo_tx_packets, (unsigned long) g_servo_tx_errors);

    uint32_t found = 0U;
    for (uint32_t r = 0U; r < rounds; r++)
    {
        found = 0U;
        for (uint32_t id = first_id; id <= last_id; id++)
        {
            uint16_t units = 0U;
            if (servo_read_position((uint8_t) id, &units))
            {
                found++;
                APP_PRINT("SERVO扫描:   id=%lu 在线，位置 %u\r\n",
                          (unsigned long) id, (unsigned) units);
            }
        }
        APP_PRINT("SERVO扫描: 第 %lu/%lu 轮 在线 %lu 个 | tx=%lu tx_err=%lu "
                  "rx_bytes=%lu rx_frames=%lu timeout=%lu\r\n",
                  (unsigned long) (r + 1U), (unsigned long) rounds,
                  (unsigned long) found,
                  (unsigned long) g_servo_tx_packets, (unsigned long) g_servo_tx_errors,
                  (unsigned long) g_servo_rx_bytes, (unsigned long) g_servo_rx_frames,
                  (unsigned long) g_servo_read_timeouts);
    }

    /* 判据写在这里，免得看日志的人还要回头翻文档。 */
    APP_PRINT("SERVO扫描: 结束。tx 涨且 tx_err=0 = 帧发出去了；"
              "灯不闪就是接线(TX应接P805)或BusLinker没供电。"
              "rx_bytes 涨 = RX(P806)也通了（可能是半双工回环）。"
              "在线个数>0 才算真有舵机答话。\r\n");
    return found;
}
