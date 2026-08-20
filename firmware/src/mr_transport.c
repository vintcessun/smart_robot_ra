#include "mr_transport.h"
#include "mr_protocol.h"
#include "ethernet_data.h"
#include "dp83848_phy.h"
#include "common_utils.h"
#include "health.h"
#include "nxd_dhcp_client.h"
#include <string.h>

/* 板子和上位机的地址。
 *
 * 当前拓扑（2026-08-21 实测）：
 *
 *     板子 ── 网线 ── LW-IP303（无线转有线，**NAT**）── WiFi「brownie」── PC
 *      192.168.8.x            LAN | WAN 10.142.195.54        10.142.195.34/24
 *
 * 取地址的顺序是三级兜底，下面几个宏只是最后那一级：
 *   1. DHCP（最长 40 秒）—— 转接器自己发地址，正常都走这里；
 *   2. 网段探测 —— 挨个网段配个 .222 再 ping 常见网关（见 mr_probe_subnets）；
 *   3. 下面的静态地址。 */
/* 2026-08-21：**它是 NAT 不是网桥**，这一条终于有硬证据了，回退地址跟着改回
 * 转接器的 LAN 网段。
 *
 * 这个前提来回翻过两次，所以把证据钉在这里，别再猜：
 *
 *   · 0c0df9e 说"转接器做 NAT/路由"，据此把回退设成直连 PC 的 192.168.1.x。
 *   · fc17054 **撤回**了那条推理，改说它是"透明网桥"，回退设成热点网段
 *     10.142.195.60 —— 依据是 2530efc 那轮"板子经它拿到地址并推流"，
 *     但那只说明板子拿到了**某个**地址，没说明是谁发的。
 *   · 2026-08-21 板子的开机日志直接把答案打出来了：
 *
 *         DHCP 拿到地址 192.168.8.161/24
 *         MR v1 up: 192.168.8.161/24 (DHCP) -> PC 10.142.195.34
 *
 *     而同一时刻 PC 这边看到板子的 PONG 源地址是 10.142.195.54:2233。
 *     板子在 192.168.8/24、对外呈现成 10.142.195.54 —— 这就是 NAT，
 *     而且是**端口保持**的（2233 进 2233 出）。透明网桥不可能出现两个网段。
 *
 * 所以静态回退必须落在**转接器的 LAN**上：DHCP 都失败了还去配热点网段的地址，
 * 那个地址在板子这一侧的网口上根本没人能到，等于彻底失联（fc17054 那版就是这
 * 个毛病，只是一直没触发，因为 DHCP 一直是好的）。
 *
 * 板子取 .60：观测到的租约是 .161，池子大概率从 .100 起，.60 在池子外面，
 * 不会和别的客户端撞。网关按 .1 猜 —— 这类随身路由的惯例；真不是 .1 也不要紧，
 * 走到静态这一步之前网段探测已经试过 192.168.8 的常见网关了（候选表第二项）。
 *
 * PC 地址仍是 10.142.195.34：板子在 NAT 后面，出方向是通的（经网关转出去）。
 * 而且它只是**默认值** —— 控制口收到任何一个包之后就改成实际来源
 * （见 mr_ctrl_receive），PC 换 IP 也能自愈，只要 PC 先发一个 CMD_PING。
 * 板子在听到上位机之前一个视频包都不发，所以这个默认值几乎不影响什么。 */
#define RA8P1_IP_ADDRESS       IP_ADDRESS(192, 168, 8, 60)
#define RA8P1_NETMASK          IP_ADDRESS(255, 255, 255, 0)
#define RA8P1_GATEWAY          IP_ADDRESS(192, 168, 8, 1)
#define PC_IP_ADDRESS_DEFAULT  IP_ADDRESS(10, 142, 195, 34)

#define NETWORK_PACKET_SIZE    (1536U)
/* 三条通道共用这一个池：视频每帧十几个分片、音频每秒 50 包、控制口零星。
 * 原来只有视频时是 40，加了音频和控制口之后提到 56。 */
#define NETWORK_PACKET_COUNT   (56U)
#define NETWORK_IP_STACK_SIZE  (4096U)
#define NETWORK_ARP_CACHE_SIZE (1024U)

static NX_PACKET_POOL g_mr_packet_pool;
static NX_IP          g_mr_ip;
static NX_UDP_SOCKET  g_mr_socket[3];
static NX_DHCP        g_mr_dhcp;
static bool           g_mr_dhcp_active;
/* 网段探测命中的网关，0 表示没探到。留给日志和后续排查用。 */
static ULONG          g_probe_gateway;

/* 最后一次收到上位机控制包的时刻（板子 uptime，毫秒），以及"到底听到过没有"。 */
static volatile uint32_t g_last_ctrl_rx_ms;
static volatile bool     g_ctrl_heard;

/* 上位机还在听吗？
 *
 * 为什么需要这个：板子满速推流是 1700 包/秒。上位机那边一旦没有进程绑着 8005，
 * 操作系统会对**每一个**到达的包回一条 ICMP 端口不可达 —— 1700 条/秒。实测这波
 * ICMP 会把中间那台 LW-IP303 的 NAT 映射打掉：
 *     复位后第一次监听  14181 包 (1773/s)
 *     关掉 socket 3 秒再绑  5410 包 ( 676/s)
 *     再关再开一次           0 包 (   0/s)   <- 从此彻底不通，只能复位板子
 * 所以别对着一个没在听的主机狂发。上位机每 2 秒会发一个 CMD_PING，
 * 超过这个窗口没听见就暂停推流，听见了立刻恢复。
 *
 * **开机后在听到上位机之前一个视频包都不发。** 这一条很重要：板子上电到上位机
 * 起来之间往往有十几秒，这段时间对着没人监听的端口推流，同样会把 NAT 冲掉 ——
 * 实测就是这么在测试还没开始时就已经不通了。上位机想收流，先发一个 CMD_PING。 */
bool mr_transport_pc_listening(void)
{
    if (!g_ctrl_heard)
    {
        return false;
    }
    return (mr_uptime_ms() - g_last_ctrl_rx_ms) < MR_CTRL_SILENCE_LIMIT_MS;
}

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

/* 覆盖 newlib 的 rand()/srand()。
 *
 * NetX Duo 的 DHCP 客户端用 NX_RAND()，而 NX_RAND 默认就是 rand()。这套
 * newlib-nano + ThreadX 的配置里 rand() 用不了 —— 反汇编看得很清楚：
 *
 *     2022576: ldr  r0, [pc, #72]
 *     2022578: bl   2021d0c <__assert_func>
 *
 * 它进去先撞断言，而 FSP 的 __assert_func（bsp_common.c:276）是
 * `__BKPT(0); while(1){}`。实测现象就是 nx_dhcp_create() 一调进去再也不返回，
 * PC 停在 __assert_func、LR 指向 rand。
 *
 * 这两个符号在 newlib 里是弱的，工程里定义强符号就能顶掉。DHCP 只拿它做
 * 事务 ID（xid）和重试退避的抖动，不需要密码学强度，一个 LCG 足够。
 * 种子混进 tx_time_get()，免得每次上电的 xid 都一样。 */
static uint32_t g_rand_state = 1U;

void srand(unsigned int seed)
{
    g_rand_state = (uint32_t) seed;
}

int rand(void)
{
    if (1U == g_rand_state)
    {
        g_rand_state ^= (uint32_t) tx_time_get() + 0x9E3779B9U;
    }
    /* glibc 那套经典 LCG 常数，取高 31 位（低位周期太短）。 */
    g_rand_state = (g_rand_state * 1103515245U) + 12345U;
    return (int) ((g_rand_state >> 1) & 0x7FFFFFFFU);
}

/* 网段自动探测。
 *
 * 用在"网线接了个无线转有线的转接器，但不知道它用哪个网段"的场景：
 * 那东西既不桥接（PC 给板子配同网段静态地址后 ARP 都解析不到）、也不发 DHCP
 * （板子 DISCOVER 了 40 秒没人理）。与其猜，不如让板子挨个网段试一遍：
 * 每个候选网段给自己配一个 .222，然后 ping 该网段几个最常见的网关地址。
 * 谁应答，谁就是转接器的 LAN。
 *
 * 候选表覆盖常见的家用路由/随身路由/手机热点默认网段。 */
static bool mr_probe_subnets(ULONG * p_found_self, ULONG * p_found_gateway)
{
    static uint8_t const candidates[][3] = {
        /* 第一个是转接器**实测在用**的 LAN 网段：2026-08-21 板子的 DHCP 拿到
         * 192.168.8.161/24（见文件顶上那段证据）。它做 NAT，所以板子这一侧只
         * 可能在这个网段上找到网关，先试它命中最快。 */
        {192, 168, 8},
        /* 第二个是 PC 所在的热点网段。NAT 模式下试不通，但**万一转接器被切成
         * 桥接**（或者换成别的转接器），板子就该能直接 ping 到那边的网关(.185)
         * 和 PC(.34)。留着它的代价只是多试一个网段。 */
        {10, 142, 195},
        {192, 168, 0}, {192, 168, 1}, {192, 168, 2}, {192, 168, 3},
        {192, 168, 4}, {192, 168, 10}, {192, 168, 16},
        {192, 168, 31}, {192, 168, 43}, {192, 168, 50}, {192, 168, 100},
        {192, 168, 123}, {10, 0, 0}, {10, 10, 10}, {172, 20, 10},
    };
    /* 1/254/100 是常见网关；185 和 34 是热点那边的网关和 PC 地址；
     * 123 是网线直插 PC 时 PC 该配的地址。**探到 PC 本身也算命中** ——
     * 我们要的是"能跟上位机通"，不是"找到一台路由器"。 */
    static uint8_t const gateway_hosts[] = {1U, 254U, 100U, 185U, 34U, 123U};

    APP_PRINT("[网段探测] 开始扫 %u 个候选网段…\r\n",
              (unsigned) (sizeof(candidates) / sizeof(candidates[0])));

    for (uint32_t i = 0U; i < (sizeof(candidates) / sizeof(candidates[0])); i++)
    {
        ULONG const self = IP_ADDRESS(candidates[i][0], candidates[i][1],
                                      candidates[i][2], 222);
        (void) nx_ip_address_set(&g_mr_ip, self, IP_ADDRESS(255, 255, 255, 0));
        /* 换网段之后旧的 ARP 条目全作废，不清的话下一轮可能拿到脏结果。 */
        (void) nx_arp_dynamic_entries_invalidate(&g_mr_ip);

        for (uint32_t g = 0U; g < (sizeof(gateway_hosts) / sizeof(gateway_hosts[0])); g++)
        {
            ULONG const gw = IP_ADDRESS(candidates[i][0], candidates[i][1],
                                        candidates[i][2], gateway_hosts[g]);
            NX_PACKET * p_reply = NULL;
            /* 试两次、每次等 150 ms。原来是一次 40 ms —— 那 40 ms 要同时覆盖
             * ARP 解析和 ICMP 往返，第一次接触一个网段时经常不够，一次不中
             * 就判这个网段死掉太草率了。 */
            UINT ping = nx_icmp_ping(&g_mr_ip, gw, (CHAR *) "mr", 2U, &p_reply, 150U);
            if (NX_SUCCESS != ping)
            {
                if (NULL != p_reply)
                {
                    (void) nx_packet_release(p_reply);
                    p_reply = NULL;
                }
                ping = nx_icmp_ping(&g_mr_ip, gw, (CHAR *) "mr", 2U, &p_reply, 150U);
            }
            if (NX_SUCCESS == ping)
            {
                if (NULL != p_reply)
                {
                    (void) nx_packet_release(p_reply);
                }
                APP_PRINT("[网段探测] 命中！%u.%u.%u.%u 有应答\r\n",
                          (unsigned) candidates[i][0], (unsigned) candidates[i][1],
                          (unsigned) candidates[i][2], (unsigned) gateway_hosts[g]);
                *p_found_self    = self;
                *p_found_gateway = gw;
                return true;
            }
        }
    }

    APP_PRINT("[网段探测] 候选网段都没有应答\r\n");
    return false;
}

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

/* 定义在本文件后面，这里先声明一下给 DHCP 等待循环用。 */
bool mr_transport_link_ready(void);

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
                          /* 只是 NetX 的实例名，别再往里塞地址 —— 走 DHCP 时它和
                           * 实际地址对不上，会把查问题的人带偏（吃过一次亏）。 */
                          "RA8P1 smart_robot",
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

    /* 先试 DHCP，失败再退回上面那个静态地址。
     *
     * 为什么需要：板子现在不直连 PC 了，网线接的是一个无线转有线的转接器。
     * 实测那东西不是透明网桥 —— 给板子配 PC 同网段的静态地址之后，PC 连 ARP
     * 都解析不到（ping 回 "无法访问目标主机"），说明它自己做路由/NAT，
     * 板子必须从它那里拿地址才能进它的 LAN。
     *
     * DHCP 拿到地址之后同时会拿到网关，NAT 后面的板子照样能主动往 PC 发包；
     * PC 只要回到 PONG 的来源地址，NAT 的映射就把回程打通了
     * （控制线程本来就是"收到谁的包就往谁那儿发"）。
     *
     * 拿不到就退回静态地址：直连 PC 那种场景下没有 DHCP 服务器，不能因此卡死。 */
/* DHCP 开关。**默认关掉**，原因有两条：
 *
 * 1. 这条链路上没有 DHCP 服务器 —— 实测 DISCOVER 发了 40 秒一个应答都没有。
 * 2. NetX Duo 自带的 DHCP 客户端在这个工程里会 HardFault：
 *    `_nx_dhcp_send_request_internal` -> `_nx_packet_allocate` 里精确总线错误
 *    （CFSR=0x00008200，BFAR=0x08C6E37A 是个野指针）。它没定义
 *    NX_DHCP_CLIENT_USER_CREATE_PACKET_POOL，用的是 NX_DHCP 结构体内部那个包池，
 *    那块东西在这里是坏的。真要用 DHCP 的话，正确做法是定义那个宏并用
 *    nx_dhcp_packet_pool_set() 把我们自己的 g_mr_packet_pool 交给它。
 *
 * 现在改用下面的 mr_probe_subnets()：只用 ICMP + ARP，没有这些依赖。 */
#ifndef MR_TRY_DHCP
 #define MR_TRY_DHCP (1)
#endif

#if MR_TRY_DHCP
    /* DHCP 要求起始地址是 0.0.0.0，否则客户端认为地址已经有了、不去请求。
     * 必须在 create 之前设好。 */
    (void) nx_ip_address_set(&g_mr_ip, IP_ADDRESS(0, 0, 0, 0), IP_ADDRESS(0, 0, 0, 0));

    UINT const dhcp_create = nx_dhcp_create(&g_mr_dhcp, &g_mr_ip, (CHAR *) "ra8p1");
    APP_PRINT("DHCP create=0x%x\r\n", dhcp_create);
    if (NX_SUCCESS == dhcp_create)
    {
        /* 必须在 start 之前把包池交给它 —— nx_user.h 里开了
         * NX_DHCP_CLIENT_USER_CREATE_PACKET_POOL，客户端就不再自建池了，
         * 不给它池的话发请求时会拿着空指针去 allocate。 */
        UINT const pool_set = nx_dhcp_packet_pool_set(&g_mr_dhcp, &g_mr_packet_pool);
        APP_PRINT("DHCP packet_pool_set=0x%x\r\n", pool_set);

        UINT const dhcp_started = nx_dhcp_start(&g_mr_dhcp);
        APP_PRINT("DHCP start=0x%x，最多等 40 秒\r\n", dhcp_started);
        if (NX_SUCCESS == dhcp_started)
        {
            ULONG dhcp_status = 0U;
            UINT wait = NX_NOT_SUCCESSFUL;
            /* 分 8 次每次 5 秒地等，中间打点 —— 一次等 40 秒的话中途看不到进展，
             * 而 RTT 在别的线程刷屏时会丢行，宁可多打几次。 */
            for (uint32_t i = 0U; i < 8U; i++)
            {
                wait = nx_ip_status_check(&g_mr_ip, NX_IP_ADDRESS_RESOLVED,
                                          &dhcp_status, 5U * TX_TIMER_TICKS_PER_SECOND);
                if (NX_SUCCESS == wait)
                {
                    break;
                }
                APP_PRINT("DHCP 等待中 %us… link=%u\r\n",
                          (unsigned) ((i + 1U) * 5U),
                          (unsigned) (mr_transport_link_ready() ? 1U : 0U));
            }
            if (NX_SUCCESS == wait)
            {
                ULONG addr = 0U;
                ULONG mask = 0U;
                (void) nx_ip_address_get(&g_mr_ip, &addr, &mask);
                g_mr_dhcp_active = true;
                APP_PRINT("DHCP 拿到地址 %u.%u.%u.%u/%u\r\n",
                          (unsigned) ((addr >> 24) & 0xFF), (unsigned) ((addr >> 16) & 0xFF),
                          (unsigned) ((addr >> 8) & 0xFF), (unsigned) (addr & 0xFF),
                          (unsigned) __builtin_popcount(mask));
            }
            else
            {
                APP_PRINT("DHCP 40 秒没拿到地址 —— 转接器没开 DHCP，改用网段探测\r\n");
                (void) nx_dhcp_stop(&g_mr_dhcp);
                (void) nx_dhcp_delete(&g_mr_dhcp);

                ULONG probe_self = 0U;
                ULONG probe_gw   = 0U;
                if (mr_probe_subnets(&probe_self, &probe_gw))
                {
                    (void) nx_ip_address_set(&g_mr_ip, probe_self, IP_ADDRESS(255, 255, 255, 0));
                    (void) nx_ip_gateway_address_set(&g_mr_ip, probe_gw);
                    g_probe_gateway = probe_gw;
                }
                else
                {
                    (void) nx_ip_address_set(&g_mr_ip, RA8P1_IP_ADDRESS, RA8P1_NETMASK);
                    /* 没有网关的话，发往 PC(10.142.195.34) 的包会被直接丢掉。 */
                    (void) nx_ip_gateway_address_set(&g_mr_ip, RA8P1_GATEWAY);
                }
            }
        }
        else
        {
            (void) nx_dhcp_delete(&g_mr_dhcp);
            (void) nx_ip_address_set(&g_mr_ip, RA8P1_IP_ADDRESS, RA8P1_NETMASK);
                    /* 没有网关的话，发往 PC(10.142.195.34) 的包会被直接丢掉。 */
                    (void) nx_ip_gateway_address_set(&g_mr_ip, RA8P1_GATEWAY);
        }
    }
#else
    /* 不用 DHCP：直接探测转接器在哪个网段。 */
    {
        ULONG probe_self = 0U;
        ULONG probe_gw   = 0U;
        if (mr_probe_subnets(&probe_self, &probe_gw))
        {
            (void) nx_ip_address_set(&g_mr_ip, probe_self, IP_ADDRESS(255, 255, 255, 0));
            (void) nx_ip_gateway_address_set(&g_mr_ip, probe_gw);
            g_probe_gateway = probe_gw;
        }
        else
        {
            (void) nx_ip_address_set(&g_mr_ip, RA8P1_IP_ADDRESS, RA8P1_NETMASK);
                    /* 没有网关的话，发往 PC(10.142.195.34) 的包会被直接丢掉。 */
                    (void) nx_ip_gateway_address_set(&g_mr_ip, RA8P1_GATEWAY);
        }
    }
#endif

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
    /* 打印**实际生效**的地址，不是宏里那个 —— 走 DHCP 的时候两者不一样。 */
    ULONG live_addr = 0U;
    ULONG live_mask = 0U;
    (void) nx_ip_address_get(&g_mr_ip, &live_addr, &live_mask);
    APP_PRINT("以太网链路 link=%u（0=网线/PHY 没通，1=物理层好的）\r\n",
              (unsigned) (mr_transport_link_ready() ? 1U : 0U));
    APP_PRINT("MR v1 up: %u.%u.%u.%u/%u (%s) -> PC %u.%u.%u.%u  video:%u audio:%u ctrl:%u\r\n",
              (unsigned) ((live_addr >> 24) & 0xFF), (unsigned) ((live_addr >> 16) & 0xFF),
              (unsigned) ((live_addr >> 8) & 0xFF), (unsigned) (live_addr & 0xFF),
              (unsigned) __builtin_popcount(live_mask),
              g_mr_dhcp_active ? "DHCP" : "静态",
              (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 24) & 0xFF), (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 16) & 0xFF),
              (unsigned) ((PC_IP_ADDRESS_DEFAULT >> 8) & 0xFF), (unsigned) (PC_IP_ADDRESS_DEFAULT & 0xFF),
              (unsigned) MR_PORT_VIDEO, (unsigned) MR_PORT_AUDIO, (unsigned) MR_PORT_CTRL);

    /* 报给开机自检页（health.h）。屏幕上那一行是拿着板子的人唯一能看到网络状态
     * 的地方 —— RTT 要接调试器，而这台机器多半是不接的。
     *
     * DHCP 还是静态**不算问题**：两种都能用，硬要为此弹一页自检去挡着孩子玩游戏
     * 没道理。地址本身显示在那一行上，真要查的时候一眼就看得出是哪一档。 */
    if (!mr_transport_link_ready())
    {
        health_report_ip(HEALTH_NETWORK, HEALTH_FAIL, "断开了", live_addr);
    }
    else
    {
        health_report_ip(HEALTH_NETWORK, HEALTH_OK, NULL, live_addr);
    }
    /* 上位机：还没听见过它，所以是"检查中"。地址是默认值，收到第一个控制包之后
     * 会换成真实来源（见 mr_ctrl_receive）。"检查中"不算问题，不会弹自检页。 */
    health_report_ip(HEALTH_SERVER, HEALTH_PENDING, NULL, (uint32_t) g_pc_address);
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
            if (g_pc_address != source_ip)
            {
                g_pc_address = source_ip;
                /* 只在地址变了才报，不然每个控制包都要进一次临界区。 */
                health_report_ip(HEALTH_SERVER, HEALTH_OK, NULL, (uint32_t) source_ip);
            }
            else if (!g_ctrl_heard)
            {
                /* 上位机的地址正好等于默认值：第一次听见它，状态要从"检查中"
                 * 翻成"正常"，但地址没变，上面那条判断不成立。 */
                health_report_ip(HEALTH_SERVER, HEALTH_OK, NULL, (uint32_t) source_ip);
            }
            else
            {
                /* 老地址，什么都不用做。 */
            }
        }
        /* 记下最后一次听到上位机的时间。视频发送靠它决定要不要推流 —— 见
         * mr_transport_pc_listening()。 */
        g_last_ctrl_rx_ms = mr_uptime_ms();
        g_ctrl_heard = true;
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

    /* ip_rx 是这里最要紧的一个数：网线另一头只要是台活着的设备，板子就一定
     * 会收到广播（ARP、别人的 DHCP）。ip_rx 长期为 0 = 那头是哑的。 */
    APP_PRINT("NETX  video_tx=%lu(%luB) audio_tx=%lu | ip_tx=%lu ip_rx=%lu tx_drop=%lu | pool %lu/%lu empty=%lu\r\n",
              (unsigned long) sent, (unsigned long) bytes_sent,
              (unsigned long) a_sent,
              (unsigned long) ip_tx, (unsigned long) ip_rx, (unsigned long) ip_tx_drop,
              (unsigned long) pool_free, (unsigned long) pool_total,
              (unsigned long) pool_empty);

    /* 顺手把"内存"和"网络"两行刷新到自检页。
     *
     * 内存看的是 NetX 那个 56 个包的缓冲池：它和视频共用，一旦空过
     * （pool_empty > 0）就说明有包是**在应用层之下**丢的 —— 第十三轮下发舵机
     * 帧时 10800 条只到 123 条，就是这么发现的。屏幕上那一行是这个数唯一的
     * 出口（RTT 要接调试器）。 */
    if (pool_empty > 0U)
    {
        health_report(HEALTH_MEMORY, HEALTH_WARN, "存不下");
    }
    else
    {
        health_report(HEALTH_MEMORY, HEALTH_OK, NULL);
    }

    /* 链路可能在跑起来之后才掉/才回来，自检页那行得跟上（没有触摸的机器会一直
     * 停在自检页上，见 health_page_show_static）。 */
    ULONG live_addr = 0U;
    ULONG live_mask = 0U;
    (void) nx_ip_address_get(&g_mr_ip, &live_addr, &live_mask);
    if (!mr_transport_link_ready())
    {
        health_report_ip(HEALTH_NETWORK, HEALTH_FAIL, "断开了", (uint32_t) live_addr);
    }
    else
    {
        health_report_ip(HEALTH_NETWORK, HEALTH_OK, NULL, (uint32_t) live_addr);
    }
}

UINT mr_ctrl_set_receive_notify(VOID (* notify)(NX_UDP_SOCKET *))
{
    return nx_udp_socket_receive_notify(&g_mr_socket[MR_CHANNEL_CTRL], notify);
}
