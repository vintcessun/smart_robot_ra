/* 记忆翻牌：翻开两张，一样就留着，不一样就扣回去，全配上就赢。
 *
 * 三个关卡是 4 / 6 / 9 对牌，翻完自动进下一关，第三关过了回到第一关。
 *
 * # 牌面为什么是画出来的形状，不是表情图
 *
 * 仓库里现成有 22 张表情图，第一反应是拿来当牌面。但那些图存的是 120x80 的逻辑
 * 网格，而第三关的牌只有 68x78 —— 驱动的 1bpp 绘制只能整数倍**放大**，没有裁剪
 * 也没有缩小，塞不进去。为一个牌面去给驱动加缩放路径不值得，而且颜色 + 形状两
 * 个维度对小孩本来就比黑白线稿好认，所以牌面是用色块画的：九种形状 x 九种颜色，
 * 一一对应。
 *
 * （打地鼠的地鼠洞有 144x121，装得下 120x80，所以那个游戏**是**直接用表情图的。）
 */
#include "game_prelude.h"

#include "games.h"

#include "game_port.h"
#include "game_text.h"

/* 三个关卡，各是几对牌。9 对 = 18 张，6 列 3 行刚好铺满。 */
static uint8_t const s_stages[3] = {4U, 6U, 9U};
#define MAX_CARDS (18)
#define SYMBOL_COUNT (9)

typedef enum e_shape
{
    SHAPE_DISC = 0,
    SHAPE_SQUARE,
    SHAPE_TRIANGLE,
    SHAPE_DIAMOND,
    SHAPE_CROSS,
    SHAPE_RING,
    SHAPE_BAR,
    SHAPE_CORNER,
    SHAPE_STAR,
} shape_t;

/* 九种符号。颜色和形状一起变，所以就算把颜色看成一样，形状还能区分。 */
static uint16_t const s_symbol_colors[SYMBOL_COUNT] = {
    UI_RGB(228, 84, 72),   UI_RGB(72, 132, 208),  UI_RGB(86, 168, 88),
    UI_RGB(240, 176, 48),  UI_RGB(160, 96, 196),  UI_RGB(64, 176, 176),
    UI_RGB(232, 120, 160), UI_RGB(140, 110, 72),  UI_RGB(96, 104, 124),
};

typedef struct st_deal
{
    /* 每张牌的符号编号，长度 = 对数 x 2。 */
    uint8_t cards[MAX_CARDS];
    uint8_t count;
    /* 已经配对成功、永久亮着的牌。 */
    bool    matched[MAX_CARDS];
} deal_t;

/* 牌桌的可用区域。 */
static rect_t table_rect(void)
{
    return rect_make(8, UI_HEADER_H + 6, GAME_SCREEN_W - 16, GAME_SCREEN_H - UI_HEADER_H - 14);
}

/* 发一局 pairs 对牌：每种符号正好两张，然后洗匀。 */
static void deal_new(deal_t * p_deal, uint32_t pairs, rng_t * p_rng)
{
    if (pairs > SYMBOL_COUNT)
    {
        pairs = SYMBOL_COUNT;
    }
    uint32_t const count = pairs * 2U;
    for (uint32_t i = 0U; i < count; i++)
    {
        p_deal->cards[i]   = (uint8_t) (i / 2U);
        p_deal->matched[i] = false;
    }
    rng_shuffle_u8(p_rng, p_deal->cards, count);
    p_deal->count = (uint8_t) count;
}

static bool deal_all_matched(deal_t const * p_deal)
{
    for (uint32_t i = 0U; i < p_deal->count; i++)
    {
        if (!p_deal->matched[i])
        {
            return false;
        }
    }
    return true;
}

/* 这一关排几列几行。牌尽量方，别一条一条的。 */
static void layout_of(uint32_t count, int * p_cols, int * p_rows)
{
    if (8U == count)
    {
        *p_cols = 4;
        *p_rows = 2;
    }
    else if (12U == count)
    {
        *p_cols = 4;
        *p_rows = 3;
    }
    else
    {
        *p_cols = 6;
        *p_rows = 3;
    }
}

static rect_t card_rect(uint32_t index, uint32_t count)
{
    int const gap = 8;
    int       cols;
    int       rows;
    layout_of(count, &cols, &rows);

    rect_t const table = table_rect();
    int const    w     = (table.w - (gap * (cols + 1))) / cols;
    int const    h     = (table.h - (gap * (rows + 1))) / rows;
    int const    col   = (int) index % cols;
    int const    row   = (int) index / cols;
    return rect_make(table.x + gap + (col * (w + gap)),
                     table.y + gap + (row * (h + gap)),
                     w, h);
}

/* 画一个符号，铺满 area。 */
static void draw_symbol(rect_t area, uint32_t symbol, uint16_t back)
{
    int const      cx    = rect_center_x(area);
    int const      cy    = rect_center_y(area);
    int const      side  = (area.w < area.h) ? area.w : area.h;
    int            r     = (side / 2) - 6;
    uint16_t const color = s_symbol_colors[symbol];

    if (r < 4)
    {
        r = 4;
    }

    switch ((shape_t) symbol)
    {
        case SHAPE_DISC:
            ui_disc(cx, cy, r, color);
            break;

        case SHAPE_SQUARE:
            ui_fill(rect_make(cx - r, cy - r, r * 2, r * 2), color);
            break;

        case SHAPE_TRIANGLE:
            /* 一行一行地收窄，堆出一个等腰三角。 */
            for (int row = 0; row < (r * 2); row++)
            {
                int const half = (row * r) / (r * 2);
                ui_fill(rect_make(cx - half, cy - r + row, (half * 2) + 1, 1), color);
            }
            break;

        case SHAPE_DIAMOND:
            for (int row = 0; row < (r * 2); row++)
            {
                int const half = (row < r) ? row : ((r * 2) - row);
                ui_fill(rect_make(cx - half, cy - r + row, (half * 2) + 1, 1), color);
            }
            break;

        case SHAPE_CROSS:
        {
            int const arm = r / 3;
            ui_fill(rect_make(cx - arm, cy - r, arm * 2, r * 2), color);
            ui_fill(rect_make(cx - r, cy - arm, r * 2, arm * 2), color);
            break;
        }

        case SHAPE_RING:
            ui_ring(cx, cy, r, r / 3, color, back);
            break;

        case SHAPE_BAR:
            ui_fill(rect_make(cx - r, cy - (r / 3), r * 2, (r * 2) / 3), color);
            break;

        case SHAPE_CORNER:
        {
            int const arm = (r * 2) / 3;
            ui_fill(rect_make(cx - r, cy - r, arm, r * 2), color);
            ui_fill(rect_make(cx - r, cy + r - arm, r * 2, arm), color);
            break;
        }

        default:
        {
            /* 一个方块加一个转 45 度的方块，够像颗星。 */
            int const arm = (r * 2) / 3;
            ui_fill(rect_make(cx - arm, cy - arm, arm * 2, arm * 2), color);
            for (int row = 0; row < (r * 2); row++)
            {
                int const half = (row < r) ? row : ((r * 2) - row);
                ui_fill(rect_make(cx - half, cy - r + row, (half * 2) + 1, 1), color);
            }
            break;
        }
    }
}

/* 画一张牌。face_up 决定是牌面还是牌背。 */
static void draw_card(uint32_t index, deal_t const * p_deal, bool face_up)
{
    rect_t const rect = card_rect(index, p_deal->count);
    if (face_up)
    {
        /* 配对成功的牌底色发绿，跟"正翻着看"的白底区分开。 */
        uint16_t const back = p_deal->matched[index] ? UI_RGB(220, 242, 224)
                                                     : UI_RGB(252, 252, 250);
        ui_fill(rect, back);
        ui_frame(rect, 2, UI_EDGE);
        draw_symbol(rect_inset(rect, 6), p_deal->cards[index], back);
    }
    else
    {
        uint16_t const back = UI_RGB(84, 132, 190);
        ui_fill(rect, back);
        ui_frame(rect, 2, UI_RGB(56, 96, 148));
        /* 牌背上画个问号，比纯色块更像"还没翻开"。 */
        text_draw_centered(rect_center_x(rect),
                           rect_center_y(rect) - ((int) text_height(2) / 2),
                           "?", UI_HEADER_INK, back, 2);
    }
}

/* 菜单图标：两张叠着的牌。
 *
 * face 是卡片底色。这个图标自带配色用不上它，但四个游戏的 icon 签名保持一致，
 * 菜单那边才能一视同仁地调。 */
void memory_icon(rect_t area, uint16_t face)
{
    (void) face;
    int const    w     = 40;
    int const    h     = 56;
    rect_t const back  = rect_make(rect_center_x(area) - w + 2, rect_center_y(area) - (h / 2) - 4, w, h);
    rect_t const front = rect_make(rect_center_x(area) - 4, rect_center_y(area) - (h / 2) + 6, w, h);

    ui_fill(back, UI_RGB(56, 96, 148));
    ui_frame(back, 2, UI_HEADER_INK);
    ui_fill(front, UI_RGB(252, 252, 250));
    ui_frame(front, 2, UI_HEADER_INK);
    ui_disc(rect_center_x(front), rect_center_y(front), 12, UI_RGB(228, 84, 72));
}

/* 顶栏右边写"关 N   步 M"。 */
static void draw_status(uint32_t stage, uint32_t moves)
{
    rect_t const area = ui_header_status();
    ui_fill(area, UI_HEADER_BG);

    int const y = rect_center_y(area) - ((int) text_height(1) / 2);
    int       x = area.x + 40;
    digits_t  digits;

    x = text_draw(x, y, "关", UI_HEADER_INK, UI_HEADER_BG, 1);
    x = text_draw(x + 4, y, digits_str(&digits, stage + 1U), UI_HEADER_INK, UI_HEADER_BG, 1);
    x = text_draw(x + 20, y, "步", UI_HEADER_INK, UI_HEADER_BG, 1);
    (void) text_draw(x + 4, y, digits_str(&digits, moves), UI_HEADER_INK, UI_HEADER_BG, 1);
}

/* "全找到了 / 用时 N 秒"。 */
static void finish_banner(uint32_t seconds)
{
    ui_banner("全找到了", UI_GOOD, UI_HEADER_INK);

    int const center = GAME_SCREEN_W / 2;
    int const y      = (GAME_SCREEN_H / 2) + 40;
    ui_fill(rect_make(0, y, GAME_SCREEN_W, (int) text_height(1)), UI_BG);

    /* "用时" + 数字 + "秒"，三段拼出来 —— 没有 alloc，格式化不了整句。 */
    digits_t     digits;
    char const * value = digits_str(&digits, seconds);
    int const    width = (int) text_width("用时", 1) + 8 +
                         (int) text_width(value, 1) + 4 +
                         (int) text_width("秒", 1);
    int x = center - (width / 2);
    x = text_draw(x, y, "用时", UI_INK, UI_BG, 1);
    x = text_draw(x + 8, y, value, UI_ACCENT, UI_BG, 1);
    (void) text_draw(x + 4, y, "秒", UI_INK, UI_BG, 1);
}

void memory_play(game_ctx_t * p_ctx)
{
    uint32_t stage = 0U;

    ui_header(g_game_names[1]);

    for (;;)
    {
        deal_t deal;
        deal_new(&deal, s_stages[stage], &p_ctx->rng);

        uint32_t       moves   = 0U;
        uint32_t const started = port_now_ms();

        ui_clear_body();
        draw_status(stage, moves);
        for (uint32_t index = 0U; index < deal.count; index++)
        {
            draw_card(index, &deal, false);
        }
        ctx_settle(p_ctx);

        /* 当前翻开、还没判定的那张牌。-1 = 没有。 */
        int open = -1;

        while (!deal_all_matched(&deal))
        {
            int x = 0;
            int y = 0;
            ctx_tap(p_ctx, &x, &y);

            if (ctx_switch_requested())
            {
                return;
            }
            if (ctx_take_dirty(p_ctx))
            {
                /* 暂停画面盖过屏幕，把这一局的牌桌照当前状态重画。正翻着还没判
                 * 定的那张也要照样翻着，不然孩子刚记住的牌就没了。 */
                ui_header(g_game_names[1]);
                ui_clear_body();
                draw_status(stage, moves);
                for (uint32_t index = 0U; index < deal.count; index++)
                {
                    bool const face_up = deal.matched[index] || (open == (int) index);
                    draw_card(index, &deal, face_up);
                }
                continue;
            }
            if (rect_contains(rect_touch_area(ui_back_button()), x, y))
            {
                return;
            }

            int hit = -1;
            for (uint32_t index = 0U; index < deal.count; index++)
            {
                if (rect_contains(card_rect(index, deal.count), x, y))
                {
                    hit = (int) index;
                    break;
                }
            }
            /* 没点在牌上、已经配上的、或者正翻着的那张，再点没有意义。 */
            if ((hit < 0) || deal.matched[hit] || (open == hit))
            {
                continue;
            }

            draw_card((uint32_t) hit, &deal, true);

            if (open < 0)
            {
                open = hit;
                continue;
            }

            moves++;
            draw_status(stage, moves);
            if (deal.cards[open] == deal.cards[hit])
            {
                deal.matched[open] = true;
                deal.matched[hit]  = true;
                /* 重画成"已配对"的绿底。 */
                draw_card((uint32_t) open, &deal, true);
                draw_card((uint32_t) hit, &deal, true);
            }
            else
            {
                /* 让孩子看清楚了再扣回去。停短了记不住，停长了嫌慢。 */
                ctx_sleep(p_ctx, 750U);
                draw_card((uint32_t) open, &deal, false);
                draw_card((uint32_t) hit, &deal, false);
            }
            open = -1;
        }

        uint32_t const seconds = (port_now_ms() - started) / 1000U;
        GAME_LOG("记忆翻牌: 第 %u 关完成，%u 步 %u 秒\r\n",
                 (unsigned) (stage + 1U), (unsigned) moves, (unsigned) seconds);
        finish_banner(seconds);

        ctx_settle(p_ctx);
        int x = 0;
        int y = 0;
        ctx_tap(p_ctx, &x, &y);
        if (rect_contains(rect_touch_area(ui_back_button()), x, y))
        {
            return;
        }
        stage = (stage + 1U) % 3U;
    }
}
