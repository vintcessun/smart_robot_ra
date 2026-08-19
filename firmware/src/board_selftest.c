/* 上电自检：把"外接模块到底在不在总线上、线通不通、模块有没有电"查清楚。
 *
 * 起因：真机第一次跑起来，板载 USB 摄像头一切正常（99 fps），但两个外接模块
 * 同时不应答 —— DP83848 的 PHY ID 读出 FFFF、ES8311 在 0x18 第一条寄存器写就
 * 被 NAK。接线已确认无误、以前也跑通过，所以要用测量而不是猜来定位。
 *
 * 四组测试，从最根本的往上走：
 *
 *  1. 驱动-回读（pin_drive_test）
 *     把一个脚配成开漏输出拉低、读自己；再释放成不带内部上拉的输入、再读。
 *     - 拉低时读到 1  -> 这根线被短到电源了，或者根本没到排针
 *     - 释放后读到 1  -> 线上有**活着的**外部上拉
 *     - 释放后读到 0  -> 没有上拉，**或者上拉挂的那条电源轨是死的**
 *     最后一条是关键：WeAct ES8311 模块的 I2C 上拉 R9/R10 是 2 kΩ 接到 VDD33，
 *     而 VDD33 是模块上 U4(ME6231A33) 从 VCC 降压产生的。模块没电时这两个电阻
 *     反过来把总线**主动拉低** —— 所以"释放后读 0"直接指向模块供电。
 *
 *  2. 位翻转 I2C 扫描，正接 + SDA/SCL 对调
 *     绕开 IIC2 外设本身。位翻转能扫到而硬件外设扫不到 -> 问题在外设配置；
 *     对调方向能扫到 -> 两根线插反了。
 *
 *  3. 位翻转 MDIO 扫描，正接 + MDIO/MDC 对调（同上）
 *
 *  4. 时钟脚采样：P905（DP83848 给的 50 MHz 参考时钟）和 P713（GPT2 出的 MCLK）。
 *     恒定不变就说明那一路时钟没起来。
 */
#include "board_selftest.h"
#include "audio_data.h"
#include "dp83848_phy.h"
#include "common_utils.h"
#include "tx_api.h"

/* ES8311 的 CE 脚决定地址：拉低 0x18，拉高 0x19。 */
#define ES8311_ADDR_LOW  (0x18U)
#define ES8311_ADDR_HIGH (0x19U)

/* 自检结果也存一份到内存里，用 J-Link 直接读。
 *
 * 为什么不能只靠 RTT：视频线程每秒刷一行、UI 线程每 10 秒刷两行，MCLK 复测那
 * 一轮的输出实测被挤掉过两次 —— 而那一轮恰恰是判定 codec 在不在的关键。
 *
 *  [0] 魔数 0x5E1F7E57，确认这块内存被写过
 *  [1] MCLK 起来后：位翻转 I2C 正接扫到几个
 *  [2] MCLK 起来后：位翻转 I2C 对调扫到几个
 *  [3] MCLK 起来后：扫到的第一个地址（没有则 0xFF）
 *  [4] MCLK 起来后：P713 在 64 次采样里有几次是高
 *  [5] MCLK 起来后：P905 在 64 次采样里有几次是高
 *  [6] 上电那轮：MDIO 正接扫到几个
 *  [7] 上电那轮：MDIO 对调扫到几个
 */
volatile uint32_t g_selftest_result[8];

/* i2c_scan_with 扫到的第一个地址，没有则 0xFF。 */
static uint8_t s_first_addr = 0xFFU;

#define PIN_SDA   BSP_IO_PORT_07_PIN_08
#define PIN_SCL   BSP_IO_PORT_07_PIN_09
#define PIN_MCK   BSP_IO_PORT_07_PIN_13
#define PIN_MDIO  BSP_IO_PORT_04_PIN_14
#define PIN_MDC   BSP_IO_PORT_04_PIN_15
#define PIN_REF50 BSP_IO_PORT_09_PIN_05

#define CFG_OD_LOW  (IOPORT_CFG_NMOS_ENABLE | IOPORT_CFG_PORT_DIRECTION_OUTPUT | \
                     IOPORT_CFG_PORT_OUTPUT_LOW)
#define CFG_IN_FREE (IOPORT_CFG_PORT_DIRECTION_INPUT)   /* 不带内部上拉 */

/* ------------------------------------------------------------ 1. 驱动-回读 */

static void pin_drive_test(bsp_io_port_pin_t pin, char const * name)
{
    bsp_io_level_t low_level  = BSP_IO_LEVEL_HIGH;
    bsp_io_level_t free_level = BSP_IO_LEVEL_LOW;

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, pin, CFG_OD_LOW);
    R_BSP_SoftwareDelay(200U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinRead(&g_ioport_ctrl, pin, &low_level);

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, pin, CFG_IN_FREE);
    R_BSP_SoftwareDelay(200U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinRead(&g_ioport_ctrl, pin, &free_level);

    char const * verdict;
    if (BSP_IO_LEVEL_LOW != low_level)
    {
        verdict = "!! 拉不低 -- 被短到电源，或者压根没到排针";
    }
    else if (BSP_IO_LEVEL_HIGH == free_level)
    {
        verdict = "线通，外部上拉是活的（模块那侧有电）";
    }
    else
    {
        verdict = "线通，但释放后仍是低 -- 没上拉，或上拉挂的电源轨是死的";
    }

    APP_PRINT("[自检]   %-11s 拉低读=%u 释放读=%u   %s\r\n",
              name,
              (unsigned) ((BSP_IO_LEVEL_HIGH == low_level) ? 1U : 0U),
              (unsigned) ((BSP_IO_LEVEL_HIGH == free_level) ? 1U : 0U),
              verdict);
}

void board_selftest_pins(void)
{
    APP_PRINT("[自检] 驱动-回读（开漏拉低 -> 读自己；释放为无上拉输入 -> 再读）\r\n");
    pin_drive_test(PIN_SDA,  "P708 SDA");
    pin_drive_test(PIN_SCL,  "P709 SCL");
    pin_drive_test(PIN_MDIO, "P414 MDIO");
    pin_drive_test(PIN_MDC,  "P415 MDC");
    APP_PRINT("[自检]   参考：ES8311 模块的 SDA/SCL 上拉是 2k 接 VDD33，"
              "VDD33 由模块上 LDO 从 VCC 降压得到 -- 释放读 0 即指向 VCC 那一路没电\r\n");
}

/* ------------------------------------------------------- 2/3. 位翻转总线扫描 */

static bsp_io_port_pin_t s_dat_pin;
static bsp_io_port_pin_t s_clk_pin;

static void bb_delay(void)
{
    R_BSP_SoftwareDelay(2U, BSP_DELAY_UNITS_MICROSECONDS);
}

/* --- I2C --- */

static void i2c_sda(bool high)
{
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_dat_pin, high ? CFG_IN_FREE : CFG_OD_LOW);
}

static void i2c_scl(bool high)
{
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_clk_pin, high ? CFG_IN_FREE : CFG_OD_LOW);
}

static bool i2c_sda_read(void)
{
    bsp_io_level_t level = BSP_IO_LEVEL_LOW;
    (void) R_IOPORT_PinRead(&g_ioport_ctrl, s_dat_pin, &level);
    return (BSP_IO_LEVEL_HIGH == level);
}

static void i2c_start(void)
{
    i2c_sda(true);  bb_delay();
    i2c_scl(true);  bb_delay();
    i2c_sda(false); bb_delay();
    i2c_scl(false); bb_delay();
}

static void i2c_stop(void)
{
    i2c_sda(false); bb_delay();
    i2c_scl(true);  bb_delay();
    i2c_sda(true);  bb_delay();
}

/* 返回 true = 收到 ACK（从机把 SDA 拉低）。 */
static bool i2c_write_byte(uint8_t value)
{
    for (uint32_t i = 0U; i < 8U; i++)
    {
        i2c_sda(0U != (value & 0x80U));
        bb_delay();
        i2c_scl(true);
        bb_delay();
        i2c_scl(false);
        value = (uint8_t) (value << 1U);
    }
    /* 第 9 个时钟：主机释放 SDA，看从机拉不拉低 */
    i2c_sda(true);
    bb_delay();
    i2c_scl(true);
    bb_delay();
    bool const ack = !i2c_sda_read();
    i2c_scl(false);
    bb_delay();
    return ack;
}

/* 一个地址探三次，三次都 ACK 才算数。
 *
 * 为什么要三次：位翻转的边沿是软件延时凑出来的，偶发的一次误读会冒出几个
 * 根本不存在的地址（实测就见过 0x12/0x23/0x32 这种一看就不像器件的组合）。
 * 真器件不会时有时无。 */
static bool i2c_address_acks(uint8_t addr)
{
    for (uint32_t attempt = 0U; attempt < 3U; attempt++)
    {
        i2c_start();
        bool const ack = i2c_write_byte((uint8_t) (addr << 1U));   /* 写方向 */
        i2c_stop();
        if (!ack)
        {
            return false;
        }
        R_BSP_SoftwareDelay(50U, BSP_DELAY_UNITS_MICROSECONDS);
    }
    return true;
}

static uint32_t i2c_scan_with(bsp_io_port_pin_t sda, bsp_io_port_pin_t scl,
                              char const * label)
{
    s_dat_pin = sda;
    s_clk_pin = scl;

    /* 先放 9 个时钟把可能卡住的从机放出来 */
    i2c_sda(true);
    for (uint32_t i = 0U; i < 9U; i++)
    {
        i2c_scl(true);  bb_delay();
        i2c_scl(false); bb_delay();
    }
    i2c_stop();

    uint32_t found = 0U;
    for (uint8_t addr = 0x08U; addr <= 0x77U; addr++)
    {
        if (i2c_address_acks(addr))
        {
            found++;
            if (0xFFU == s_first_addr)
            {
                s_first_addr = addr;
            }
            char const * who = "";
            if (ES8311_ADDR_LOW == addr)
            {
                who = "  <- ES8311 (CE 低)";
            }
            else if (ES8311_ADDR_HIGH == addr)
            {
                who = "  <- ES8311 (CE 高)";
            }
            APP_PRINT("[自检]   %s 0x%02x 有 ACK%s\r\n", label, addr, who);
        }
    }
    return found;
}

void board_selftest_i2c_bitbang(void)
{
    APP_PRINT("[自检] 位翻转 I2C 扫描（绕开 IIC2 外设），正接 + SDA/SCL 对调\r\n");
    uint32_t const normal  = i2c_scan_with(PIN_SDA, PIN_SCL, "正接");
    uint32_t const swapped = i2c_scan_with(PIN_SCL, PIN_SDA, "对调");

    if ((0U == normal) && (0U == swapped))
    {
        APP_PRINT("[自检]   两个方向都没有 ACK -- 排除了 SDA/SCL 插反，"
                  "也排除了 IIC2 外设配置（位翻转没用到外设）\r\n");
    }
    else if (swapped > normal)
    {
        APP_PRINT("[自检]   !! SDA/SCL 接反了：模块 SDA 应接 P708、SCL 应接 P709\r\n");
    }
    else
    {
        APP_PRINT("[自检]   正接方向有器件 -- 说明 IIC2 外设那条路的配置有问题\r\n");
    }

    /* 还给 IIC2 外设 */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_SCL,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_IIC);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_SDA,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_IIC);
}

/* --- MDIO（Clause-22） --- */

static void bb_write_bit(uint32_t bit)
{
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_dat_pin,
                             (0U != bit) ? BSP_IO_LEVEL_HIGH : BSP_IO_LEVEL_LOW);
    bb_delay();
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_clk_pin, BSP_IO_LEVEL_HIGH);
    bb_delay();
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_clk_pin, BSP_IO_LEVEL_LOW);
}

static uint32_t bb_read_bit(void)
{
    bsp_io_level_t level = BSP_IO_LEVEL_LOW;
    bb_delay();
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_clk_pin, BSP_IO_LEVEL_HIGH);
    bb_delay();
    (void) R_IOPORT_PinRead(&g_ioport_ctrl, s_dat_pin, &level);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_clk_pin, BSP_IO_LEVEL_LOW);
    return (BSP_IO_LEVEL_HIGH == level) ? 1U : 0U;
}

static void bb_write_bits(uint32_t value, uint32_t count)
{
    for (uint32_t mask = 1UL << (count - 1U); mask != 0U; mask >>= 1U)
    {
        bb_write_bit((0U != (value & mask)) ? 1U : 0U);
    }
}

static uint16_t mdio_read_reg(uint8_t phy_address, uint8_t reg, bool * p_ack)
{
    uint32_t const out_cfg = IOPORT_CFG_DRIVE_HIGH | IOPORT_CFG_PORT_DIRECTION_OUTPUT;
    uint32_t const in_cfg  = IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE;

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_clk_pin, out_cfg);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, s_clk_pin, BSP_IO_LEVEL_LOW);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_dat_pin, out_cfg);

    bb_write_bits(0xFFFFFFFFU, 32U);   /* preamble */
    bb_write_bits(0x01U, 2U);          /* ST = 01 */
    bb_write_bits(0x02U, 2U);          /* OP = 10 (read) */
    bb_write_bits(phy_address, 5U);
    bb_write_bits(reg, 5U);

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, s_dat_pin, in_cfg);
    *p_ack = (0U == bb_read_bit());    /* TA：PHY 在就把这一位拉低 */

    uint16_t value = 0U;
    for (uint32_t i = 0U; i < 16U; i++)
    {
        value = (uint16_t) ((value << 1U) | bb_read_bit());
    }
    return value;
}

static uint32_t mdio_scan_with(bsp_io_port_pin_t data_pin,
                               bsp_io_port_pin_t clock_pin,
                               char const *      label)
{
    s_dat_pin = data_pin;
    s_clk_pin = clock_pin;

    uint32_t found = 0U;
    for (uint8_t phy = 0U; phy < 32U; phy++)
    {
        bool ack1 = false;
        bool ack2 = false;
        FSP_CRITICAL_SECTION_DEFINE;
        FSP_CRITICAL_SECTION_ENTER;
        uint16_t id1 = mdio_read_reg(phy, 2U, &ack1);
        uint16_t id2 = mdio_read_reg(phy, 3U, &ack2);
        FSP_CRITICAL_SECTION_EXIT;

        if (ack1 && (0xFFFFU != id1) && (0x0000U != id1))
        {
            found++;
            char const * who = ((0x2000U == id1) && (0x5C90U == (id2 & 0xFFF0U)))
                               ? "  <- DP83848" : "";
            APP_PRINT("[自检]   %s PHY %u: ID=%04x:%04x%s\r\n",
                      label, (unsigned) phy, (unsigned) id1, (unsigned) id2, who);
        }
    }
    return found;
}

void board_selftest_mdio(void)
{
    APP_PRINT("[自检] 位翻转 MDIO 扫描，正接 + MDIO/MDC 对调\r\n");
    uint32_t const normal  = mdio_scan_with(PIN_MDIO, PIN_MDC, "正接");
    uint32_t const swapped = mdio_scan_with(PIN_MDC, PIN_MDIO, "对调");
    g_selftest_result[6] = normal;
    g_selftest_result[7] = swapped;

    if ((0U == normal) && (0U == swapped))
    {
        APP_PRINT("[自检]   两个方向、全部 32 个地址都没有 PHY 应答\r\n");
    }
    else if (swapped > normal)
    {
        APP_PRINT("[自检]   !! MDIO/MDC 接反了\r\n");
    }

    /* 还给以太网外设 */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_MDIO,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_ETHER_RMII);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_MDC,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_ETHER_RMII);
}

/* ------------------------------------------------------------- 4. 时钟采样 */

static uint32_t clock_sample(bsp_io_port_pin_t pin, char const * name)
{
    uint32_t ones = 0U;
    for (uint32_t i = 0U; i < 64U; i++)
    {
        bsp_io_level_t level = BSP_IO_LEVEL_LOW;
        (void) R_IOPORT_PinRead(&g_ioport_ctrl, pin, &level);
        if (BSP_IO_LEVEL_HIGH == level)
        {
            ones++;
        }
        R_BSP_SoftwareDelay(3U, BSP_DELAY_UNITS_MICROSECONDS);
    }
    APP_PRINT("[自检]   %-13s 64 次采样里 %lu 次高 -- %s\r\n",
              name, (unsigned long) ones,
              ((ones > 4U) && (ones < 60U)) ? "在翻转（时钟活着）"
                                            : "恒定不变（这一路时钟没起来）");
    return ones;
}

void board_selftest_clocks(void)
{
    APP_PRINT("[自检] 时钟脚采样\r\n");
    (void) clock_sample(PIN_REF50, "P905 REF50CK");
    (void) clock_sample(PIN_MCK,   "P713 MCLK");
}

/* ------------------------------------------------------------------ 总入口 */

void board_selftest_run(void)
{
    APP_PRINT("\r\n===== 外接模块自检（上电，MCLK 尚未启动）=====\r\n");
    board_selftest_pins();
    board_selftest_i2c_bitbang();
    board_selftest_mdio();
    board_selftest_clocks();
    APP_PRINT("[自检] 注意：这一轮 P713 MCLK 必然是静止的（GPT2 还没起），"
              "ES8311 扫不到也说明不了问题 —— 见 MCLK 起来后的那一轮\r\n");
    APP_PRINT("===== 自检结束 =====\r\n\r\n");
}

void board_selftest_after_mclk(void)
{
    APP_PRINT("\r\n===== MCLK 起来之后的复测 =====\r\n");

    /* ES8311 的 I2C 状态机要靠 MCLK 才转，所以这一轮才是判定它在不在的那次。
     * 结果同时写进 g_selftest_result —— RTT 在视频/UI 线程刷屏时会丢包，
     * 而这一轮的数据不能丢。 */
    uint32_t const ref50_ones = clock_sample(PIN_REF50, "P905 REF50CK");
    uint32_t const mclk_ones  = clock_sample(PIN_MCK,   "P713 MCLK");

    s_first_addr = 0xFFU;
    uint32_t const normal  = i2c_scan_with(PIN_SDA, PIN_SCL, "正接");
    uint32_t const swapped = i2c_scan_with(PIN_SCL, PIN_SDA, "对调");

    /* 扫完把两个脚还给 IIC2 外设，后面 codec 初始化要用 */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_SCL,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_IIC);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, PIN_SDA,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_IIC);

    g_selftest_result[0] = 0x5E1F7E57UL;
    g_selftest_result[1] = normal;
    g_selftest_result[2] = swapped;
    g_selftest_result[3] = s_first_addr;
    g_selftest_result[4] = mclk_ones;
    g_selftest_result[5] = ref50_ones;

    APP_PRINT("[自检] MCLK 后：I2C 正接=%lu 对调=%lu 首地址=0x%02x  MCLK高=%lu/64\r\n",
              (unsigned long) normal, (unsigned long) swapped,
              (unsigned) s_first_addr, (unsigned long) mclk_ones);
    APP_PRINT("[自检] 判读：P713 在翻转 + 0x18 有 ACK  -> codec 正常，往下走初始化\r\n");
    APP_PRINT("[自检]       P713 在翻转 + 扫不到       -> MCLK 有了 codec 仍不答，查 codec 供电/CE\r\n");
    APP_PRINT("[自检]       P713 静止                  -> GPT2 没出时钟，问题在 MCU 侧\r\n");
    APP_PRINT("===== 复测结束 =====\r\n\r\n");
}
