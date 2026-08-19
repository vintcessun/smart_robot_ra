/* firmware/src/servo_bus.c 里那几层纯逻辑的电脑端单测。
 *
 * 为什么有这个：舵机硬件还没接（用户明确要求只移植不实测），板上验不了。而
 * 组包/校验和/回复组帧这三层一旦写错，接上硬件那天会表现成"舵机完全不动"或者
 * "读位置永远超时"，都很难从现象倒推。所以在电脑上把它们钉死。
 *
 * 编译的是**固件里同一份 servo_bus.c**，不是抄一份 —— 抄一份就只能证明抄对了。
 *
 * 跑：python tools/servo_packet_test/run.py
 */
#include "servo_bus.h"

#include <stdio.h>
#include <string.h>

static int g_failed;
static int g_checks;

static void ok(int cond, char const * what)
{
    g_checks++;
    if (!cond)
    {
        g_failed++;
        printf("  x %s\n", what);
    }
}

static void dump(char const * label, uint8_t const * p, uint32_t n)
{
    printf("    %s:", label);
    for (uint32_t i = 0U; i < n; i++)
    {
        printf(" %02X", p[i]);
    }
    printf("\n");
}

/* ------------------------------------------------------------ 桩件实现 */

sci_b_baud_setting_t g_servo_uart_baud;

static fsp_err_t stub_open(void * c, void const * f)  { (void) c; (void) f; return FSP_SUCCESS; }
static fsp_err_t stub_write(void * c, uint8_t const * s, uint32_t n)
{
    (void) c; (void) s; (void) n; return FSP_SUCCESS;
}
static const uart_api_t s_api = { stub_open, stub_write };
const uart_instance_t g_servo_uart = { NULL, NULL, &s_api };

fsp_err_t R_SCI_B_UART_BaudCalculate(uint32_t b, bool m, uint32_t e, sci_b_baud_setting_t * const p)
{
    (void) b; (void) m; (void) e; p->baudrate_bits = 0U; return FSP_SUCCESS;
}

UINT  tx_semaphore_create(TX_SEMAPHORE * p, CHAR * n, ULONG i) { (void) n; p->count = i; return TX_SUCCESS; }
UINT  tx_semaphore_get(TX_SEMAPHORE * p, ULONG w) { (void) w; if (p->count) { p->count--; return TX_SUCCESS; } return 1U; }
UINT  tx_semaphore_put(TX_SEMAPHORE * p) { p->count++; return TX_SUCCESS; }
ULONG tx_time_get(void) { return 0UL; }
UINT  tx_thread_sleep(ULONG t) { (void) t; return TX_SUCCESS; }

/* ---------------------------------------------------------------- 用例 */

/* 幻尔 LX-16A 手册里的例子：让 1 号舵机在 1000 ms 内转到 500 刻度。
 * 手算：sum(01 07 01 F4 01 E8 03) = 0x1E9 -> 低八位 E9 -> ~E9 = 16。 */
static void test_manual_example(void)
{
    uint8_t packet[SERVO_MAX_PACKET];
    uint8_t const params[4] = {0xF4U, 0x01U, 0xE8U, 0x03U};
    uint32_t const len = servo_build_packet(packet, 1U, SERVO_MOVE_TIME_WRITE, params, 4U);

    uint8_t const expect[10] = {0x55U, 0x55U, 0x01U, 0x07U, 0x01U,
                                0xF4U, 0x01U, 0xE8U, 0x03U, 0x16U};
    ok(10U == len, "手册例子的包长应当是 10");
    ok(0 == memcmp(packet, expect, sizeof(expect)), "手册例子的字节应当完全一致");
    if (memcmp(packet, expect, sizeof(expect)) != 0)
    {
        dump("算出来", packet, len);
        dump("应当是", expect, sizeof(expect));
    }
}

/* 无参命令：Length 应当是 3，总长 6。 */
static void test_no_param(void)
{
    uint8_t packet[SERVO_MAX_PACKET];
    uint32_t const len = servo_build_packet(packet, SERVO_BROADCAST_ID, SERVO_MOVE_START, NULL, 0U);
    ok(6U == len, "无参命令总长应当是 6");
    ok(3U == packet[3], "无参命令的 Length 字段应当是 3");
    ok(SERVO_BROADCAST_ID == packet[2], "广播 id 应当原样带上");
    ok(servo_validate_packet(packet, len), "自己造的包应当能通过校验");
}

static void test_validate_rejects(void)
{
    uint8_t packet[SERVO_MAX_PACKET];
    uint32_t const len = servo_build_packet(packet, 5U, SERVO_POS_READ, NULL, 0U);

    uint8_t bad[SERVO_MAX_PACKET];

    memcpy(bad, packet, len); bad[0] = 0xAAU;
    ok(!servo_validate_packet(bad, len), "包头不是 55 应当被拒");

    memcpy(bad, packet, len); bad[len - 1U] ^= 0xFFU;
    ok(!servo_validate_packet(bad, len), "校验和不对应当被拒");

    memcpy(bad, packet, len); bad[3] = 9U;
    ok(!servo_validate_packet(bad, len), "Length 和实际长度对不上应当被拒");

    ok(!servo_validate_packet(packet, 5U), "太短的包应当被拒");
}

/* 参数越界 / 缓冲为空时不能越界写。 */
static void test_build_guards(void)
{
    uint8_t packet[SERVO_MAX_PACKET];
    uint8_t const params[5] = {0U, 0U, 0U, 0U, 0U};
    ok(0U == servo_build_packet(packet, 1U, 0x01U, params, 5U), "参数超过 4 字节应当拒绝");
    ok(0U == servo_build_packet(NULL, 1U, 0x01U, NULL, 0U), "缓冲为 NULL 应当拒绝");
    ok(0U == servo_build_packet(packet, 1U, 0x01U, NULL, 2U), "说有参数却不给指针应当拒绝");
}

/* 组帧器：半双工总线上最容易出问题的一层。 */
static void test_accumulator(void)
{
    servo_accumulator_t acc;
    servo_accumulator_reset(&acc);

    /* 造一条 POS_READ 的回复：id=3，位置 500。 */
    uint8_t reply[SERVO_MAX_PACKET];
    uint8_t const pos[2] = {0xF4U, 0x01U};
    uint32_t const reply_len = servo_build_packet(reply, 3U, SERVO_POS_READ, pos, 2U);

    /* 我们自己发出去的请求包会从 RX 回环回来，它排在回复前面。 */
    uint8_t echo[SERVO_MAX_PACKET];
    uint32_t const echo_len = servo_build_packet(echo, 3U, SERVO_POS_READ, NULL, 0U);

    /* 前面再塞点噪声，模拟上电时的乱码。 */
    uint8_t const noise[5] = {0x00U, 0xFFU, 0x55U, 0x12U, 0x7EU};

    uint32_t got_echo = 0U;
    uint32_t got_reply = 0U;

    for (uint32_t i = 0U; i < sizeof(noise); i++)
    {
        (void) servo_accumulator_push(&acc, noise[i]);
    }
    for (uint32_t i = 0U; i < echo_len; i++)
    {
        uint32_t const n = servo_accumulator_push(&acc, echo[i]);
        if (0U != n) { got_echo = n; }
    }
    for (uint32_t i = 0U; i < reply_len; i++)
    {
        uint32_t const n = servo_accumulator_push(&acc, reply[i]);
        if (0U != n) { got_reply = n; }
    }

    ok(6U == got_echo, "回环的请求包本身也是个合法包，会被组出来");
    ok(8U == got_reply, "回复包应当被完整组出来");

    /* 关键：请求和回复都合法，区分只能靠参数个数（Length）。servo_bus.c 的
     * servo_request() 就是这么滤掉回环的。 */
    ok(echo[3] != reply[3], "请求和回复的 Length 必须不同，否则滤不掉回环");

    /* 连着三个 0x55 之后仍然站在包头上。 */
    servo_accumulator_reset(&acc);
    (void) servo_accumulator_push(&acc, 0x55U);
    (void) servo_accumulator_push(&acc, 0x55U);
    (void) servo_accumulator_push(&acc, 0x55U);
    uint32_t resynced = 0U;
    for (uint32_t i = 2U; i < reply_len; i++)   /* 从 id 开始接着喂 */
    {
        uint32_t const n = servo_accumulator_push(&acc, reply[i]);
        if (0U != n) { resynced = n; }
    }
    ok(8U == resynced, "55 55 55 之后接着喂应当仍能组出包");

    /* 校验和坏掉的包不能被当成好包交出去。 */
    servo_accumulator_reset(&acc);
    uint8_t broken[SERVO_MAX_PACKET];
    memcpy(broken, reply, reply_len);
    broken[reply_len - 1U] ^= 0x5AU;
    uint32_t leaked = 0U;
    for (uint32_t i = 0U; i < reply_len; i++)
    {
        uint32_t const n = servo_accumulator_push(&acc, broken[i]);
        if (0U != n) { leaked = n; }
    }
    ok(0U == leaked, "校验和坏掉的包不能被交出去");

    /* 荒唐的 Length 不能把缓冲写穿。 */
    servo_accumulator_reset(&acc);
    (void) servo_accumulator_push(&acc, 0x55U);
    (void) servo_accumulator_push(&acc, 0x55U);
    (void) servo_accumulator_push(&acc, 0x01U);
    (void) servo_accumulator_push(&acc, 0xFFU);   /* Length = 255 */
    ok(0U == acc.len, "越界的 Length 应当让组帧器复位");
}

/* 量程守卫：位置和时长越界必须在发出去之前被拦住。 */
static void test_range_guards(void)
{
    ok(FSP_SUCCESS != servo_move_time_write(1U, SERVO_POS_MAX + 1U, 100U),
       "位置超过 1000 应当被拒");
    ok(FSP_SUCCESS != servo_move_time_write(1U, 100U, SERVO_TIME_MAX_MS + 1U),
       "时长超过 30000 应当被拒");
    ok(FSP_SUCCESS != servo_move_time_wait_write(1U, SERVO_POS_MAX + 1U, 100U),
       "预装的位置越界同样应当被拒");
}

int main(void)
{
    printf("servo_bus 纯逻辑单测（编译的是固件里同一份 servo_bus.c）\n");

    test_manual_example();
    test_no_param();
    test_validate_rejects();
    test_build_guards();
    test_accumulator();

    /* 量程守卫要在总线打开之后才走到量程判断（没打开会先返回 NOT_OPEN，
     * 那样测不到想测的东西）。 */
    (void) servo_bus_init();
    test_range_guards();

    if (0 == g_failed)
    {
        printf("全部通过：%d 项\n", g_checks);
        return 0;
    }
    printf("%d / %d 项没过\n", g_failed, g_checks);
    return 1;
}
