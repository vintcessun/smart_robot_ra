#include "game_prelude.h"

#include "game_ui.h"
#include "game_text.h"

uint16_t const g_ui_card_colors[4] = {
    UI_RGB(232, 116, 92),  /* 三子棋 */
    UI_RGB(84, 160, 196),  /* 记忆翻牌 */
    UI_RGB(122, 172, 88),  /* 打地鼠 */
    UI_RGB(196, 148, 72),  /* 华容道 */
};

void ui_fill(rect_t rect, uint16_t color)
{
    port_fill(rect.x, rect.y, rect_right(rect), rect_bottom(rect), color);
}

void ui_frame(rect_t rect, int thickness, uint16_t color)
{
    if ((thickness <= 0) || (rect.w <= 0) || (rect.h <= 0))
    {
        return;
    }
    int t = thickness;
    if (t > rect.w)
    {
        t = rect.w;
    }
    if (t > rect.h)
    {
        t = rect.h;
    }

    /* 上下两条画满宽，左右两条只画中间剩下的，四角不会重复推两遍像素。 */
    port_fill(rect.x, rect.y, rect_right(rect), rect.y + t, color);
    port_fill(rect.x, rect_bottom(rect) - t, rect_right(rect), rect_bottom(rect), color);
    port_fill(rect.x, rect.y + t, rect.x + t, rect_bottom(rect) - t, color);
    port_fill(rect_right(rect) - t, rect.y + t, rect_right(rect), rect_bottom(rect) - t, color);
}

/* 整数平方根。牛顿法，几次就收敛；只给 ui_disc 用，输入不超过 radius^2。 */
static int isqrt_u32(uint32_t value)
{
    if (0U == value)
    {
        return 0;
    }
    uint32_t guess = value;
    uint32_t next  = (guess + 1U) / 2U;
    while (next < guess)
    {
        guess = next;
        next  = (guess + (value / guess)) / 2U;
    }
    return (int) guess;
}

void ui_disc(int cx, int cy, int radius, uint16_t color)
{
    if (radius <= 0)
    {
        return;
    }
    int const r2 = radius * radius;
    for (int dy = -radius; dy <= radius; dy++)
    {
        int const half = isqrt_u32((uint32_t) (r2 - (dy * dy)));
        if (half <= 0)
        {
            continue;
        }
        port_fill(cx - half, cy + dy, cx + half + 1, cy + dy + 1, color);
    }
}

void ui_ring(int cx, int cy, int radius, int thickness, uint16_t color, uint16_t hole)
{
    /* 先画实心再挖掉中间，两次 ui_disc。比逐行算内外两个半宽省事，代价是中间那
     * 块像素推了两遍 —— 棋子那么大点地方，看不出来。 */
    ui_disc(cx, cy, radius, color);
    ui_disc(cx, cy, radius - thickness, hole);
}

void ui_stroke_line(int x0, int y0, int x1, int y1, int thickness, uint16_t color)
{
    int x  = x0;
    int y  = y0;
    int dx = (x1 > x) ? (x1 - x) : (x - x1);
    int dy = (y1 > y) ? (y1 - y) : (y - y1);
    int sx = (x < x1) ? 1 : -1;
    int sy = (y < y1) ? 1 : -1;
    int err = dx - dy;
    int const half = thickness / 2;

    for (;;)
    {
        port_fill(x - half, y - half, x - half + thickness, y - half + thickness, color);
        if ((x == x1) && (y == y1))
        {
            break;
        }
        int const e2 = 2 * err;
        if (e2 > -dy)
        {
            err -= dy;
            x   += sx;
        }
        if (e2 < dx)
        {
            err += dx;
            y   += sy;
        }
    }
}

void ui_button(rect_t rect, char const * label, uint16_t face, uint16_t ink, uint16_t scale)
{
    ui_fill(rect, face);
    ui_frame(rect, 2, UI_EDGE);
    int const y = rect_center_y(rect) - ((int) text_height(scale) / 2);
    text_draw_centered(rect_center_x(rect), y, label, ink, face, scale);
}

void ui_header(char const * title)
{
    port_fill(0, 0, GAME_SCREEN_W, UI_HEADER_H, UI_HEADER_BG);
    ui_button(ui_back_button(), "返回", UI_BUTTON, UI_INK, 1);
    (void) text_draw(rect_right(ui_back_button()) + 14,
                     (UI_HEADER_H / 2) - ((int) text_height(1) / 2),
                     title, UI_HEADER_INK, UI_HEADER_BG, 1);
}

void ui_set_status(char const * text, uint16_t ink)
{
    rect_t const area = ui_header_status();
    ui_fill(area, UI_HEADER_BG);
    int const x = rect_right(area) - (int) text_width(text, 1);
    int const y = rect_center_y(area) - ((int) text_height(1) / 2);
    (void) text_draw(x, y, text, ink, UI_HEADER_BG, 1);
}

void ui_clear_body(void)
{
    port_fill(0, UI_HEADER_H, GAME_SCREEN_W, GAME_SCREEN_H, UI_BG);
}

void ui_banner_at(int x0, int x1, char const * message, uint16_t face, uint16_t ink)
{
    int const    height = 72;
    rect_t const rect   = rect_make(x0, (GAME_SCREEN_H - height) / 2, x1 - x0, height);

    ui_fill(rect, face);
    port_fill(rect.x, rect.y, rect_right(rect), rect.y + 3, ink);
    port_fill(rect.x, rect_bottom(rect) - 3, rect_right(rect), rect_bottom(rect), ink);
    text_draw_centered(rect_center_x(rect),
                       rect_center_y(rect) - ((int) text_height(2) / 2),
                       message, ink, face, 2);
}

void ui_banner(char const * message, uint16_t face, uint16_t ink)
{
    ui_banner_at(0, GAME_SCREEN_W, message, face, ink);
}
