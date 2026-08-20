/* 数字华容道 3x3：把 1..8 推回顺序，空格在右下角。
 *
 * 棋理和解算器在 game_puzzle_solver.c 里 —— 那个文件不碰屏幕，所以"提示给的是
 * 不是最优解"能在电脑上验证。这里只管画和收触摸。
 */
#include "game_prelude.h"

#include "games.h"

#include "game_port.h"
#include "game_puzzle_solver.h"
#include "game_text.h"

/* 手指走多远才算"滑"而不是"点"。
 *
 * 30 像素约等于一格（84）的三分之一：小孩点屏幕时手指会带着蹭一点，门槛太低会
 * 把点误判成滑；太高又要甩很大一下才认。 */
#define SWIPE_MIN (30)

#define CELL    (84)
#define BOARD_X (30)
#define BOARD_Y (50)

#define PANEL_X (296)
#define PANEL_W (176)

static rect_t hint_button(void)
{
    return rect_make(PANEL_X, 132, PANEL_W, 50);
}

static rect_t shuffle_button(void)
{
    return rect_make(PANEL_X, 196, PANEL_W, 50);
}

static rect_t tile_rect(uint32_t index)
{
    int const col = (int) (index % 3U);
    int const row = (int) (index / 3U);
    return rect_make(BOARD_X + (col * CELL), BOARD_Y + (row * CELL), CELL, CELL);
}

static int tile_at(int px, int py)
{
    int const x = px - BOARD_X;
    int const y = py - BOARD_Y;
    if ((x < 0) || (y < 0) || (x >= (CELL * 3)) || (y >= (CELL * 3)))
    {
        return -1;
    }
    return ((y / CELL) * 3) + (x / CELL);
}

/* 画一格。accent 为真时描一圈高亮（提示用）。 */
static void draw_tile(uint32_t index, uint8_t value, bool accent)
{
    rect_t const rect = rect_inset(tile_rect(index), 3);
    if (0U == value)
    {
        ui_fill(rect, UI_RGB(226, 222, 208));
        return;
    }

    uint16_t const face = UI_RGB(238, 174, 74);
    ui_fill(rect, face);
    ui_frame(rect, 3, accent ? (uint16_t) UI_GOOD : UI_RGB(206, 146, 54));

    digits_t digits;
    text_draw_centered(rect_center_x(rect),
                       rect_center_y(rect) - ((int) text_height(3) / 2),
                       digits_str(&digits, value), UI_HEADER_INK, face, 3);
}

static void draw_board(uint8_t const * p_state)
{
    for (uint32_t index = 0U; index < PUZZLE_CELLS; index++)
    {
        draw_tile(index, p_state[index], false);
    }
}

/* 菜单图标：一个缺了右下角的 2x2 方阵。 */
void puzzle_icon(rect_t area, uint16_t face)
{
    int const size = 28;
    int const gap  = 4;
    int const x0   = rect_center_x(area) - size - (gap / 2);
    int const y0   = rect_center_y(area) - size - (gap / 2);

    for (int slot = 0; slot < 4; slot++)
    {
        if (3 == slot)
        {
            continue;
        }
        rect_t const rect = rect_make(x0 + ((slot % 2) * (size + gap)),
                                      y0 + ((slot / 2) * (size + gap)),
                                      size, size);
        ui_fill(rect, UI_HEADER_INK);
        ui_frame(rect, 2, face);
    }
}

/* 侧栏上方的步数。 */
static void draw_moves(uint32_t moves)
{
    int const y = 60;
    ui_fill(rect_make(PANEL_X, y, PANEL_W, 24), UI_BG);

    digits_t  digits;
    int const x = text_draw(PANEL_X, y, "步", UI_MUTED, UI_BG, 1);
    (void) text_draw(x + 8, y, digits_str(&digits, moves), UI_INK, UI_BG, 1);
}

/* 提示之后那行"最少 N 步"。has = false 表示解算器没给出保真的步数。 */
static void draw_remaining(bool has, uint32_t remaining)
{
    int const y = 92;
    ui_fill(rect_make(PANEL_X, y, PANEL_W, 24), UI_BG);
    if (!has)
    {
        return;
    }

    digits_t  digits;
    int       x = text_draw(PANEL_X, y, "最少", UI_MUTED, UI_BG, 1);
    x = text_draw(x + 6, y, digits_str(&digits, remaining), UI_GOOD, UI_BG, 1);
    (void) text_draw(x + 4, y, "步", UI_MUTED, UI_BG, 1);
}

static void draw_side_panel(void)
{
    ui_button(hint_button(), "提示", UI_GOOD, UI_HEADER_INK, 2);
    ui_button(shuffle_button(), "打乱", UI_BUTTON, UI_INK, 2);
}

void puzzle_play(game_ctx_t * p_ctx)
{
    ui_header(g_game_names[3]);

    for (;;)
    {
        uint8_t state[PUZZLE_CELLS];
        puzzle_shuffled(state, &p_ctx->rng);
        uint32_t moves = 0U;

        ui_clear_body();
        draw_board(state);
        draw_moves(moves);
        draw_side_panel();
        ctx_settle(p_ctx);

        /* 手指按下的位置。抬起时跟落点一比就知道这是"点"还是"滑"，也知道往哪
         * 滑 —— input 层保证按下报的是按下点、抬起报的是最后一个稳定位置。 */
        bool restart = false;
        while (!puzzle_is_solved(state))
        {
            int  start_x   = 0;
            int  start_y   = 0;
            int  held      = -1;
            bool have_press = false;

            int x = 0;
            int y = 0;
            for (;;)
            {
                input_event_t const event = ctx_event(p_ctx, &x, &y);
                if (INPUT_PRESS == event)
                {
                    /* 按住哪一格就把它描亮：滑动没有跟手动画（没有帧缓冲，跟手
                     * 重画会闪），至少得让孩子知道"我接住你的手指了"。 */
                    int const tile = tile_at(x, y);
                    held = ((tile >= 0) && (0U != state[tile])) ? tile : -1;
                    if (held >= 0)
                    {
                        draw_tile((uint32_t) held, state[held], true);
                    }
                    start_x    = x;
                    start_y    = y;
                    have_press = true;
                }
                else if (INPUT_RELEASE == event)
                {
                    break;
                }
                else
                {
                    /* 拖动，忽略。 */
                }
            }

            if (ctx_switch_requested())
            {
                return;
            }
            if (ctx_take_dirty(p_ctx))
            {
                /* 暂停画面盖过屏幕：整局重画（棋盘 + 侧栏）。按住的高亮也一起没
                 * 了，所以那次按下作废。 */
                ui_header(g_game_names[3]);
                ui_clear_body();
                draw_board(state);
                draw_moves(moves);
                draw_side_panel();
                continue;
            }

            if (!have_press)
            {
                start_x = x;
                start_y = y;
            }
            /* 松开之后先把高亮撤掉，不管这一下算不算数。 */
            if ((held >= 0) && (0U != state[held]))
            {
                draw_tile((uint32_t) held, state[held], false);
            }

            if (rect_contains(rect_touch_area(ui_back_button()), x, y))
            {
                return;
            }
            if (rect_contains(rect_touch_area(shuffle_button()), x, y))
            {
                restart = true;
                break;
            }
            if (rect_contains(rect_touch_area(hint_button()), x, y))
            {
                uint32_t tile          = 0U;
                uint32_t remaining     = 0U;
                bool     has_remaining = false;
                if (!puzzle_hint(state, &tile, &remaining, &has_remaining))
                {
                    continue;
                }
                GAME_LOG("华容道: 提示推 %u 号位，最少还要 %u 步\r\n",
                         (unsigned) tile, (unsigned) remaining);
                draw_remaining(has_remaining, remaining);
                /* 闪三下要推的那一格，不替孩子推 —— 手得是他自己动的。 */
                for (uint32_t k = 0U; k < 3U; k++)
                {
                    draw_tile(tile, state[tile], true);
                    ctx_sleep(p_ctx, 200U);
                    draw_tile(tile, state[tile], false);
                    ctx_sleep(p_ctx, 140U);
                }
                continue;
            }

            /* 点还是滑：手指走的直线距离超过 SWIPE_MIN 就当滑。 */
            int const dx  = x - start_x;
            int const dy  = y - start_y;
            int const adx = (dx < 0) ? -dx : dx;
            int const ady = (dy < 0) ? -dy : dy;

            uint8_t before[PUZZLE_CELLS];
            for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
            {
                before[i] = state[i];
            }

            uint32_t moved = 0U;
            if (((adx > ady) ? adx : ady) >= SWIPE_MIN)
            {
                /* 滑：按在哪一格上就推哪一格，方向取位移大的那个轴。 */
                int const sx  = (adx >= ady) ? ((dx > 0) ? 1 : ((dx < 0) ? -1 : 0)) : 0;
                int const sy  = (adx >= ady) ? 0 : ((dy > 0) ? 1 : ((dy < 0) ? -1 : 0));
                int       who = held;
                if (who < 0)
                {
                    who = tile_at(start_x, start_y);
                }
                if (who >= 0)
                {
                    moved = puzzle_slide_swipe(state, (uint32_t) who, sx, sy);
                }
            }
            else
            {
                /* 点：抬起在哪一格就推哪一格。整排一起走，所以点空格所在行/列的
                 * 任意一格都管用，手指不用瞄准。 */
                int const who = tile_at(x, y);
                if (who >= 0)
                {
                    moved = puzzle_slide_run(state, (uint32_t) who);
                }
            }

            if (moved > 0U)
            {
                moves += moved;
                /* 只重画真的变了的格子，别整屏刷。 */
                for (uint32_t index = 0U; index < PUZZLE_CELLS; index++)
                {
                    if (before[index] != state[index])
                    {
                        draw_tile(index, state[index], false);
                    }
                }
                draw_moves(moves);
                draw_remaining(false, 0U);
            }
        }

        if (restart)
        {
            continue;
        }

        GAME_LOG("华容道: %u 步拼好\r\n", (unsigned) moves);
        ui_banner("拼好了", UI_GOOD, UI_HEADER_INK);

        int const    center = GAME_SCREEN_W / 2;
        int const    y      = (GAME_SCREEN_H / 2) + 40;
        digits_t     digits;
        char const * value = digits_str(&digits, moves);
        int const    width = (int) text_width(value, 1) + 4 + (int) text_width("步", 1);
        int const    x     = text_draw(center - (width / 2), y, value, UI_ACCENT, UI_BG, 1);
        (void) text_draw(x + 4, y, "步", UI_INK, UI_BG, 1);

        ctx_settle(p_ctx);
        int tap_x = 0;
        int tap_y = 0;
        ctx_tap(p_ctx, &tap_x, &tap_y);
        if (rect_contains(rect_touch_area(ui_back_button()), tap_x, tap_y))
        {
            return;
        }
    }
}
