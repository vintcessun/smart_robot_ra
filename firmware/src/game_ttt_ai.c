#include "game_prelude.h"

#include "game_ttt_ai.h"

/* 八条成三线：三横、三竖、两斜。 */
static uint8_t const s_lines[8][3] = {
    {0U, 1U, 2U}, {3U, 4U, 5U}, {6U, 7U, 8U},
    {0U, 3U, 6U}, {1U, 4U, 7U}, {2U, 5U, 8U},
    {0U, 4U, 8U}, {2U, 4U, 6U},
};

static ttt_cell_t other(ttt_cell_t who)
{
    switch (who)
    {
        case TTT_CHILD: return TTT_ROBOT;
        case TTT_ROBOT: return TTT_CHILD;
        default:        return TTT_EMPTY;
    }
}

bool ttt_winning_line(uint8_t const * p_board, uint8_t * p_line3)
{
    for (uint32_t i = 0U; i < 8U; i++)
    {
        uint8_t const first = p_board[s_lines[i][0]];
        if ((TTT_EMPTY != first) &&
            (p_board[s_lines[i][1]] == first) &&
            (p_board[s_lines[i][2]] == first))
        {
            if (0 != p_line3)
            {
                p_line3[0] = s_lines[i][0];
                p_line3[1] = s_lines[i][1];
                p_line3[2] = s_lines[i][2];
            }
            return true;
        }
    }
    return false;
}

ttt_cell_t ttt_winner(uint8_t const * p_board)
{
    uint8_t line[3];
    if (ttt_winning_line(p_board, line))
    {
        return (ttt_cell_t) p_board[line[0]];
    }
    return TTT_EMPTY;
}

bool ttt_is_full(uint8_t const * p_board)
{
    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        if (TTT_EMPTY == p_board[i])
        {
            return false;
        }
    }
    return true;
}

ttt_outcome_t ttt_outcome(uint8_t const * p_board)
{
    switch (ttt_winner(p_board))
    {
        case TTT_CHILD: return TTT_CHILD_WIN;
        case TTT_ROBOT: return TTT_ROBOT_WIN;
        default:        break;
    }
    return ttt_is_full(p_board) ? TTT_DRAW : TTT_ONGOING;
}

int ttt_immediate_win(uint8_t const * p_board, ttt_cell_t who)
{
    uint8_t trial[TTT_CELLS];
    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        if (TTT_EMPTY != p_board[i])
        {
            continue;
        }
        for (uint32_t k = 0U; k < TTT_CELLS; k++)
        {
            trial[k] = p_board[k];
        }
        trial[i] = (uint8_t) who;
        if (ttt_winner(trial) == who)
        {
            return (int) i;
        }
    }
    return -1;
}

/* alpha-beta 搜索，返回站在 me 角度的分数。
 *
 * depth 进分数里（赢得越快分越高、输得越晚扣得越少），这样机器人认真起来的时候
 * 会**一步把棋收掉**而不是拖着，也不会明明能赢却先去补一个没用的防守。
 *
 * 加 alpha-beta 不是为了跑分：空盘全搜是 55 万个结点，剪枝之后两万出头。孩子落
 * 子之后机器人要是要顿半秒才应，会以为屏幕卡了。 */
static int8_t search(uint8_t * p_board, ttt_cell_t turn, ttt_cell_t me,
                     int8_t depth, int8_t alpha, int8_t beta)
{
    ttt_cell_t const won = ttt_winner(p_board);
    if (TTT_EMPTY != won)
    {
        return (won == me) ? (int8_t) (10 - depth) : (int8_t) (depth - 10);
    }
    if (ttt_is_full(p_board))
    {
        return 0;
    }

    bool const maximising = (turn == me);
    int8_t     best       = maximising ? (int8_t) -127 : (int8_t) 127;

    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        if (TTT_EMPTY != p_board[i])
        {
            continue;
        }
        p_board[i] = (uint8_t) turn;
        int8_t const value = search(p_board, other(turn), me, (int8_t) (depth + 1), alpha, beta);
        p_board[i] = (uint8_t) TTT_EMPTY;

        if (maximising)
        {
            if (value > best)
            {
                best = value;
            }
            if (best > alpha)
            {
                alpha = best;
            }
        }
        else
        {
            if (value < best)
            {
                best = value;
            }
            if (best < beta)
            {
                beta = best;
            }
        }
        if (beta <= alpha)
        {
            break;
        }
    }
    return best;
}

void ttt_score_moves(uint8_t const * p_board, ttt_cell_t me, int8_t * p_scores, bool * p_has)
{
    uint8_t work[TTT_CELLS];
    for (uint32_t k = 0U; k < TTT_CELLS; k++)
    {
        work[k] = p_board[k];
    }

    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        p_scores[i] = 0;
        p_has[i]    = false;
        if (TTT_EMPTY != p_board[i])
        {
            continue;
        }
        work[i]     = (uint8_t) me;
        p_scores[i] = search(work, other(me), me, 1, (int8_t) -126, (int8_t) 126);
        p_has[i]    = true;
        work[i]     = (uint8_t) TTT_EMPTY;
    }
}

char const * ttt_level_label(ttt_level_t level)
{
    switch (level)
    {
        case TTT_EASY:   return "简单";
        case TTT_NORMAL: return "普通";
        default:         return "挑战";
    }
}

uint8_t ttt_level_target_win_percent(ttt_level_t level)
{
    switch (level)
    {
        case TTT_EASY:   return 85U;
        case TTT_NORMAL: return 62U;
        default:         return 40U;
    }
}

/* 精明程度的安全区间。控制器正常工作时根本碰不到，它挡的是异常情况：孩子强到
 * 模型之外时不至于把"简单"顶成满分棋。
 *
 * 挑战档不给到 100：满分的机器人**一局都不会输**，那一档就变成了"最多平局"，
 * 对小孩来说是个死胡同。 */
static void level_band(ttt_level_t level, uint8_t * p_low, uint8_t * p_high)
{
    switch (level)
    {
        case TTT_EASY:   *p_low = 0U;  *p_high = 60U; break;
        case TTT_NORMAL: *p_low = 10U; *p_high = 90U; break;
        default:         *p_low = 25U; *p_high = 96U; break;
    }
}

/* 刚进这一档时的精明程度。
 *
 * 这三个数是**量出来的**，不是猜的：扫过整条"精明程度 -> 胜率"曲线，取的是最接
 * 近本档目标胜率的那个点。控制器从这里起步，孩子只玩五局也基本就在目标上了，
 * 而不是拿前十局去收敛。 */
static uint8_t level_start(ttt_level_t level)
{
    switch (level)
    {
        case TTT_EASY:   return 32U;
        case TTT_NORMAL: return 58U;
        default:         return 78U;
    }
}

ttt_level_t ttt_level_next(ttt_level_t level)
{
    switch (level)
    {
        case TTT_EASY:   return TTT_NORMAL;
        case TTT_NORMAL: return TTT_HARD;
        default:         return TTT_EASY;
    }
}

void ttt_opponent_init(ttt_opponent_t * p_opponent, ttt_level_t level)
{
    p_opponent->level  = level;
    p_opponent->sharp  = level_start(level);
    p_opponent->credit = 0;
}

void ttt_opponent_set_level(ttt_opponent_t * p_opponent, ttt_level_t level)
{
    ttt_opponent_init(p_opponent, level);
}

int ttt_opponent_choose(ttt_opponent_t const * p_opponent, uint8_t const * p_board, rng_t * p_rng)
{
    if (TTT_ONGOING != ttt_outcome(p_board))
    {
        return -1;
    }

    int8_t scores[TTT_CELLS];
    bool   has[TTT_CELLS];
    ttt_score_moves(p_board, TTT_ROBOT, scores, has);

    uint8_t  empties[TTT_CELLS];
    uint32_t count = 0U;
    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        if (has[i])
        {
            empties[count] = (uint8_t) i;
            count++;
        }
    }
    if (0U == count)
    {
        return -1;
    }

    /* 先洗牌再挑，于是同分的走法是**随机**取一个而不是永远取编号最小的那个。
     * 不洗的话机器人每局开局都下同一格，孩子两局就背下来了。 */
    rng_shuffle_u8(p_rng, empties, count);

    int8_t best = scores[empties[0]];
    for (uint32_t k = 1U; k < count; k++)
    {
        if (scores[empties[k]] > best)
        {
            best = scores[empties[k]];
        }
    }

    if (rng_chance(p_rng, p_opponent->sharp))
    {
        /* 认真走：最优档里随便一个（已经洗过牌，取第一个就是随机取）。 */
        for (uint32_t k = 0U; k < count; k++)
        {
            if (scores[empties[k]] == best)
            {
                return (int) empties[k];
            }
        }
    }

    /* 放水：从**次优及以下**里挑。全场同分（比如空盘，处处是和棋）时这里挑不出
     * 东西，那就还是走最优档 —— 反正那时候两者是一回事。 */
    for (uint32_t k = 0U; k < count; k++)
    {
        if (scores[empties[k]] != best)
        {
            return (int) empties[k];
        }
    }
    for (uint32_t k = 0U; k < count; k++)
    {
        if (scores[empties[k]] == best)
        {
            return (int) empties[k];
        }
    }
    return -1;
}

void ttt_opponent_record(ttt_opponent_t * p_opponent, ttt_outcome_t outcome)
{
    int16_t const target = (int16_t) ttt_level_target_win_percent(p_opponent->level);

    /* 平局也算"孩子没赢"。对小孩来说平局不是好结果，不该让机器人靠一直逼平赖
     * 在高难度上。 */
    p_opponent->credit = (int16_t) (p_opponent->credit +
                                    ((TTT_CHILD_WIN == outcome) ? (int16_t) (100 - target)
                                                                : (int16_t) -target));

    uint8_t low  = 0U;
    uint8_t high = 100U;
    level_band(p_opponent->level, &low, &high);

    /* 抗积分饱和：精明程度已经顶到边界时把账清零，不再攒。不然孩子连赢二十局之
     * 后 credit 攒下一大笔，等他终于输一局，机器人还得吃掉那笔存货才肯变简单
     * —— 表现就是"越求饶越不放水"。 */
    while (p_opponent->credit >= 100)
    {
        p_opponent->credit = (int16_t) (p_opponent->credit - 100);
        if (p_opponent->sharp >= high)
        {
            p_opponent->credit = 0;
            break;
        }
        p_opponent->sharp++;
    }
    while (p_opponent->credit <= -100)
    {
        p_opponent->credit = (int16_t) (p_opponent->credit + 100);
        if (p_opponent->sharp <= low)
        {
            p_opponent->credit = 0;
            break;
        }
        p_opponent->sharp--;
    }
    if (p_opponent->sharp < low)
    {
        p_opponent->sharp = low;
    }
    if (p_opponent->sharp > high)
    {
        p_opponent->sharp = high;
    }
}

int ttt_model_child_move(uint8_t const * p_board, rng_t * p_rng)
{
    if (TTT_ONGOING != ttt_outcome(p_board))
    {
        return -1;
    }

    int const win = ttt_immediate_win(p_board, TTT_CHILD);
    if (win >= 0)
    {
        return win;
    }

    int const block = ttt_immediate_win(p_board, TTT_ROBOT);
    if ((block >= 0) && rng_chance(p_rng, 70U))
    {
        return block;
    }

    uint8_t  empties[TTT_CELLS];
    uint32_t count = 0U;
    for (uint32_t i = 0U; i < TTT_CELLS; i++)
    {
        if (TTT_EMPTY == p_board[i])
        {
            empties[count] = (uint8_t) i;
            count++;
        }
    }
    if (0U == count)
    {
        return -1;
    }
    rng_shuffle_u8(p_rng, empties, count);

    if (rng_chance(p_rng, 70U))
    {
        static uint8_t const preferred[5] = {4U, 0U, 2U, 6U, 8U};
        for (uint32_t k = 0U; k < 5U; k++)
        {
            if (TTT_EMPTY == p_board[preferred[k]])
            {
                return (int) preferred[k];
            }
        }
    }
    return (int) empties[0];
}
