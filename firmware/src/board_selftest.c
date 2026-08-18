/* 上电自检：把"外接模块到底在不在总线上"这件事查清楚。
 *
 * 起因：第一次真机跑起来时，摄像头（板载 USB）好好的，但 DP83848 的 PHY ID
 * 读出 FFFF、ES8311 在 0x18 第一条写就 NAK —— 两个外接跳线模块同时不应答。
 * 光看"失败"没法区分三种情况：模块没电 / 线接错 / 地址不是我以为的那个。
 *
 * 所以扫两条总线：
 *   · IIC2（P708/P709）扫 0x08..0x77 全部 7 位地址
 *   · MDIO（P414/P415，用位翻转，不经过 RMAC）扫 0..31 全部 PHY 地址
 *
 * 结论怎么读：
 *   · 一个都扫不到  -> 模块没供电，或者 SDA/SCL（MDIO/MDC）根本没接上
 *   · 扫到了但不是预期地址 -> 改代码里的地址常量
 *   · 扫到预期地址 -> 总线没问题，去查后面的初始化时序
 */
#include "board_selftest.h"
#include "audio_data.h"
#include "dp83848_phy.h"
#include "common_utils.h"
#include "tx_api.h"

/* ES8311 的 CE 脚决定地址：拉低 0x18，拉高 0x19。 */
#define ES8311_ADDR_LOW  (0x18U)
#define ES8311_ADDR_HIGH (0x19U)

static bool s_i2c_done;
static bool s_i2c_error;

/* 扫描期间临时接管 IIC2 的回调 —— es8311_codec.c 那个会写 g_es8311_diag，
 * 扫描时不想污染它。 */
static void scan_i2c_callback(i2c_master_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }
    s_i2c_error = (I2C_MASTER_EVENT_ABORTED == p_args->event);
    if (s_i2c_error || (I2C_MASTER_EVENT_TX_COMPLETE == p_args->event) ||
        (I2C_MASTER_EVENT_RX_COMPLETE == p_args->event))
    {
        s_i2c_done = true;
    }
}

static bool i2c_address_answers(uint8_t address)
{
    if (FSP_SUCCESS != g_es8311_i2c.p_api->slaveAddressSet(g_es8311_i2c.p_ctrl,
                                                           address,
                                                           I2C_MASTER_ADDR_MODE_7BIT))
    {
        return false;
    }

    /* 只写一个字节（寄存器地址 0x00）。设备在就 ACK，不在就 NAK。
     * 这不会改变任何寄存器 —— 只发地址和一个寄存器指针，不发数据。 */
    uint8_t probe = 0x00U;
    s_i2c_done = false;
    s_i2c_error = false;
    if (FSP_SUCCESS != g_es8311_i2c.p_api->write(g_es8311_i2c.p_ctrl, &probe, 1U, false))
    {
        return false;
    }

    uint32_t timeout_us = 20000U;
    while ((!s_i2c_done) && (timeout_us > 0U))
    {
        R_BSP_SoftwareDelay(10U, BSP_DELAY_UNITS_MICROSECONDS);
        timeout_us -= 10U;
    }
    if (!s_i2c_done)
    {
        (void) g_es8311_i2c.p_api->abort(g_es8311_i2c.p_ctrl);
        return false;
    }
    return !s_i2c_error;
}

void board_selftest_i2c(void)
{
    APP_PRINT("[自检] IIC2 (P708 SDA / P709 SCL) 扫描 0x08..0x77 …\r\n");

    /* 引脚先配成 IIC 外设 —— 和 es8311_codec_control_init() 做的一样。 */
    fsp_err_t err = R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_09,
                                    IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                                    IOPORT_PERIPHERAL_IIC);
    if (FSP_SUCCESS == err)
    {
        err = R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_07_PIN_08,
                              IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                              IOPORT_PERIPHERAL_IIC);
    }
    if (FSP_SUCCESS != err)
    {
        APP_PRINT("[自检] IIC2 引脚配置失败 0x%x\r\n", err);
        return;
    }

    /* 用一份临时配置打开：回调换成扫描用的，别的照抄。 */
    static i2c_master_cfg_t scan_cfg;
    scan_cfg = g_es8311_i2c_cfg;
    scan_cfg.p_callback = scan_i2c_callback;

    err = g_es8311_i2c.p_api->open(g_es8311_i2c.p_ctrl, &scan_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        APP_PRINT("[自检] IIC2 打开失败 0x%x（引脚复用没生效？）\r\n", err);
        return;
    }

    uint32_t found = 0U;
    for (uint8_t address = 0x08U; address <= 0x77U; address++)
    {
        if (i2c_address_answers(address))
        {
            found++;
            char const * who = "";
            if (ES8311_ADDR_LOW == address)
            {
                who = "  <- ES8311 (CE 低)";
            }
            else if (ES8311_ADDR_HIGH == address)
            {
                who = "  <- ES8311 (CE 高，要改 ES8311_I2C_ADDRESS)";
            }
            APP_PRINT("[自检]   0x%02x 有应答%s\r\n", address, who);
        }
    }

    (void) g_es8311_i2c.p_api->close(g_es8311_i2c.p_ctrl);

    if (0U == found)
    {
        APP_PRINT("[自检] IIC2 上一个器件都没有 —— 模块没供电（VCC5V + 3V3 两根都要接），"
                  "或者 SDA/SCL 没接到 P708/P709，或者没共地\r\n");
    }
    else
    {
        APP_PRINT("[自检] IIC2 共发现 %lu 个器件\r\n", (unsigned long) found);
    }
}

void board_selftest_mdio(void)
{
    APP_PRINT("[自检] MDIO (P414/P415，位翻转) 扫描 PHY 地址 0..31 …\r\n");

    uint32_t found = 0U;
    for (uint8_t phy = 0U; phy < 32U; phy++)
    {
        uint32_t id1 = 0xFFFFU;
        uint32_t id2 = 0xFFFFU;
        FSP_CRITICAL_SECTION_DEFINE;
        FSP_CRITICAL_SECTION_ENTER;
        fsp_err_t e1 = dp83848_phy_gpio_read(phy, 2U, &id1);   /* PHYIDR1 */
        fsp_err_t e2 = dp83848_phy_gpio_read(phy, 3U, &id2);   /* PHYIDR2 */
        FSP_CRITICAL_SECTION_EXIT;

        bool const valid = (FSP_SUCCESS == e1) && (FSP_SUCCESS == e2) &&
                           (0xFFFFU != id1) && (0x0000U != id1);
        if (valid)
        {
            found++;
            /* DP83848 的 ID 是 2000:5C9x。 */
            char const * who = ((0x2000U == id1) && (0x5C90U == (id2 & 0xFFF0U)))
                               ? "  <- DP83848" : "";
            APP_PRINT("[自检]   PHY %u: ID=%04x:%04x%s\r\n",
                      (unsigned) phy, (unsigned) id1, (unsigned) id2, who);
        }
    }

    if (0U == found)
    {
        APP_PRINT("[自检] MDIO 上一个 PHY 都没有 —— 模块没供电（VCC 3.3V），"
                  "或者 MDIO/MDC 没接到 P414/P415，或者没共地\r\n");
    }
    else
    {
        APP_PRINT("[自检] MDIO 共发现 %lu 个 PHY\r\n", (unsigned long) found);
    }
}

void board_selftest_run(void)
{
    APP_PRINT("\r\n===== 外接模块自检 =====\r\n");
    board_selftest_mdio();
    board_selftest_i2c();
    APP_PRINT("===== 自检结束 =====\r\n\r\n");
}
