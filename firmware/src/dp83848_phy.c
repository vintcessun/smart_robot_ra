#include "dp83848_phy.h"
#include "hal_data.h"

#define DP83848_REG_BMSR             (0x01U)
#define DP83848_REG_PHYIDR1          (0x02U)
#define DP83848_REG_PHYIDR2          (0x03U)
#define DP83848_REG_RBR              (0x17U)

#define DP83848_RBR_RMII_MODE        (1U << 5)
#define DP83848_RBR_RMII_REV_1_0     (1U << 4)

#define DP83848_PHYIDR1_EXPECTED     (0x2000U)
#define DP83848_PHYIDR2_MODEL_MASK   (0xFFF0U)
#define DP83848_PHYIDR2_EXPECTED     (0x5C90U)

static void gpio_mdio_write_bit(uint32_t bit)
{
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                             bit ? BSP_IO_LEVEL_HIGH : BSP_IO_LEVEL_LOW);
    R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15, BSP_IO_LEVEL_HIGH);
    R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15, BSP_IO_LEVEL_LOW);
}

static uint32_t gpio_mdio_read_bit(void)
{
    bsp_io_level_t level = BSP_IO_LEVEL_HIGH;
    R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15, BSP_IO_LEVEL_HIGH);
    R_BSP_SoftwareDelay(1U, BSP_DELAY_UNITS_MICROSECONDS);
    (void) R_IOPORT_PinRead(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14, &level);
    (void) R_IOPORT_PinWrite(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15, BSP_IO_LEVEL_LOW);
    return (BSP_IO_LEVEL_HIGH == level) ? 1U : 0U;
}

static void gpio_mdio_write_bits(uint32_t value, uint32_t count)
{
    for (uint32_t mask = 1UL << (count - 1U); 0U != mask; mask >>= 1U)
    {
        gpio_mdio_write_bit((0U != (value & mask)) ? 1U : 0U);
    }
}

static uint16_t gpio_mdio_read_frame(uint8_t phy_address, uint8_t reg, bool * p_ack)
{
    uint16_t value = 0U;
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_HIGH);
    /* The RA8P1 RMAC can leave the shared management state machine between
     * frames.  Eight standard preambles reliably return the DP83848 parser to
     * idle before every software transaction. */
    for (uint32_t i = 0U; i < 8U; i++)
    {
        gpio_mdio_write_bits(0xFFFFFFFFU, 32U);
    }
    gpio_mdio_write_bits(0x01U, 2U);
    gpio_mdio_write_bits(0x02U, 2U);
    gpio_mdio_write_bits(phy_address, 5U);
    gpio_mdio_write_bits(reg, 5U);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
    *p_ack = (0U == gpio_mdio_read_bit());
    for (uint32_t bit = 0U; bit < 16U; bit++)
    {
        value = (uint16_t) ((value << 1U) | gpio_mdio_read_bit());
    }
    /* One idle clock with MDIO released terminates the Clause-22 frame. */
    (void) gpio_mdio_read_bit();
    return value;
}

static void gpio_mdio_write_frame(uint8_t phy_address, uint8_t reg, uint16_t value)
{
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_HIGH);
    for (uint32_t i = 0U; i < 8U; i++)
    {
        gpio_mdio_write_bits(0xFFFFFFFFU, 32U);
    }
    gpio_mdio_write_bits(0x01U, 2U);
    gpio_mdio_write_bits(0x01U, 2U);
    gpio_mdio_write_bits(phy_address, 5U);
    gpio_mdio_write_bits(reg, 5U);
    gpio_mdio_write_bits(0x02U, 2U);
    gpio_mdio_write_bits(value, 16U);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
    (void) gpio_mdio_read_bit();
}

bool dp83848_phy_gpio_restart(uint8_t phy_address, dp83848_phy_info_t * p_info)
{
    bool ack1 = false;
    bool ack2 = false;
    bool found = false;
    uint8_t active_address = phy_address;

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_LOW);
    /* A full address sweep also supplies the preamble/idle sequence needed to
     * recover a Clause-22 bus left mid-frame by a previous RMAC transaction. */
    for (uint8_t address = 0U; address < 32U; address++)
    {
        p_info->phy_id1 = gpio_mdio_read_frame(address, DP83848_REG_PHYIDR1, &ack1);
        p_info->phy_id2 = gpio_mdio_read_frame(address, DP83848_REG_PHYIDR2, &ack2);
        if (ack1 && ack2 && dp83848_phy_id_is_valid(p_info))
        {
            active_address = address;
            found = true;
            break;
        }
    }
    if (found)
    {
        /* Bring-up mode: fixed 100 Mbit/s full duplex. */
        gpio_mdio_write_frame(active_address, 0U, 0x2100U);
        p_info->basic_status = gpio_mdio_read_frame(active_address, DP83848_REG_BMSR, &ack1);
        p_info->basic_status = gpio_mdio_read_frame(active_address, DP83848_REG_BMSR, &ack1);
        p_info->rmii_bypass = gpio_mdio_read_frame(active_address, DP83848_REG_RBR, &ack2);
    }

    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_ETHER_RMII);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PERIPHERAL_PIN |
                           IOPORT_PERIPHERAL_ETHER_RMII);
    return found && ack1 && ack2 && dp83848_phy_id_is_valid(p_info);
}

static void gpio_mdio_begin(void)
{
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_LOW);
}

static void gpio_mdio_end(void)
{
    /* MDIO/MDC stay under GPIO control.  RMII frame traffic uses different
     * pins; returning these two pins to MPSM caused contention and 0xFFFF
     * reads on the external DP83848 module. */
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_14,
                           IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
    (void) R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_04_PIN_15,
                           IOPORT_CFG_DRIVE_MID | IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                           IOPORT_CFG_PORT_OUTPUT_LOW);
}

fsp_err_t dp83848_phy_gpio_read(uint8_t phy_address, uint8_t reg, uint32_t * p_data)
{
    bool ack = false;

    FSP_ERROR_RETURN(NULL != p_data, FSP_ERR_INVALID_POINTER);
    gpio_mdio_begin();
    *p_data = gpio_mdio_read_frame(phy_address, reg, &ack);
    gpio_mdio_end();

    return ack ? FSP_SUCCESS : FSP_ERR_ETHER_PHY_ERROR_LINK;
}

fsp_err_t dp83848_phy_gpio_write(uint8_t phy_address, uint8_t reg, uint32_t data)
{
    gpio_mdio_begin();
    gpio_mdio_write_frame(phy_address, reg, (uint16_t) data);
    gpio_mdio_end();
    return FSP_SUCCESS;
}

/* Called by r_rmac_phy after the PHY software reset and before auto-negotiation starts. */
void dp83848_phy_target_initialize (rmac_phy_instance_ctrl_t * p_instance_ctrl)
{
    FSP_PARAMETER_NOT_USED(p_instance_ctrl);
    /* The startup probe already verified RBR=0x0021 (RMII mode). */
}

bool dp83848_phy_target_link_partner_ability_get (rmac_phy_instance_ctrl_t * p_instance_ctrl,
                                                   uint32_t                   line_speed_duplex)
{
    FSP_PARAMETER_NOT_USED(p_instance_ctrl);
    FSP_PARAMETER_NOT_USED(line_speed_duplex);

    /* DP83848 supports 10/100 Mbit/s, half and full duplex auto-negotiation. */
    return true;
}

fsp_err_t dp83848_phy_probe (ether_phy_instance_t const * p_phy, dp83848_phy_info_t * p_info)
{
    fsp_err_t err;
    uint32_t  value = 0U;

    FSP_ASSERT(NULL != p_phy);
    FSP_ASSERT(NULL != p_info);

    err = p_phy->p_api->read(p_phy->p_ctrl, DP83848_REG_PHYIDR1, &value);
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);
    p_info->phy_id1 = (uint16_t) value;

    err = p_phy->p_api->read(p_phy->p_ctrl, DP83848_REG_PHYIDR2, &value);
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);
    p_info->phy_id2 = (uint16_t) value;

    /* BMSR link status is latched low, so read it twice and keep the current value. */
    err = p_phy->p_api->read(p_phy->p_ctrl, DP83848_REG_BMSR, &value);
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);
    err = p_phy->p_api->read(p_phy->p_ctrl, DP83848_REG_BMSR, &value);
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);
    p_info->basic_status = (uint16_t) value;

    err = p_phy->p_api->read(p_phy->p_ctrl, DP83848_REG_RBR, &value);
    FSP_ERROR_RETURN(FSP_SUCCESS == err, err);
    p_info->rmii_bypass = (uint16_t) value;

    return FSP_SUCCESS;
}

bool dp83848_phy_id_is_valid (dp83848_phy_info_t const * p_info)
{
    FSP_ASSERT(NULL != p_info);

    return (DP83848_PHYIDR1_EXPECTED == p_info->phy_id1) &&
           (DP83848_PHYIDR2_EXPECTED == (p_info->phy_id2 & DP83848_PHYIDR2_MODEL_MASK));
}
