#ifndef DP83848_PHY_H
#define DP83848_PHY_H

#include "r_rmac_phy.h"

typedef struct st_dp83848_phy_info
{
    uint16_t phy_id1;
    uint16_t phy_id2;
    uint16_t basic_status;
    uint16_t rmii_bypass;
} dp83848_phy_info_t;

void dp83848_phy_target_initialize(rmac_phy_instance_ctrl_t * p_instance_ctrl);

bool dp83848_phy_target_link_partner_ability_get(rmac_phy_instance_ctrl_t * p_instance_ctrl,
                                                  uint32_t                   line_speed_duplex);

fsp_err_t dp83848_phy_probe(ether_phy_instance_t const * p_phy, dp83848_phy_info_t * p_info);

bool dp83848_phy_id_is_valid(dp83848_phy_info_t const * p_info);

bool dp83848_phy_gpio_restart(uint8_t phy_address, dp83848_phy_info_t * p_info);

fsp_err_t dp83848_phy_gpio_read(uint8_t phy_address, uint8_t reg, uint32_t * p_data);

fsp_err_t dp83848_phy_gpio_write(uint8_t phy_address, uint8_t reg, uint32_t data);

#endif
