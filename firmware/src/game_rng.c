#include "game_prelude.h"

#include "game_rng.h"

void rng_seed(rng_t * p_rng, uint64_t seed)
{
    /* 常数取自 SplitMix64 的黄金比例增量，没有特别含义，只要不是 0。 */
    p_rng->state = (0U == seed) ? 0x9E3779B97F4A7C15ULL : seed;
}

uint64_t rng_next_u64(rng_t * p_rng)
{
    /* xorshift64*：三次移位异或加一次乘法，状态就一个 u64。统计质量远远超过游戏
     * 需要的水平（BigCrush 里只有少数几项不过，跟发牌洗牌毫无关系）。 */
    uint64_t x = p_rng->state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    p_rng->state = x;
    return x * 0x2545F4914F6CDD1DULL;
}

uint32_t rng_next_u32(rng_t * p_rng)
{
    /* 高 32 位比低位质量好，xorshift 的低位相关性更强。 */
    return (uint32_t) (rng_next_u64(p_rng) >> 32);
}

uint32_t rng_below(rng_t * p_rng, uint32_t n)
{
    if (0U == n)
    {
        return 0U;
    }
    return (uint32_t) (((uint64_t) rng_next_u32(p_rng) * (uint64_t) n) >> 32);
}

bool rng_chance(rng_t * p_rng, uint32_t percent)
{
    return percent > rng_below(p_rng, 100U);
}

void rng_shuffle_u8(rng_t * p_rng, uint8_t * p_items, uint32_t count)
{
    for (uint32_t i = count; i > 1U; i--)
    {
        uint32_t const j    = rng_below(p_rng, i);
        uint8_t const  swap = p_items[i - 1U];
        p_items[i - 1U] = p_items[j];
        p_items[j]      = swap;
    }
}
