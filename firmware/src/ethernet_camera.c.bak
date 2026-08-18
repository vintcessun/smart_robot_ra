#include "ethernet_camera.h"
#include "ethernet_data.h"
#include "dp83848_phy.h"
#include "mjpeg_usb_bridge.h"
#include "common_utils.h"
#include "nx_api.h"
#include <string.h>

#define RA8P1_IP_ADDRESS       IP_ADDRESS(192, 168, 1, 10)
#define RA8P1_NETMASK          IP_ADDRESS(255, 255, 255, 0)
#define PC_IP_ADDRESS          IP_ADDRESS(192, 168, 1, 123)
#define CAMERA_UDP_PORT        (50000U)
#define CAMERA_LOCAL_PORT      (5001U)
#define CAMERA_FRAGMENT_BYTES  (1400U)
#define NETWORK_PACKET_SIZE    (1536U)
#define NETWORK_PACKET_COUNT   (40U)
#define NETWORK_IP_STACK_SIZE  (4096U)
#define NETWORK_ARP_CACHE_SIZE (1024U)

typedef struct __attribute__((packed)) camera_udp_header
{
    uint8_t  magic[4];
    uint32_t frame_id;
    uint32_t frame_size;
    uint32_t offset;
    uint32_t timestamp_ms;
    uint16_t width;
    uint16_t height;
    uint16_t chunk_size;
    uint16_t flags;
} camera_udp_header_t;

enum
{
    CAMERA_FLAG_FIRST = 1U,
    CAMERA_FLAG_LAST  = 2U,
};

static NX_PACKET_POOL g_camera_packet_pool;
static NX_IP          g_camera_ip;
static NX_UDP_SOCKET  g_camera_socket;

static uint8_t g_camera_packet_memory[NETWORK_PACKET_COUNT *
                                      (NETWORK_PACKET_SIZE + sizeof(NX_PACKET))]
                                      BSP_ALIGN_VARIABLE(BSP_STACK_ALIGNMENT);
static uint8_t g_camera_ip_stack[NETWORK_IP_STACK_SIZE]
                                  BSP_ALIGN_VARIABLE(BSP_STACK_ALIGNMENT);
static uint8_t g_camera_arp_cache[NETWORK_ARP_CACHE_SIZE] BSP_ALIGN_VARIABLE(4);

static UINT ethernet_camera_initialize(void)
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

    status = nx_packet_pool_create(&g_camera_packet_pool,
                                   "camera packet pool",
                                   NETWORK_PACKET_SIZE,
                                   g_camera_packet_memory,
                                   sizeof(g_camera_packet_memory));
    if (NX_SUCCESS != status)
    {
        return status;
    }

    status = nx_ip_create(&g_camera_ip,
                          "RA8P1 camera 192.168.1.10",
                          RA8P1_IP_ADDRESS,
                          RA8P1_NETMASK,
                          &g_camera_packet_pool,
                          g_netxduo_ether_0,
                          g_camera_ip_stack,
                          sizeof(g_camera_ip_stack),
                          2U);
    if (NX_SUCCESS != status)
    {
        return status;
    }

    /* nx_ip_create starts the IP helper thread asynchronously.  Do not touch
     * the PHY instance until the NetX driver has completed RMAC/PHY open. */
    status = nx_ip_status_check(&g_camera_ip,
                                NX_IP_INITIALIZE_DONE,
                                &actual_status,
                                5U * TX_TIMER_TICKS_PER_SECOND);
    if (NX_SUCCESS != status)
    {
        APP_PRINT("NetX driver initialization timeout: 0x%x status=0x%lx\r\n",
                  status, (unsigned long) actual_status);
        return status;
    }

    status = nx_arp_enable(&g_camera_ip, g_camera_arp_cache, sizeof(g_camera_arp_cache));
    if (NX_SUCCESS != status)
    {
        return status;
    }
    status = nx_icmp_enable(&g_camera_ip);
    if (NX_SUCCESS != status)
    {
        return status;
    }
    status = nx_udp_enable(&g_camera_ip);
    if (NX_SUCCESS != status)
    {
        return status;
    }

    status = nx_udp_socket_create(&g_camera_ip,
                                  &g_camera_socket,
                                  "MJPEG UDP",
                                  NX_IP_NORMAL,
                                  NX_FRAGMENT_OKAY,
                                  NX_IP_TIME_TO_LIVE,
                                  64U);
    if (NX_SUCCESS != status)
    {
        return status;
    }
    status = nx_udp_socket_bind(&g_camera_socket, CAMERA_LOCAL_PORT, TX_WAIT_FOREVER);
    if (NX_SUCCESS != status)
    {
        return status;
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
    if ((FSP_SUCCESS == phy_err) &&
        dp83848_phy_id_is_valid(&phy_info))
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

    APP_PRINT("Ethernet static IP 192.168.1.10/24, camera UDP -> 192.168.1.123:50000\r\n");
    return NX_SUCCESS;
}

static bool ethernet_send_fragment(uint8_t const * frame,
                                   uint32_t frame_size,
                                   uint32_t frame_id,
                                   uint32_t timestamp_ms,
                                   uint32_t offset,
                                   uint16_t chunk_size)
{
    NX_PACKET * packet = NX_NULL;
    camera_udp_header_t header = {
        .magic = {'R', 'U', 'V', 'C'},
        .frame_id = frame_id,
        .frame_size = frame_size,
        .offset = offset,
        .timestamp_ms = timestamp_ms,
        .width = MJPEG_BRIDGE_WIDTH,
        .height = MJPEG_BRIDGE_HEIGHT,
        .chunk_size = chunk_size,
        .flags = (uint16_t) (((0U == offset) ? CAMERA_FLAG_FIRST : 0U) |
                            (((offset + chunk_size) == frame_size) ? CAMERA_FLAG_LAST : 0U)),
    };

    UINT status = nx_packet_allocate(&g_camera_packet_pool, &packet, NX_UDP_PACKET, NX_NO_WAIT);
    if (NX_SUCCESS != status)
    {
        return false;
    }

    status = nx_packet_data_append(packet, &header, sizeof(header),
                                   &g_camera_packet_pool, NX_NO_WAIT);
    if (NX_SUCCESS == status)
    {
        status = nx_packet_data_append(packet, (void *) &frame[offset], chunk_size,
                                       &g_camera_packet_pool, NX_NO_WAIT);
    }
    if (NX_SUCCESS == status)
    {
        status = nx_udp_socket_send(&g_camera_socket, packet,
                                    PC_IP_ADDRESS, CAMERA_UDP_PORT);
    }
    if (NX_SUCCESS != status)
    {
        nx_packet_release(packet);
        return false;
    }
    return true;
}

void ethernet_camera_run(void)
{
    UINT status = ethernet_camera_initialize();
    if (NX_SUCCESS != status)
    {
        APP_PRINT("Ethernet initialization failed: 0x%x\r\n", status);
        while (true)
        {
            tx_thread_sleep(TX_TIMER_TICKS_PER_SECOND);
        }
    }

    uint32_t sent_frames = 0U;
    uint32_t failed_frames = 0U;
    uint32_t report_tick = tx_time_get();

    while (true)
    {
        ULONG link_state = 0U;
        if (NX_SUCCESS != nx_ip_status_check(&g_camera_ip, NX_IP_LINK_ENABLED,
                                             &link_state, NX_NO_WAIT))
        {
            tx_thread_sleep(10U);
            continue;
        }

        uint8_t const * frame = NULL;
        uint32_t frame_size = 0U;
        uint32_t frame_id = 0U;
        uint32_t timestamp_ms = 0U;
        if (!mjpeg_bridge_claim(&frame, &frame_size, &frame_id, &timestamp_ms))
        {
            tx_thread_sleep(1U);
            continue;
        }

        bool frame_ok = true;
        for (uint32_t offset = 0U; offset < frame_size; offset += CAMERA_FRAGMENT_BYTES)
        {
            uint32_t remaining = frame_size - offset;
            uint16_t chunk = (uint16_t) ((remaining > CAMERA_FRAGMENT_BYTES) ?
                                         CAMERA_FRAGMENT_BYTES : remaining);
            if (!ethernet_send_fragment(frame, frame_size, frame_id,
                                        timestamp_ms, offset, chunk))
            {
                frame_ok = false;
                break;
            }
            tx_thread_relinquish();
        }
        mjpeg_bridge_release();

        if (frame_ok)
        {
            sent_frames++;
        }
        else
        {
            failed_frames++;
        }

        uint32_t report_now = tx_time_get();
        if ((report_now - report_tick) >= TX_TIMER_TICKS_PER_SECOND)
        {
            APP_PRINT("Ethernet MJPEG sent=%lu failed=%lu bridge_drop=%lu\r\n",
                      (unsigned long) sent_frames,
                      (unsigned long) failed_frames,
                      (unsigned long) mjpeg_bridge_transport_drops());
            report_tick = report_now;
        }
    }
}
