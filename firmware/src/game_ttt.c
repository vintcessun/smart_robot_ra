/* 三子棋：孩子红 O，机器人蓝 X。
 *
 * 棋理和"故意让孩子赢"的策略全在 game_ttt_ai.c 里，那个文件不碰屏幕所以能在电
 * 脑上跑蒙特卡洛标定。这里只管画和收触摸。
 *
 * 版面：左边 240x240 的棋盘（一格 80 像素，比小孩指头肚大不少），右边一条侧栏
 * 放状态、比分、难度和重来。整局过程中**只重画落子的那一格**，棋盘线和侧栏都是
 * 进场画一次。
 */
#include "game_prelude.h"

#include "games.h"

#include "game_port.h"
#include "game_text.h"
#include "game_ttt_ai.h"

#define CELL    (80)
#define BOARD_X (24)
#define BOARD_Y (56)
#define GRID    (3)

#define PANEL_X (280)
#define PANEL_W (192)

/* 机器人"想"多久。它其实一毫秒就算完了，但立刻落子看着像屏幕自己跳了一下；
 * 停一下，孩子才看得出这是**对方在下棋**。 */
#define THINK_MS (420U)

typedef struct st_ttt_score
{
    uint32_t child;
    uint32_t robot;
    uint32_t draw;
} ttt_score_t;

typedef enum e_round_end
{
    ROUND_FINISHED = 0,
    ROUND_RESTART,
    ROUND_QUIT,
} round_end_t;

static rect_t status_rect(void)
{
    return rect_make(PANEL_X, BOARD_Y, PANEL_W, 36);
}

static rect_t level_button(void)
{
    return rect_make(PANEL_X, 186, PANEL_W, 46);
}

static rect_t restart_button(void)
{
    return rect_make(PANEL_X, 244, PANEL_W, 46);
}

/* 第 index 格的矩形（含棋盘线，画格子内容时要往里缩）。 */
static rect_t cell_rect(uint32_t index)
{
    int const col = (int) (index % 3U);
    int const row = (int) (index / 3U);
    return rect_make(BOARD_X + (col * CELL), BOARD_Y + (row * CELL), CELL, CELL);
}

/* 触摸点落在哪一格，没落在棋盘上就返回 -1。 */
static int cell_at(int px, int py)
{
    int const x = px - BOARD_X;
    int const y = py - BOARD_Y;
    if ((x < 0) || (y < 0) || (x >= (CELL * 3)) || (y >= (CELL * 3)))
    {
        return -1;
    }
    return ((y / CELL) * 3) + (x / CELL);
}

/* 菜单卡片上的图标：一个小棋盘，一个 O 一个 X。 */
void ttt_icon(rect_t area, uint16_t face)
{
    int size = (area.h < area.w) ? area.h : area.w;
    if (size > 72)
    {
        size = 72;
    }
    int const x0   = rect_center_x(area) - (size / 2);
    int const y0   = rect_center_y(area) - (size / 2);
    int const step = size / 3;

    for (int i = 1; i < 3; i++)
    {
        ui_fill(rect_make(x0 + (i * step), y0, 2, size), UI_HEADER_INK);
        ui_fill(rect_make(x0, y0 + (i * step), size, 2), UI_HEADER_INK);
    }
    ui_ring(x0 + (step / 2), y0 + (step / 2), (step / 2) - 3, 3, UI_HEADER_INK, face);

    int const cx = x0 + (step * 2) + (step / 2);
    int const cy = y0 + step + (step / 2);
    int const r  = (step / 2) - 4;
    ui_stroke_line(cx - r, cy - r, cx + r, cy + r, 3, UI_HEADER_INK);
    ui_stroke_line(cx + r, cy - r, cx - r, cy + r, 3, UI_HEADER_INK);
}

/* 棋盘的四条线。进场画一次。 */
static void draw_grid(void)
{
    int const span = CELL * 3;
    for (int i = 1; i < 3; i++)
    {
        ui_fill(rect_make(BOARD_X + (i * CELL) - (GRID / 2), BOARD_Y, GRID, span), UI_SLATE);
        ui_fill(rect_make(BOARD_X, BOARD_Y + (i * CELL) - (GRID / 2), span, GRID), UI_SLATE);
    }
}

/* 画一格：先用 back 抹掉，再按棋子画。 */
static void draw_cell(uint32_t index, ttt_cell_t cell, uint16_t back)
{
    /* 往里缩 GRID，免得把棋盘线盖掉。 */
    rect_t const area   = rect_inset(cell_rect(index), GRID);
    int const    cx     = rect_center_x(area);
    int const    cy     = rect_center_y(area);
    int const    side   = (area.w < area.h) ? area.w : area.h;
    int const    radius = (side / 2) - 6;

    ui_fill(area, back);
    if (TTT_CHILD == cell)
    {
        ui_ring(cx, cy, radius, 7, UI_ACCENT, back);
    }
    else if (TTT_ROBOT == cell)
    {
        int const r = radius - 4;
        ui_stroke_line(cx - r, cy - r, cx + r, cy + r, 8, UI_ROBOT);
        ui_stroke_line(cx + r, cy - r, cx - r, cy + r, 8, UI_ROBOT);
    }
    else
    {
        /* 空格，抹掉就完了。 */
    }
}

/* 大字状态。先擦后写，所以短句能盖掉长句。 */
static void set_status(char const * message, uint16_t color)
{
    rect_t const area = status_rect();
    ui_fill(area, UI_BG);
    (void) text_draw(area.x, area.y, message, color, UI_BG, 2);
}

/* 比分三行。
 *
 * 三行放在状态区(56..92)和"难度"标题(168)之间：102/124/146，最后一行的字底在
 * 162，离 168 还有 6 像素。原来是 110 起，第三行的"平"正好压在"难度"上。 */
static void draw_score(ttt_score_t score)
{
    static char const * const labels[3] = {"你", "我", "平"};
    uint16_t const            colors[3] = {UI_ACCENT, UI_ROBOT, UI_MUTED};
    uint32_t const            values[3] = {score.child, score.robot, score.draw};

    int const top  = 102;
    int const line = 22;
    for (uint32_t i = 0U; i < 3U; i++)
    {
        int const y = top + ((int) i * line);
        ui_fill(rect_make(PANEL_X, y, PANEL_W, line), UI_BG);
        int const x = text_draw(PANEL_X, y, labels[i], colors[i], UI_BG, 1);
        digits_t  digits;
        (void) text_draw(x + 8, y, digits_str(&digits, values[i]), colors[i], UI_BG, 1);
    }
}

/* 难度按钮。颜色跟着档位变，孩子不认字也能看出换了。 */
static void draw_level_button(ttt_level_t level)
{
    uint16_t face;
    switch (level)
    {
        case TTT_EASY:   face = UI_GOOD; break;
        case TTT_NORMAL: face = UI_WARN; break;
        default:         face = UI_ACCENT; break;
    }
    (void) text_draw(PANEL_X, 168, "难度", UI_MUTED, UI_BG, 1);
    ui_button(level_button(), ttt_level_label(level), face, UI_HEADER_INK, 2);
}

/* 右侧栏整体重画：比分、难度、重来。
 *
 * 每一局开头都要重来一遍，不能只在进场时画一次：新一局开头整块正文会被擦掉，
 * 侧栏得跟着重画。放在一个函数里也免得"擦了忘了补"。 */
static void draw_panel(ttt_score_t score, ttt_level_t level)
{
    draw_score(score);
    draw_level_button(level);
    ui_button(restart_button(), "重来", UI_BUTTON, UI_INK, 2);
}

/* 暂停画面盖过屏幕之后，把这一局的样子整个重画出来。
 *
 * **比分也要重画。** 胜负横幅只横跨棋盘那半边（ui_banner_at），但暂停用的是整
 * 屏宽的 ui_banner，比分正好在它底下。 */
static void repaint(uint8_t const * p_board, ttt_level_t level, ttt_score_t score)
{
    ui_header(g_game_names[0]);
    ui_clear_body();
    draw_panel(score, level);
    for (uint32_t index = 0U; index < TTT_CELLS; index++)
    {
        draw_cell(index, (ttt_cell_t) p_board[index], UI_BG);
    }
    draw_grid();
}

/* 把赢的那三格底色点亮，让孩子看见自己是怎么连成线的。 */
static void highlight(game_ctx_t * p_ctx, uint8_t const * p_board, uint8_t const * p_line)
{
    uint16_t const back = (TTT_CHILD == p_board[p_line[0]]) ? UI_RGB(214, 240, 220)
                                                            : UI_RGB(214, 226, 244);
    /* 闪两下再定住，比直接换色显眼。 */
    for (uint32_t round = 0U; round < 3U; round++)
    {
        uint16_t const face = (0U == (round % 2U)) ? back : (uint16_t) UI_BG;
        for (uint32_t k = 0U; k < 3U; k++)
        {
            draw_cell(p_line[k], (ttt_cell_t) p_board[p_line[k]], face);
        }
        ctx_sleep(p_ctx, 160U);
    }
    for (uint32_t k = 0U; k < 3U; k++)
    {
        draw_cell(p_line[k], (ttt_cell_t) p_board[p_line[k]], back);
    }
    draw_grid();
}

/* 下一整局。 */
static round_end_t round_play(game_ctx_t *     p_ctx,
                              ttt_opponent_t * p_opponent,
                              bool             child_first,
                              ttt_score_t      score,
                              ttt_outcome_t *  p_result)
{
    uint8_t board[TTT_CELLS] = {0U};
    bool    child_turn       = child_first;

    /* 清盘：九格全抹一遍，再把线补上（横幅会盖住棋盘中间那条）。 */
    for (uint32_t index = 0U; index < TTT_CELLS; index++)
    {
        draw_cell(index, TTT_EMPTY, UI_BG);
    }
    draw_grid();
    ctx_settle(p_ctx);

    for (;;)
    {
        ttt_outcome_t const outcome = ttt_outcome(board);
        if (TTT_ONGOING != outcome)
        {
            uint8_t line[3];
            if (ttt_winning_line(board, line))
            {
                highlight(p_ctx, board, line);
            }
            *p_result = outcome;
            return ROUND_FINISHED;
        }

        if (child_turn)
        {
            set_status("轮到你了", UI_ACCENT);
            int spot = -1;
            while (spot < 0)
            {
                int x = 0;
                int y = 0;
                ctx_tap(p_ctx, &x, &y);
                if (ctx_switch_requested())
                {
                    return ROUND_QUIT;
                }
                if (ctx_take_dirty(p_ctx))
                {
                    repaint(board, p_opponent->level, score);
                    set_status("轮到你了", UI_ACCENT);
                    continue;
                }
                if (rect_contains(rect_touch_area(ui_back_button()), x, y))
                {
                    return ROUND_QUIT;
                }
                if (rect_contains(rect_touch_area(restart_button()), x, y))
                {
                    return ROUND_RESTART;
                }
                if (rect_contains(rect_touch_area(level_button()), x, y))
                {
                    /* 换档立刻生效，包括这一局剩下的部分。 */
                    ttt_opponent_set_level(p_opponent, ttt_level_next(p_opponent->level));
                    draw_level_button(p_opponent->level);
                    GAME_LOG("三子棋: 难度 -> %s，目标胜率 %u%%\r\n",
                             ttt_level_label(p_opponent->level),
                             (unsigned) ttt_level_target_win_percent(p_opponent->level));
                    continue;
                }
                /* 点空格才算数；点已经有子的格子直接忽略，不给任何反馈 ——
                 * 报错弹窗对这个年纪没意义，孩子会自己再点一个。 */
                int const hit = cell_at(x, y);
                if ((hit >= 0) && (TTT_EMPTY == board[hit]))
                {
                    spot = hit;
                }
            }
            board[spot] = (uint8_t) TTT_CHILD;
            draw_cell((uint32_t) spot, TTT_CHILD, UI_BG);
        }
        else
        {
            set_status("我想想", UI_ROBOT);
            ctx_sleep(p_ctx, THINK_MS);
            int const spot = ttt_opponent_choose(p_opponent, board, &p_ctx->rng);
            if (spot < 0)
            {
                /* 没地方下了，交给上面的 outcome 收尾。 */
                continue;
            }
            board[spot] = (uint8_t) TTT_ROBOT;
            draw_cell((uint32_t) spot, TTT_ROBOT, UI_BG);
        }
        child_turn = !child_turn;
    }
}

void ttt_play(game_ctx_t * p_ctx)
{
    ttt_opponent_t opponent;
    ttt_opponent_init(&opponent, TTT_EASY);

    ttt_score_t score = {0U, 0U, 0U};
    /* 第一局孩子先手 —— 三子棋先手占便宜，开场就该把便宜给孩子。之后轮流。 */
    bool child_first = true;

    ui_header(g_game_names[0]);

    for (;;)
    {
        /* 整块正文擦一遍再画。横幅横跨整屏，棋盘和侧栏中间那条缝也被它染了色，
         * 只重画这两块会留下一道横杠。一局才擦一次，闪不着。 */
        ui_clear_body();
        draw_panel(score, opponent.level);

        ttt_outcome_t     result = TTT_ONGOING;
        round_end_t const how    = round_play(p_ctx, &opponent, child_first, score, &result);
        if (ROUND_QUIT == how)
        {
            return;
        }
        if (ROUND_RESTART == how)
        {
            continue;
        }

        switch (result)
        {
            case TTT_CHILD_WIN: score.child++; break;
            case TTT_ROBOT_WIN: score.robot++; break;
            default:            score.draw++;  break;
        }
        ttt_opponent_record(&opponent, result);
        GAME_LOG("三子棋: 比分 %u:%u 平 %u，机器人精明程度 %u\r\n",
                 (unsigned) score.child, (unsigned) score.robot, (unsigned) score.draw,
                 (unsigned) opponent.sharp);
        draw_score(score);

        char const * message;
        uint16_t     face;
        if (TTT_CHILD_WIN == result)
        {
            message = "你赢了";
            face    = UI_GOOD;
        }
        else if (TTT_ROBOT_WIN == result)
        {
            message = "我赢了";
            face    = UI_ROBOT;
        }
        else
        {
            message = "平局";
            face    = UI_WARN;
        }
        set_status(message, face);
        /* 只在棋盘那半边报结果：整屏宽的横幅会把右边刚更新的比分盖掉一半，
         * 而"赢了几局"正是孩子这时候最想看的数。 */
        ui_banner_at(0, PANEL_X - 8, message, face, UI_HEADER_INK);

        /* 等孩子看够了点一下。点返回就走，点别处开下一局。 */
        ctx_settle(p_ctx);
        int x = 0;
        int y = 0;
        ctx_tap(p_ctx, &x, &y);
        if (rect_contains(rect_touch_area(ui_back_button()), x, y))
        {
            return;
        }
        child_first = !child_first;
    }
}
