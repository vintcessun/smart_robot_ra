/* 开机自检页。
 *
 * 开机流程是「开机图 -> 自检 -> 正式界面」，但**自检页只在有问题的时候才出
 * 现**：一切正常就直接进游戏菜单，不拿一屏"全是绿勾"去挡着孩子。这也是
 * health_page_show_if_needed() 这个名字的意思。
 *
 * 每一行是一个子系统：左边名字，中间状态，右边补充说明 —— 网络那行的说明就是
 * 链路状态和板子自己的地址，一眼能看出它在哪个网、上位机是谁。
 *
 * 没报过状态的项（比如这个固件根本没开音频）整行不显示：一台没装音频的机器上
 * 写一行"声音：检查中"只会让人以为坏了。
 */
#include "game_prelude.h"

#include "games.h"

#include "game_port.h"
#include "game_text.h"
#include "health.h"

/* 快检项报完状态要多久。
 *
 * 屏幕、触摸、内存、声音都在初始化里同步报完，所以这个只是留个余量。**网络不
 * 等**：DHCP 要几秒甚至几十秒，为它把开机卡住没道理 —— 它自己会在拿到地址之后
 * 更新，而自检页是开机那一刻的快照。 */
#define SETTLE_MS (400U)

/* 有问题时这一页最多停多久，到点自动进游戏。
 *
 * 没有这个的话，一台触摸坏了的机器会永远停在自检页上 —— 而它恰恰是最需要自动
 * 往下走的那种情况（没触摸，谁也点不动）。 */
#define AUTO_CONTINUE_MS (20U * 1000U)

#define ROW_H   (30)
#define TOP_Y   (UI_HEADER_H + 10)
#define NAME_X  (20)
#define BADGE_X (110)
#define NOTE_X  (190)

static char const * badge_text(health_state_t state)
{
    switch (state)
    {
        case HEALTH_OK:   return "正常";
        case HEALTH_WARN: return "警告";
        case HEALTH_FAIL: return "故障";
        default:          return "检查中";
    }
}

static uint16_t badge_color(health_state_t state)
{
    switch (state)
    {
        case HEALTH_OK:   return UI_GOOD;
        case HEALTH_WARN: return UI_WARN;
        case HEALTH_FAIL: return UI_ACCENT;
        default:          return UI_MUTED;
    }
}

/* 把 IPv4 写成 192.168.10.56。没有 alloc，调用方自带缓冲。 */
static void format_ip(uint32_t ip, char * p_out, uint32_t size)
{
    uint32_t used = 0U;
    for (uint32_t octet = 0U; octet < 4U; octet++)
    {
        if (octet > 0U)
        {
            if ((used + 1U) >= size)
            {
                break;
            }
            p_out[used] = '.';
            used++;
        }
        digits_t     digits;
        char const * text = digits_str(&digits, (ip >> (8U * (3U - octet))) & 0xFFU);
        while (('\0' != *text) && ((used + 1U) < size))
        {
            p_out[used] = *text;
            used++;
            text++;
        }
    }
    p_out[used] = '\0';
}

/* 一行有没有东西可显示。 */
static bool row_visible(health_entry_t const * p_entry)
{
    if (HEALTH_PENDING != p_entry->state)
    {
        return true;
    }
    if ((0 != p_entry->note) && ('\0' != p_entry->note[0]))
    {
        return true;
    }
    return 0U != p_entry->ip;
}

/* 画整页。interactive 决定底下那行提示是"点一下继续"还是"检查接线"。 */
static void draw_page(bool interactive)
{
    port_fill(0, 0, GAME_SCREEN_W, UI_HEADER_H, UI_HEADER_BG);
    (void) text_draw(16, (UI_HEADER_H / 2) - ((int) text_height(1) / 2),
                     "开机自检", UI_HEADER_INK, UI_HEADER_BG, 1);
    ui_clear_body();

    health_entry_t table[HEALTH_COUNT];
    health_snapshot(table);

    int row = 0;
    for (uint32_t which = 0U; which < (uint32_t) HEALTH_COUNT; which++)
    {
        health_entry_t const * entry = &table[which];
        if (!row_visible(entry))
        {
            continue;
        }

        int const y      = TOP_Y + (row * ROW_H);
        int const text_y = y + ((ROW_H - (int) text_height(1)) / 2);

        /* 出问题的那几行整行加个浅底，扫一眼就知道该看哪。 */
        if (health_is_problem(entry->state))
        {
            ui_fill(rect_make(8, y, GAME_SCREEN_W - 16, ROW_H - 2), UI_RGB(250, 236, 232));
        }

        (void) text_draw(NAME_X, text_y, health_label((health_subsystem_t) which),
                         UI_INK, UI_BG, 1);
        (void) text_draw(BADGE_X, text_y, badge_text(entry->state),
                         badge_color(entry->state), UI_BG, 1);

        /* 右边的补充：先写 note，再写地址。 */
        int x = NOTE_X;
        if ((0 != entry->note) && ('\0' != entry->note[0]))
        {
            x = text_draw(x, text_y, entry->note, UI_MUTED, UI_BG, 1);
            x += 8;
        }
        if (0U != entry->ip)
        {
            char address[16];
            format_ip(entry->ip, address, sizeof(address));
            (void) text_draw(x, text_y, address, UI_MUTED, UI_BG, 1);
        }
        row++;
    }

    /* 底下一行提示。没触摸的机器点不动，写"点一下继续"只会让人干等。 */
    text_draw_centered(GAME_SCREEN_W / 2, GAME_SCREEN_H - 28,
                       interactive ? "点一下继续" : "检查接线",
                       UI_MUTED, UI_BG, 1);
}

bool health_page_show_if_needed(game_ctx_t * p_ctx)
{
    /* 给同步报状态的那几项一点时间落定。 */
    ctx_sleep(p_ctx, SETTLE_MS);

    if (!health_has_problem())
    {
        GAME_LOG("自检: 全部正常，直接进菜单\r\n");
        return false;
    }

    GAME_LOG("自检: 有问题，显示自检页\r\n");
    draw_page(true);

    /* 等人点一下，或者到点自动走。 */
    uint32_t const deadline = port_now_ms() + AUTO_CONTINUE_MS;
    int            x        = 0;
    int            y        = 0;
    if (!ctx_tap_until(p_ctx, deadline, &x, &y))
    {
        GAME_LOG("自检: %u 秒没人理，自动进菜单\r\n", (unsigned) (AUTO_CONTINUE_MS / 1000U));
    }
    return true;
}

void health_page_show_static(void)
{
    /* 比一句干巴巴的"触摸屏没有响应"信息多得多 —— 那一页上「触摸 故障」本来就
     * 是其中一行，同时还看得到网络连没连上、声音好不好。**这也是最需要自检页的
     * 一种情况**：屏幕是唯一还能说话的器官。 */
    GAME_LOG("自检: 没有触摸，停在自检页\r\n");

    health_entry_t drawn[HEALTH_COUNT];
    health_snapshot(drawn);
    draw_page(false);
    port_backlight(true);

    for (;;)
    {
        /* 慢闪一下背光，好跟"死机了"区分开。 */
        port_sleep_ms(1500U);
        port_backlight(false);
        port_sleep_ms(200U);
        port_backlight(true);

        /* 状态变了就重画。**这一条是必须的**：DHCP 要好几秒甚至几十秒，画一次
         * 就不管的话，网络那行会永远停在"检查中" —— 而这时候屏幕是唯一还能说话
         * 的器官，正是最需要看到"拿到了什么地址"的时候。
         * 只在真的变了才重画，所以不会闪。 */
        health_entry_t now[HEALTH_COUNT];
        health_snapshot(now);
        bool changed = false;
        for (uint32_t i = 0U; i < (uint32_t) HEALTH_COUNT; i++)
        {
            if ((now[i].state != drawn[i].state) ||
                (now[i].note != drawn[i].note) ||
                (now[i].ip != drawn[i].ip))
            {
                changed = true;
                break;
            }
        }
        if (changed)
        {
            for (uint32_t i = 0U; i < (uint32_t) HEALTH_COUNT; i++)
            {
                drawn[i] = now[i];
            }
            draw_page(false);
        }
    }
}
