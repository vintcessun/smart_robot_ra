#include "game_prelude.h"

#include "game_puzzle_solver.h"

/* 拼好的样子。 */
static uint8_t const s_solved[PUZZLE_CELLS] = {1U, 2U, 3U, 4U, 5U, 6U, 7U, 8U, 0U};

/* 打乱时随机走多少步。40 步足够把局面推到 20 步开外，又不会久到开局要等。 */
#define SHUFFLE_MOVES (40U)

/* IDA* 的深度上限。3x3 华容道最难的局面是 31 步，32 是留了余量的硬顶。 */
#define MAX_DEPTH (32U)

/* 结点预算。正常局面几万个结点就够了；万一遇上病态情况也不能让界面卡住。 */
#define NODE_BUDGET (400000U)

/* "没有上一格"。用一个不可能的位置号，比 -1 省一次符号转换。 */
#define NO_TILE (0xFFFFFFFFU)

uint32_t puzzle_blank_of(uint8_t const * p_state)
{
    for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
    {
        if (0U == p_state[i])
        {
            return i;
        }
    }
    return 8U;
}

bool puzzle_is_solved(uint8_t const * p_state)
{
    for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
    {
        if (p_state[i] != s_solved[i])
        {
            return false;
        }
    }
    return true;
}

static int sign_of(int value)
{
    if (value > 0)
    {
        return 1;
    }
    return (value < 0) ? -1 : 0;
}

bool puzzle_direction_to_blank(uint8_t const * p_state, uint32_t index, int * p_dx, int * p_dy)
{
    if ((index >= PUZZLE_CELLS) || (0U == p_state[index]))
    {
        return false;
    }
    uint32_t const blank = puzzle_blank_of(p_state);
    int const      bx    = (int) (blank % 3U);
    int const      by    = (int) (blank / 3U);
    int const      x     = (int) (index % 3U);
    int const      y     = (int) (index / 3U);

    if ((x == bx) && (y != by))
    {
        *p_dx = 0;
        *p_dy = sign_of(by - y);
        return true;
    }
    if ((y == by) && (x != bx))
    {
        *p_dx = sign_of(bx - x);
        *p_dy = 0;
        return true;
    }
    return false;
}

uint32_t puzzle_slide_run(uint8_t * p_state, uint32_t index)
{
    int dx = 0;
    int dy = 0;
    if (!puzzle_direction_to_blank(p_state, index, &dx, &dy))
    {
        return 0U;
    }

    int const step  = dx + (dy * 3);
    int const blank = (int) puzzle_blank_of(p_state);
    uint32_t const count = (uint32_t) ((blank - (int) index) / step);

    /* 从贴着空格的那一格开始往外搬，一路把空位让给下一格。 */
    int cursor = blank;
    for (uint32_t k = 0U; k < count; k++)
    {
        int const from = cursor - step;
        p_state[cursor] = p_state[from];
        cursor          = from;
    }
    p_state[index] = 0U;
    return count;
}

uint32_t puzzle_slide_swipe(uint8_t * p_state, uint32_t index, int dx, int dy)
{
    int want_dx = 0;
    int want_dy = 0;
    if (!puzzle_direction_to_blank(p_state, index, &want_dx, &want_dy))
    {
        return 0U;
    }
    if ((want_dx != dx) || (want_dy != dy))
    {
        return 0U;
    }
    return puzzle_slide_run(p_state, index);
}

/* 跟空格相邻的格子。 */
static uint32_t neighbours(uint32_t blank, uint32_t * p_out)
{
    uint32_t count = 0U;
    uint32_t const x = blank % 3U;
    uint32_t const y = blank / 3U;

    if (x > 0U)
    {
        p_out[count] = blank - 1U;
        count++;
    }
    if (x < 2U)
    {
        p_out[count] = blank + 1U;
        count++;
    }
    if (y > 0U)
    {
        p_out[count] = blank - 3U;
        count++;
    }
    if (y < 2U)
    {
        p_out[count] = blank + 3U;
        count++;
    }
    return count;
}

uint32_t puzzle_manhattan(uint8_t const * p_state)
{
    uint32_t total = 0U;
    for (uint32_t position = 0U; position < PUZZLE_CELLS; position++)
    {
        uint8_t const tile = p_state[position];
        if (0U == tile)
        {
            continue;
        }
        uint32_t const goal = (uint32_t) (tile - 1U);
        uint32_t const px   = position % 3U;
        uint32_t const py   = position / 3U;
        uint32_t const gx   = goal % 3U;
        uint32_t const gy   = goal / 3U;
        total += (px > gx) ? (px - gx) : (gx - px);
        total += (py > gy) ? (py - gy) : (gy - py);
    }
    return total;
}

typedef enum e_search_result
{
    SEARCH_FOUND = 0,
    SEARCH_BOUND,
    SEARCH_EXHAUSTED,
} search_result_t;

#define BOUND_DEAD (0xFFFFFFFFU)

static search_result_t search(uint8_t *  p_state,
                              uint32_t   blank,
                              uint32_t   g,
                              uint32_t   bound,
                              uint32_t   came_from,
                              uint32_t * p_budget,
                              uint32_t * p_path,
                              uint32_t * p_next_bound)
{
    uint32_t const f = g + puzzle_manhattan(p_state);
    if (f > bound)
    {
        *p_next_bound = f;
        return SEARCH_BOUND;
    }
    if (puzzle_is_solved(p_state))
    {
        return SEARCH_FOUND;
    }
    if (g >= MAX_DEPTH)
    {
        *p_next_bound = BOUND_DEAD;
        return SEARCH_BOUND;
    }
    if (0U == *p_budget)
    {
        return SEARCH_EXHAUSTED;
    }
    (*p_budget)--;

    uint32_t next_bound = BOUND_DEAD;
    uint32_t moves[4];
    uint32_t const count = neighbours(blank, moves);
    for (uint32_t k = 0U; k < count; k++)
    {
        uint32_t const tile = moves[k];
        /* 不走回头路。华容道每一步都可逆，不挡的话搜索树会翻倍。 */
        if (tile == came_from)
        {
            continue;
        }
        uint8_t const swap = p_state[blank];
        p_state[blank] = p_state[tile];
        p_state[tile]  = swap;
        p_path[g]      = tile;

        uint32_t              child_bound = BOUND_DEAD;
        search_result_t const result      = search(p_state, tile, g + 1U, bound, blank,
                                                   p_budget, p_path, &child_bound);

        uint8_t const back = p_state[blank];
        p_state[blank] = p_state[tile];
        p_state[tile]  = back;

        if (SEARCH_FOUND == result)
        {
            return SEARCH_FOUND;
        }
        if (SEARCH_EXHAUSTED == result)
        {
            return SEARCH_EXHAUSTED;
        }
        if (child_bound < next_bound)
        {
            next_bound = child_bound;
        }
    }
    *p_next_bound = next_bound;
    return SEARCH_BOUND;
}

bool puzzle_hint(uint8_t const * p_state,
                 uint32_t *      p_tile,
                 uint32_t *      p_remaining,
                 bool *          p_has_remaining)
{
    if (puzzle_is_solved(p_state))
    {
        return false;
    }

    uint32_t const blank = puzzle_blank_of(p_state);
    uint8_t        work[PUZZLE_CELLS];
    for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
    {
        work[i] = p_state[i];
    }

    uint32_t path[MAX_DEPTH] = {0U};
    uint32_t bound           = puzzle_manhattan(p_state);

    for (;;)
    {
        uint32_t        budget     = NODE_BUDGET;
        uint32_t        next_bound = BOUND_DEAD;
        search_result_t result     = search(work, blank, 0U, bound, NO_TILE,
                                            &budget, path, &next_bound);
        if (SEARCH_FOUND == result)
        {
            *p_tile          = path[0];
            *p_remaining     = bound;
            *p_has_remaining = true;
            return true;
        }
        if ((SEARCH_BOUND == result) && (BOUND_DEAD != next_bound) && (next_bound <= MAX_DEPTH))
        {
            bound = next_bound;
            continue;
        }
        /* 走死了、太深了，或者结点超预算。 */
        break;
    }

    /* 兜底：贪心。一定能给出一步，只是不保证最优。 */
    uint32_t moves[4];
    uint32_t const count      = neighbours(blank, moves);
    uint32_t       best       = NO_TILE;
    uint32_t       best_score = 0xFFFFFFFFU;
    for (uint32_t k = 0U; k < count; k++)
    {
        uint8_t trial[PUZZLE_CELLS];
        for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
        {
            trial[i] = p_state[i];
        }
        uint8_t const swap = trial[blank];
        trial[blank]     = trial[moves[k]];
        trial[moves[k]]  = swap;

        uint32_t const score = puzzle_manhattan(trial);
        if (score < best_score)
        {
            best_score = score;
            best       = moves[k];
        }
    }
    if (NO_TILE == best)
    {
        return false;
    }
    *p_tile          = best;
    *p_remaining     = 0U;
    *p_has_remaining = false;
    return true;
}

void puzzle_shuffled(uint8_t * p_state, rng_t * p_rng)
{
    for (;;)
    {
        for (uint32_t i = 0U; i < PUZZLE_CELLS; i++)
        {
            p_state[i] = s_solved[i];
        }

        uint32_t came_from = NO_TILE;
        for (uint32_t step = 0U; step < SHUFFLE_MOVES; step++)
        {
            uint32_t const blank = puzzle_blank_of(p_state);
            uint32_t       moves[4];
            uint32_t const count = neighbours(blank, moves);

            /* 不走回头路，否则容易在原地来回晃，白打乱。 */
            uint32_t choices[4];
            uint32_t choice_count = 0U;
            for (uint32_t k = 0U; k < count; k++)
            {
                if (moves[k] != came_from)
                {
                    choices[choice_count] = moves[k];
                    choice_count++;
                }
            }
            if (0U == choice_count)
            {
                continue;
            }
            uint32_t const tile = choices[rng_below(p_rng, choice_count)];
            uint8_t const  swap = p_state[blank];
            p_state[blank] = p_state[tile];
            p_state[tile]  = swap;
            came_from      = blank;
        }

        /* 极小概率正好又走回了原点，那就重打一次。写成循环不是递归，免得留一条
         * 理论上无界的递归。 */
        if (!puzzle_is_solved(p_state))
        {
            return;
        }
    }
}
