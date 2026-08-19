#include "mr_transport.h"
#include "mr_protocol.h"
#include "ethernet_data.h"
#include "dp83848_phy.h"
#include "common_utils.h"
#include <string.h>

#define RA8P1_IP_ADDRESS       IP_ADDRESS(169, 254, 1, 10)   /* 临时：配合 PC 的 link-local 网段做端到端验证 */
#define RA8P1_NETMASK          IP_ADDRESS(255, 255, 0, 0)
#define PC_IP_ADDRESS_DEFAULT  IP_ADDRESS(169, 254, 113, 49)

#define NETWORK_PACKET_SIZE    (1536U)
/* 三条通道共用这一个池：视频每帧十几个分片、音频每秒 50 包、控制口零星。
 * 原来只有视频时是 40，加了音频和控制口之后提到 56。 */
#define NETWORK_PACKET_COUNT   (56U)
#define NETWORK_IP_STACK_SIZE  (4096U)
#define NETWORK_ARP_CACHE_SIZE (1024U)

static NX_PACKET_POOL g_mr_packet_pool;
static NX_IP          g_mr_ip;
static NX_UDP_SOCKET  g_mr_socket[3];

/* 上位机地址。默认写死，收到任何一个控制包之后改成实际来源 —— 这样 PC 换 IP
 * 也能继续下发，而不是对着一个不存在的地址发。 */
static volatile ULONG g_pc_address = PC_IP_ADDRESS_DEFAULT;

static uint8_t g_mr_packet_memory[NETWORK_PACKET_COUNT *
                                  (NETWORK_PACKET_SIZE + sizeof(NX_PACKET))]
                                  BSP_ALIGN_VARIABLE(BSP_STACK_ALIGNMENT);
static uint8_t g_mr_ip_stack[NETWORK_IP_STACK_SIZE]
                             BSP_ALIGN_VARIABLE(BSP_STACK_ALIGNMENT);
static uint8_t g_mr_arp_cache[NETWORK_ARP_CACHE_SIZE] BSP_ALIGN_VARIABLE(4);

static UINT const g_mr_port[3] = {MR_PORT_VIDEO, MR_PORT_AUDIO, MR_PORT_CTRL};

uint32_t mr_uptime_ms(void)
{
    /* 本工程 ra_cfg/fsp_cfg/azure/tx/tx_user.h 里 TX_TIMER_TICKS_PER_SECOND = 1000，
     * 也就是 1 tick = 1 ms。
     *
     * 不要写成 (ticks * 1000) / TICKS —— 那个乘法在 u32 上 71 分钟就溢出了。
     * 先整除再取余，任何 tick 率下都不溢出，u32 能撑到 49 天。 */
    ULONG const ticks = tx_time_get();
    uint32_t const seconds   = (uint32_t) (ticks / TX_TIMER_TICKS_PER_SECOND);
    uint32_t const remainder = (uint32_t) (ticks % TX_TIMER_TICKS_PER_SECOND);
    return (seconds * 1000U) + ((remainder * 1000U) / TX_TIMER_TICKS_PER_SECOND);
}

UINT mr_transport_init(void)
{
    UINT status;
    ULONG actual_status = 0U;
    dp83848_phy_info_t phy_info = {0};

    nx_system_initialize();

    /* Synchronize Clause-22 and restart auto-negotiation before RMAC owns the
     * MDIO/MDC pins.  This is the same GPIO sequence used by the validated
     * standalone diagnostic. */
    FSP_CRITICAL_SECTION_DEFINE;
    FSP_CRITICAL_SECTION_ENTER;
    bool early_gpio_ok = dp83848_phy_gpio_restart(3U, &phy_info);
    FSP_CRITICAL_SECTION_EXIT;
    APP_PRINT("DP83848 early GPIO-MDIO restart=%u ID=%04x:%04x BMSR=%04x RBR=%04x\r\n",
              early_gpio_ok ? 1U : 0U, phy_info.phy_id1, phy_info.phy_id2,
              phy_info.basic_status, phy_info.rmii_bypass);

    status = nx_packet_pool_create(&g_mr_packet_pool,
                                   "MR packet pool",
                                   NETWORK_PACKET_SIZE,
                                   g_mr_packet_memory,
                                   sizeof(g_mr_packet_memory));
    if (NX_SUCCESS != status)
    {
        return status;
    }

    status = nx_ip_create(&g_mr_ip,
                          "RA8P1 smart_robot 192.168.1.10",
                          RA8P1_IP_ADDRESS,
                          RA8P1_NETMASK,
                          &g_mr_packet_pool,
                          g_netxduo_ether_0,
                          g_mr_ip_stack,
                          sizeof(g_mr_ip_stack),
                          2U);
    if (NX_SUCCESS != status)
    {
        return status;
    }

    /* nx_ip_create starts the IP helper thread asynchronously.  Do not touch
     * the PHY instance until the NetX driver has completed RMAC/PHY open. */
    status = nx_ip_status_check(&g_mr_ip,
                                NX_IP_INITIALIZE_DONE,
                                &actual_status,
                                5U * TX_TIMER_TICKS_PER_SECOND);
    if (NX_SUCCESS != status)
    {
        APP_PRINT("NetX driver initialization timeout: 0x%x status=0x%lx\r\n",
                  status, (unsigned long) actual_status);
        return status;
    }

    status = nx_arp_enable(&g_mr_ip, g_mr_arp_cache, sizeof(g_mr_arp_cache));
    if (NX_SUCCESS != status)
    {
        return status;
    }
    status = nx_icmp_enable(&g_mr_ip);
    if (NX_SUCCESS != status)
    {
        return status;
    }
    status = nx_udp_enable(&g_mr_ip);
    if (NX_SUCCESS != status)
    {
        return status;
    }

    static CHAR * const socket_names[3] = {
        (CHAR *) "MR video", (CHAR *) "MR audio", (CHAR *) "MR ctrl"
    };
    for (uint32_t i = 0U; i < 3U; i++)
    {
        status = nx_udp_socket_create(&g_mr_ip,
                                      &g_mr_socket[i],
                                      socket_names[i],
                                      NX_IP_NORMAL,
                                      NX_FRAGMENT_OKAY,
                                      NX_IP_TIME_TO_LIVE,
                                      64U);
        if (NX_SUCCESS != status)
        {
            return status;
        }
        status = nx_udp_socket_bind(&g_mr_socket[i], g_mr_port[i], TX_WAIT_FOREVER);
        if (NX_SUCCESS != status)
        {
            return status;
        }
    }

    /* ESWM port 1 is the populated RMII port.  Select it explicitly before
     * Clause-22 diagnostics; the first asynchronous NetX sample can otherwise
     * be the expected transient 0x0000/0xFFFF pair. */
    fsp_err_t select_err = R_RMAC_PHY_ChipSelect(g_rmac_phy0.p_ctrl, 1U);
    tx_thread_sleep(10U);
    rmac_phy_extended_cfg_t const * active_extend =
        (rmac_phy_extended_cfg_t const *) g_rmac_phy0_ctrl.p_ether_phy_cfg->p_extend;
    uint32_t active_index = g_rmac_phy0_ctrl.phy_lsi_cfg_index;
    uint32_t active_address = active_extend->p_phy_lsi_cfg_list[active_index]->address;
    APP_PRINT("DP83848 active config: index=%lu address=%lu\r\n",
              (unsigned long) active_index, (unsigned long) active_address);
    /* Serialize the four diagnostic MDIO frames against the NetX link timer. */
    FSP_CRITICAL_SECTION_ENTER;
    fsp_err_t phy_err = dp83848_phy_probe(&g_rmac_phy0, &phy_info);
    FSP_CRITICAL_SECTION_EXIT;
    if ((FSP_SUCCESS == phy_err) && dp83848_phy_id_is_valid(&phy_info))
    {
        APP_PRINT("DP83848 select=%d ID=%04x:%04x BMSR=%04x RBR=%04x\r\n",
                  select_err,
                  phy_info.phy_id1, phy_info.phy_id2,
                  phy_info.basic_status, phy_info.rmii_bypass);
    }
    else
    {
        APP_PRINT("DP83848 MDIO probe failed: select=%d err=%d ID=%04x:%04x BMSR=%04x RBR=%04x\r\n",
                  select_err, phy_err, phy_info.phy_id1, phy_info.phy_id2,
                  phy_info.basic_status, phy_info.rmii_bypass);
        /* Do not restart auto-negotiation here.  A missed ACK on a diagnostic
         * register is non-fatal and a second restart delays the actual link. */
    }

    /* 打印真实取值。这行以前把 "192.168.1.10/24" 写死在字符串里，而
     * RA8P1_IP_ADDRESS 早已改成 link-local 段 —— 日志和代码不符，会把人
     * 带到完全错误的方向上去查（实测就浪费了一轮排查）。 */
    APP_PRINT("MR v1 up: %u.%u.%u.%u/%u -> PC %u.%u.%u.%u  video:%u audio:%u ctrl:%u\r\n",
              (unsigned) ((RA8P1_IP_ADDRESS >> 24) & 0xFF), (unsigned) ((RA8P1_IP_ADDRESS >> 16) & 0xFF),
              (unsigned) ((RA8P1_IP_ADDRESS >> 8) & 0xFF), (unsigned) (RA8P1_IP_ADDRESS & 0xFF),
              (unsigned) __builtin_popcount(RA8P1_NETMASK),
              (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 24) & 0xFF), (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 16) & 0xFF),
              (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 8) & 0xFF), (unsigned) (PC_IP_ADDRESS_DEFAULT & 0xFF),
              (unsigned) MR_PORT_VIDEO, (unsigned) MR_PORT_AUDIO, (unsigned) MR_PORT_CTRL);
    return NX_SUCCESS;
}

bool mr_transport_link_ready(void)
{
    ULONG link_state = 0U;
    return (NX_SUCCESS == nx_ip_status_check(&g_mr_ip, NX_IP_LINK_ENABLED,
                                             &link_state, NX_NO_WAIT));
}

bool mr_send(mr_channel_t channel,
             uint8_t      kind,
             uint16_t     seq,
             uint8_t      frag,
             uint8_t      frags,
             uint32_t     ts_ms,
             void const * p_payload,
             uint32_t     payload_len)
{
    if ((channel > MR_CHANNEL_CTRL) || (payload_len > MR_MAX_PAYLOAD) || (0U == frags))
    {
        return false;
    }

    mr_header_t header;
    mr_header_fill(&header, kind, seq, frag, frags, ts_ms);

    NX_PACKET * packet = NX_NULL;
    UINT status = nx_packet_allocate(&g_mr_packet_pool, &packet, NX_UDP_PACKET, NX_NO_WAIT);
    if (NX_SUCCESS != status)
    {
        return false;
    }

    status = nx_packet_data_append(packet, &header, sizeof(header),
                                   &g_mr_packet_pool, NX_NO_WAIT);
    if ((NX_SUCCESS == status) && (payload_len > 0U))
    {
        status = nx_packet_data_append(packet, (void *) p_payload, payload_len,
                                       &g_mr_packet_pool, NX_NO_WAIT);
    }
    if (NX_SUCCESS == status)
    {
        status = nx_udp_socket_send(&g_mr_socket[channel], packet,
                                    g_pc_address, g_mr_port[channel]);
    }
    if (NX_SUCCESS != status)
    {
        nx_packet_release(packet);
        return false;
    }
    return true;
}

UINT mr_ctrl_receive(NX_PACKET ** pp_packet, ULONG wait_option)
{
    UINT status = nx_udp_socket_receive(&g_mr_socket[MR_CHANNEL_CTRL], pp_packet, wait_option);
    if (NX_SUCCESS == status)
    {
        ULONG source_ip = 0U;
        /* nx_udp_source_extract() 的第三个形参是 UINT*，不是 ULONG* —— 在 32 位
         * ARM 上两者宽度相同所以能跑，但类型不符是实打实的警告，按原型来。 */
        UINT  source_port = 0U;
        if (NX_SUCCESS == nx_udp_source_extract(*pp_packet, &source_ip, &source_port))
        {
            /* 学习上位机地址：默认值只在第一次收到包之前有效。 */
            g_pc_address = source_ip;
        }
    }
    return status;
}

void mr_transport_dump_stats(void)
{
    /* NetX 自己的计数器：能区分"应用以为发出去了"和"协议栈/驱动其实丢了"。 */
    ULONG sent = 0U, bytes_sent = 0U, rcvd = 0U, bytes_rcvd = 0U;
    ULONG invalid = 0U, rx_dropped = 0U, checksum_err = 0U;
    (void) nx_udp_socket_info_get(&g_mr_socket[MR_CHANNEL_VIDEO], &sent, &bytes_sent,
                                  &rcvd, &bytes_rcvd, &invalid, &rx_dropped, &checksum_err);
    ULONG a_sent = 0U, a_bytes = 0U;
    (void) nx_udp_socket_info_get(&g_mr_socket[MR_CHANNEL_AUDIO], &a_sent, &a_bytes,
                                  NX_NULL, NX_NULL, NX_NULL, NX_NULL, NX_NULL);

    ULONG ip_tx = 0U, ip_tx_bytes = 0U, ip_rx = 0U, ip_rx_bytes = 0U;
    ULONG ip_invalid = 0U, ip_rx_drop = 0U, ip_rx_csum = 0U, ip_tx_drop = 0U;
    ULONG ip_frag_tx = 0U, ip_frag_rx = 0U;
    (void) nx_ip_info_get(&g_mr_ip, &ip_tx, &ip_tx_bytes, &ip_rx, &ip_rx_bytes,
                          &ip_invalid, &ip_rx_drop, &ip_rx_csum, &ip_tx_drop,
                          &ip_frag_tx, &ip_frag_rx);

    ULONG pool_total = 0U, pool_free = 0U, pool_empty = 0U, pool_susp = 0U, pool_bad = 0U;
    (void) nx_packet_pool_info_get(&g_mr_packet_pool, &pool_total, &pool_free,
                                   &pool_empty, &pool_susp, &pool_bad);

    APP_PRINT("NETX  video_tx=%lu(%luB) audio_tx=%lu | ip_tx=%lu tx_drop=%lu frag_tx=%lu | pool %lu/%lu empty=%lu\r\n",
              (unsigned long) sent, (unsigned long) bytes_sent,
              (unsigned long) a_sent,
              (unsigned long) ip_tx, (unsigned long) ip_tx_drop, (unsigned long) ip_frag_tx,
              (unsigned long) pool_free, (unsigned long) pool_total,
              (unsigned long) pool_empty);
}

UINT mr_ctrl_set_receive_notify(VOID (* notify)(NX_UDP_SOCKET *))
{
    return nx_udp_socket_receive_notify(&g_mr_socket[MR_CHANNEL_CTRL], notify);
}
