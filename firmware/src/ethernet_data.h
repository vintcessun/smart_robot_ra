#ifndef ETHERNET_DATA_H
#define ETHERNET_DATA_H

#include <stdbool.h>
#include <stdint.h>
#include "bsp_api.h"
#include "nx_api.h"
#include "r_rmac_phy.h"
#include "r_ether_phy_api.h"
#include "r_layer3_switch.h"
#include "r_ether_api.h"
#include "r_rmac.h"
#include "rm_netxduo_ether.h"

FSP_HEADER

void dp83848_phy_target_initialize(rmac_phy_instance_ctrl_t * p_instance_ctrl);
bool dp83848_phy_target_link_partner_ability_get(rmac_phy_instance_ctrl_t * p_instance_ctrl,
                                                  uint32_t line_speed_duplex);

extern const ether_phy_instance_t g_rmac_phy0;
extern rmac_phy_instance_ctrl_t g_rmac_phy0_ctrl;
extern const ether_phy_cfg_t g_rmac_phy0_cfg;
extern const rmac_phy_extended_cfg_t g_rmac_phy0_extended_cfg;

extern const ether_switch_instance_t g_layer3_switch0;
extern layer3_switch_instance_ctrl_t g_layer3_switch0_ctrl;
extern const ether_switch_cfg_t g_layer3_switch0_cfg;

extern const ether_instance_t g_ether0;
extern rmac_instance_ctrl_t g_ether0_ctrl;
extern const ether_cfg_t g_ether0_cfg;

void rm_netxduo_ether_callback(ether_callback_args_t * p_args);
void g_netxduo_ether_0(NX_IP_DRIVER * driver_req_ptr);
extern rm_netxduo_ether_instance_t g_netxduo_ether_0_instance;

FSP_FOOTER
#endif
