/* 界面里那些**不看屏幕也能验的**东西，在电脑上跑。
 *
 * 跟 sim_screens.c 分工：那边出图给人看版面，这边跑断言查逻辑。两边编的是
 * firmware/src/ 下同一份 .c，不是抄一份到 PC 上 —— 抄一份的测试只能证明抄的那
 * 份是对的。
 *
 * 查五样：
 *   1. 触摸事件层的三条坑（一次按下报几十遍 / GT911 会漏报 / 抬起坐标会飘）
 *   2. 三子棋的胜率真的落在设定值上（蒙特卡洛，几千局）
 *   3. 华容道打乱出来的局面一定有解，而且"提示"给的是**最优**步
 *   4. 打地鼠的节奏单调收紧且有下限
 *   5. UTF-8 解码和文字排版的宽度计算
 */
#include "game_input.h"
#include "game_port.h"
#include "games.h"
#include "game_puzzle_solver.h"
#include "game_rng.h"
#include "game_text.h"
#include "game_ttt_ai.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int s_failures;
static int s_checks;

static void check(bool ok, char const * what)
{
    s_checks++;
    if (!ok)
    {
        (void) printf("  [X] %s\n", what);
        s_failures++;
    }
}

static void section(char const * title)
{
    (void) printf("%s\n", title);
}

/* ---- 1. 触摸事件层 ----------------------------------------------------- */

static void feed_point(input_t * p_input, int x, int y, input_event_t * p_event, int * p_x, int * p_y)
{
    game_touch_t data;
    memset(&data, 0, sizeof(data));
    data.x[0]    = (uint16_t) x;
    data.y[0]    = (uint16_t) y;
    data.count   = 1U;
    data.pressed = true;
    *p_event     = input_feed(p_input, &data, p_x, p_y);
}

static void feed_empty(input_t * p_input, input_event_t * p_event, int * p_x, int * p_y)
{
    game_touch_t data;
    memset(&data, 0, sizeof(data));
    *p_event = input_feed(p_input, &data, p_x, p_y);
}

static void test_input(void)
{
    section("触摸事件层");

    input_t       input;
    input_event_t event;
    int           x = 0;
    int           y = 0;

    /* 一次按下只报一个 PRESS，哪怕读到 50 次。 */
    input_reset(&input);
    feed_point(&input, 100, 100, &event, &x, &y);
    check(INPUT_PRESS == event, "第一次读到手指报 PRESS");
    int extra_press = 0;
    for (int i = 0; i < 50; i++)
    {
        feed_point(&input, 100, 100, &event, &x, &y);
        if (INPUT_PRESS == event)
        {
            extra_press++;
        }
    }
    check(0 == extra_press, "按住不动不会再报 PRESS");

    /* GT911 偶尔漏报一次：不能当成抬起。 */
    feed_empty(&input, &event, &x, &y);
    check(INPUT_NONE == event, "漏报一次不算抬起");
    feed_empty(&input, &event, &x, &y);
    check(INPUT_NONE == event, "漏报两次还是不算");
    feed_point(&input, 100, 100, &event, &x, &y);
    check(INPUT_NONE == event, "手指回来了也不该重新报 PRESS");

    /* 连着 INPUT_RELEASE_READS 次空读才算真抬起。 */
    for (uint32_t i = 1U; i < INPUT_RELEASE_READS; i++)
    {
        feed_empty(&input, &event, &x, &y);
        check(INPUT_NONE == event, "没到容错次数不报抬起");
    }
    feed_empty(&input, &event, &x, &y);
    check(INPUT_RELEASE == event, "第 3 次空读报 RELEASE");

    /* 抬起报的是最后一次**读到手指**的坐标。 */
    input_reset(&input);
    feed_point(&input, 100, 100, &event, &x, &y);
    feed_point(&input, 140, 100, &event, &x, &y);
    check(INPUT_DRAG == event, "走够 SLOP 报 DRAG");
    for (uint32_t i = 0U; i < INPUT_RELEASE_READS; i++)
    {
        feed_empty(&input, &event, &x, &y);
    }
    check((INPUT_RELEASE == event) && (140 == x) && (100 == y), "抬起坐标是最后一次稳定读数");

    /* 抖动小于 SLOP 不该报 DRAG。 */
    input_reset(&input);
    feed_point(&input, 200, 200, &event, &x, &y);
    int drags = 0;
    for (int i = 0; i < 20; i++)
    {
        feed_point(&input, 200 + (i % 2), 200, &event, &x, &y);
        if (INPUT_DRAG == event)
        {
            drags++;
        }
    }
    check(0 == drags, "1 像素的抖动不产生 DRAG");

    /* input_reset 之后压着的手指不会点出一下。 */
    input_reset(&input);
    feed_empty(&input, &event, &x, &y);
    check(INPUT_NONE == event, "reset 之后不报残留的抬起");
}

/* ---- 2. 三子棋胜率 ----------------------------------------------------- */

/* 让"模型孩子"和机器人对打 games 局，返回孩子赢了多少局。
 * warmup 局不计入 —— 动态难度要几局才收敛，把收敛过程算进去会低估稳态胜率。 */
static uint32_t play_series(ttt_level_t level, uint32_t warmup, uint32_t games, uint64_t seed)
{
    rng_t rng;
    rng_seed(&rng, seed);

    ttt_opponent_t opponent;
    ttt_opponent_init(&opponent, level);

    uint32_t wins        = 0U;
    bool     child_first = true;

    for (uint32_t game = 0U; game < (warmup + games); game++)
    {
        uint8_t board[TTT_CELLS] = {0U};
        bool    child_turn       = child_first;

        for (;;)
        {
            ttt_outcome_t const outcome = ttt_outcome(board);
            if (TTT_ONGOING != outcome)
            {
                if ((game >= warmup) && (TTT_CHILD_WIN == outcome))
                {
                    wins++;
                }
                ttt_opponent_record(&opponent, outcome);
                break;
            }
            int const spot = child_turn ? ttt_model_child_move(board, &rng)
                                        : ttt_opponent_choose(&opponent, board, &rng);
            if (spot < 0)
            {
                break;
            }
            board[spot] = (uint8_t) (child_turn ? TTT_CHILD : TTT_ROBOT);
            child_turn  = !child_turn;
        }
        child_first = !child_first;
    }
    return wins;
}

static void test_tictactoe(void)
{
    section("三子棋");

    /* 棋理先过一遍，胜率才有意义。 */
    uint8_t const row[TTT_CELLS] = {1U, 1U, 1U, 0U, 2U, 2U, 0U, 0U, 0U};
    check(TTT_CHILD == ttt_winner(row), "一横成三判得出来");
    uint8_t line[3];
    check(ttt_winning_line(row, line) && (0U == line[0]) && (2U == line[2]), "赢的那条线报得对");

    uint8_t const draw[TTT_CELLS] = {1U, 2U, 1U, 1U, 2U, 2U, 2U, 1U, 1U};
    check(TTT_DRAW == ttt_outcome(draw), "满盘无三判平局");

    uint8_t const nearly[TTT_CELLS] = {1U, 1U, 0U, 0U, 2U, 0U, 0U, 0U, 0U};
    check(2 == ttt_immediate_win(nearly, TTT_CHILD), "找得到一步就赢的那格");

    /* 满分机器人（sharp=100）永远不该输。 */
    {
        rng_t rng;
        rng_seed(&rng, 20260820ULL);
        ttt_opponent_t perfect;
        ttt_opponent_init(&perfect, TTT_HARD);
        perfect.sharp = 100U;

        uint32_t losses = 0U;
        for (uint32_t game = 0U; game < 300U; game++)
        {
            uint8_t board[TTT_CELLS] = {0U};
            bool    child_turn       = (0U == (game % 2U));
            for (;;)
            {
                ttt_outcome_t const outcome = ttt_outcome(board);
                if (TTT_ONGOING != outcome)
                {
                    if (TTT_CHILD_WIN == outcome)
                    {
                        losses++;
                    }
                    break;
                }
                int const spot = child_turn ? ttt_model_child_move(board, &rng)
                                            : ttt_opponent_choose(&perfect, board, &rng);
                if (spot < 0)
                {
                    break;
                }
                board[spot] = (uint8_t) (child_turn ? TTT_CHILD : TTT_ROBOT);
                child_turn  = !child_turn;
            }
        }
        check(0U == losses, "满分棋的机器人一局都不输");
    }

    /* 三档的稳态胜率应该各自贴着设定值。带宽给 ±8 个百分点：积分控制器的稳态是
     * 精确的，波动来自有限样本（2000 局的标准差约 1 个百分点）。 */
    ttt_level_t const levels[3] = {TTT_EASY, TTT_NORMAL, TTT_HARD};
    for (uint32_t i = 0U; i < 3U; i++)
    {
        uint32_t const games  = 2000U;
        uint32_t const wins   = play_series(levels[i], 300U, games, 0xC0FFEEULL + i);
        uint32_t const actual = (wins * 100U) / games;
        uint32_t const target = ttt_level_target_win_percent(levels[i]);
        uint32_t const spread = (actual > target) ? (actual - target) : (target - actual);
        (void) printf("  %s：目标 %u%%，实测 %u%%\n", ttt_level_label(levels[i]),
                      (unsigned) target, (unsigned) actual);
        check(spread <= 8U, "胜率落在设定值附近");
    }
}

/* ---- 3. 华容道 --------------------------------------------------------- */

static void test_puzzle(void)
{
    section("华容道");

    rng_t rng;
    rng_seed(&rng, 0x5EED1234ULL);

    uint32_t worst = 0U;
    for (uint32_t trial = 0U; trial < 60U; trial++)
    {
        uint8_t state[PUZZLE_CELLS];
        puzzle_shuffled(state, &rng);
        check(!puzzle_is_solved(state), "打乱之后不是已解状态");

        /* 一直照提示走：每一步剩余步数必须正好减一，最后必须真的拼好。
         * 这同时证明了三件事 —— 局面有解、提示是合法走法、报的步数是最优。 */
        uint32_t tile          = 0U;
        uint32_t remaining     = 0U;
        bool     has_remaining = false;
        if (!puzzle_hint(state, &tile, &remaining, &has_remaining))
        {
            check(false, "打乱出来的局面应该给得出提示");
            continue;
        }
        check(has_remaining, "提示带着保真的步数");
        if (remaining > worst)
        {
            worst = remaining;
        }

        uint32_t expect = remaining;
        uint32_t steps  = 0U;
        bool     ok     = true;
        while (!puzzle_is_solved(state) && (steps < 64U))
        {
            uint32_t next_tile = 0U;
            uint32_t next_left = 0U;
            bool     next_has  = false;
            if (!puzzle_hint(state, &next_tile, &next_left, &next_has) || !next_has)
            {
                ok = false;
                break;
            }
            if (next_left != expect)
            {
                ok = false;
                break;
            }
            uint32_t const moved = puzzle_slide_run(state, next_tile);
            if (1U != moved)
            {
                ok = false;
                break;
            }
            expect--;
            steps++;
        }
        check(ok && puzzle_is_solved(state) && (0U == expect), "照提示走一定能拼好，步数分毫不差");
    }
    (void) printf("  最难的一局要 %u 步\n", (unsigned) worst);

    /* 整排推动：点空格同一行、隔着一格的那个，两格一起走。 */
    {
        uint8_t state[PUZZLE_CELLS] = {1U, 2U, 3U, 4U, 5U, 6U, 0U, 7U, 8U};
        check(2U == puzzle_slide_run(state, 8U), "整排推动一次挪两格");
        check((7U == state[6]) && (8U == state[7]) && (0U == state[8]), "推完的排列对");
    }

    /* 滑动方向对不上就不动。 */
    {
        uint8_t state[PUZZLE_CELLS] = {1U, 2U, 3U, 4U, 5U, 6U, 7U, 8U, 0U};
        check(0U == puzzle_slide_swipe(state, 7U, 0, 1), "往反方向滑不动");
        check(1U == puzzle_slide_swipe(state, 7U, 1, 0), "往空格方向滑动得了");
    }
}

/* ---- 4. 打地鼠节奏 ----------------------------------------------------- */

static void test_whack_pace(void)
{
    section("打地鼠节奏");

    uint32_t last_interval = 0xFFFFFFFFU;
    uint32_t last_dwell    = 0xFFFFFFFFU;
    bool     monotonic     = true;

    for (uint32_t score = 0U; score <= 60U; score++)
    {
        uint32_t interval;
        uint32_t dwell;
        whack_pace(score, &interval, &dwell);
        if ((interval > last_interval) || (dwell > last_dwell))
        {
            monotonic = false;
        }
        last_interval = interval;
        last_dwell    = dwell;
    }
    check(monotonic, "得分越高节奏只会更紧，不会松回去");

    uint32_t interval;
    uint32_t dwell;
    whack_pace(1000U, &interval, &dwell);
    check(interval >= 400U, "出现间隔有下限，不会变成闪光灯");
    check(dwell >= 600U, "停留时间有下限，还来得及戳");

    whack_pace(0U, &interval, &dwell);
    check((900U == interval) && (1500U == dwell), "开局的节奏是给新手的");
}

/* ---- 5. 文字 ----------------------------------------------------------- */

static void test_text(void)
{
    section("文字");

    /* UTF-8 解码。 */
    {
        char const * p  = "A中";
        uint32_t     c1 = text_utf8_next(&p);
        uint32_t     c2 = text_utf8_next(&p);
        uint32_t     c3 = text_utf8_next(&p);
        check(0x41U == c1, "ASCII 解得对");
        check(0x4E2DU == c2, "汉字解得对");
        check(0U == c3, "到头返回 0");
    }

    /* 坏字节要前进，不能原地打转 —— 卡住的话绘制循环就死了。 */
    {
        char const   bad[] = {(char) 0xFF, 'A', '\0'};
        char const * p     = bad;
        uint32_t     c1    = text_utf8_next(&p);
        uint32_t     c2    = text_utf8_next(&p);
        check(0xFFFDU == c1, "非法字节报替换字符");
        check(0x41U == c2, "非法字节之后接着解下一个");
    }

    /* 半角 8 全角 16，放大按倍数。 */
    check(8U == text_char_width('A'), "ASCII 是半角");
    check(16U == text_char_width(0x4E2DU), "汉字是全角");
    check(text_width("AB", 1U) == 16U, "两个半角 16 像素");
    check(text_width("中文", 1U) == 32U, "两个全角 32 像素");
    check(text_width("中A", 2U) == 48U, "放大 2 倍宽度翻倍");
    check(16U == text_height(1U), "一行 16 像素高");

    /* 界面上真的会画到的字必须有字模 —— 缺一个就是屏幕上一个白窟窿。
     * 全量扫描在 tools/run_ui_sim.py 里（它直接读 .c 源码），这里只兜底查几个。 */
    check(text_has_glyph((uint32_t) '0'), "数字有字模");
    check(text_has_glyph(0x8FD4U), "「返」有字模");
    check(text_has_glyph(0x56DEU), "「回」有字模");
    check(!text_has_glyph(0x9F99U), "没收录的字如实报缺（不假装有）");

    /* 数字格式化。 */
    {
        digits_t d;
        check(0 == strcmp(digits_str(&d, 0U), "0"), "0 写成 0");
        check(0 == strcmp(digits_str(&d, 4294967295U), "4294967295"), "u32 上限写得下");
        check(0 == strcmp(digits_padded(&d, 7U, 2U), " 7"), "补空格右对齐");
        check(0 == strcmp(digits_padded(&d, 123U, 2U), "123"), "超过宽度不截断");
    }
}

int main(void)
{
    (void) printf("== 界面逻辑测试 ==\n");
    test_input();
    test_text();
    test_whack_pace();
    test_puzzle();
    test_tictactoe();

    (void) printf("\n%d 条断言，%d 条没过\n", s_checks, s_failures);
    return (0 == s_failures) ? EXIT_SUCCESS : EXIT_FAILURE;
}
