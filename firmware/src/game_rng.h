/* 一个够用的伪随机数发生器。
 *
 * 为什么不直接摸硬件 RNG：硬件 RNG **不可复现**。游戏逻辑（发牌、洗牌、机器人
 * 故意走错）全要进 PC 端的 tests 做蒙特卡洛统计，那些测试必须是同一个种子跑出
 * 同一个结果，否则一条"胜率落在 55%~75%"的断言今天绿明天红，就没人信了。
 *
 * 所以：板子开机时取**一个** 64 位种子（DWT 周期计数 + 开机毫秒），之后全靠这
 * 里的 xorshift64* 往下滚。测试里换成固定种子。
 */
#ifndef GAME_RNG_H
#define GAME_RNG_H

#include <stdbool.h>
#include <stdint.h>

typedef struct st_rng
{
    uint64_t state;
} rng_t;

/* 种子为 0 会让 xorshift 永远卡在 0，所以那时候换成一个非零常数。 */
void rng_seed(rng_t * p_rng, uint64_t seed);

uint64_t rng_next_u64(rng_t * p_rng);
uint32_t rng_next_u32(rng_t * p_rng);

/* 0..n-1 里均匀取一个。n == 0 时返回 0。
 *
 * 用的是 Lemire 的乘法取高位，不是 % n：取模在 n 不是 2 的幂时会偏向小的那几
 * 个值。这里的偏差是 2^-32 量级，对发牌来说等于没有。 */
uint32_t rng_below(rng_t * p_rng, uint32_t n);

/* percent% 的概率为真。percent >= 100 恒真，0 恒假。 */
bool rng_chance(rng_t * p_rng, uint32_t percent);

/* 原地洗牌（Fisher-Yates），每种排列等概率。元素是 uint8_t 的定长数组。 */
void rng_shuffle_u8(rng_t * p_rng, uint8_t * p_items, uint32_t count);

#endif /* GAME_RNG_H */
