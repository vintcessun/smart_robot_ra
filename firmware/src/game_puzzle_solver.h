/* 华容道的棋理和解算器。纯逻辑，不碰屏幕。
 *
 * 跟 game_ttt_ai.h 一样，除了随机数一个依赖都不引，所以能被 PC 端的测试直接编
 * 进去 —— "提示给的是不是最优解"这种断言，在电脑上跑一遍比烧到板子上看快得多。
 *
 * # 提示按钮是个真解算器
 *
 * 卡住是这个游戏对小孩最大的劝退点，所以"提示"必须给**最优**的下一步，不能糊
 * 弄。用的是 IDA*（迭代加深 A*）配曼哈顿距离启发。
 *
 * 为什么不是 BFS：3x3 华容道有 181440 个可达状态，BFS 要把见过的状态全存下来，
 * 一个状态一字节也要 177 KB。IDA* 的内存开销只有递归深度那么深（最难的局面 31
 * 步），几百字节的栈，代价是重复展开结点，而这个规模下重复展开也就几万个结点、
 * 几毫秒。
 *
 * 曼哈顿距离是可采纳启发（每一步最多让它减 1），所以 IDA* 找到的第一个解就是最
 * 优解 —— "最少还要 N 步"那个数字是真的，不是估的。
 */
#ifndef GAME_PUZZLE_SOLVER_H
#define GAME_PUZZLE_SOLVER_H

#include <stdbool.h>
#include <stdint.h>

#include "game_rng.h"

/* 局面：下标是位置，值是这一格的数字，0 是空格。 */
#define PUZZLE_CELLS (9)

/* 空格在哪一格。 */
uint32_t puzzle_blank_of(uint8_t const * p_state);

bool puzzle_is_solved(uint8_t const * p_state);

/* index 这一格能往哪个方向挪，也就是空格在它的哪一边。
 *
 * 返回 false = 不同行也不同列（或者点的就是空格）。**同行同列但隔着别的格子也
 * 算** —— 见 puzzle_slide_run。 */
bool puzzle_direction_to_blank(uint8_t const * p_state, uint32_t index, int * p_dx, int * p_dy);

/* 把 index 连同它和空格之间的格子，**整排**往空格方向推一格。
 *
 * 返回挪动了几个格子（0 = 这一下不合法）。
 *
 * 为什么是整排而不是只挪一格：这是滑块拼图的通行做法，而且对小孩友好得多 ——
 * 有效点击面积从一格变成一整排，手指按不准也能推动。步数按**真的挪了几格**计，
 * 所以跟 puzzle_hint 报的"最少还要 N 步"仍然是同一把尺子。 */
uint32_t puzzle_slide_run(uint8_t * p_state, uint32_t index);

/* 滑动手势：按在 index 上、往 (dx, dy) 方向甩。方向对不上就不动。 */
uint32_t puzzle_slide_swipe(uint8_t * p_state, uint32_t index, int dx, int dy);

/* 曼哈顿距离：每个数字离它该在的位置差几步。空格不算。 */
uint32_t puzzle_manhattan(uint8_t const * p_state);

/* 最优解的下一步（要推的那一格的位置），以及**最少还要走几步**。
 * 已经拼好了返回 false。
 *
 * 结点预算用完时退回贪心的一步（让曼哈顿距离降最多的那个），此时
 * *p_has_remaining = false —— 宁可不显示，也不显示一个不保真的数。 */
bool puzzle_hint(uint8_t const * p_state,
                 uint32_t *      p_tile,
                 uint32_t *      p_remaining,
                 bool *          p_has_remaining);

/* 从拼好的局面随机走若干步打乱。
 *
 * **一定要这样打乱，不能随机排列**：3x3 华容道的排列里有一半是无解的，随机洗一
 * 次有 50% 的概率给孩子一个永远拼不好的局面。从解出发倒着走，每一步都可逆，所
 * 以走到哪儿都一定能走回来。 */
void puzzle_shuffled(uint8_t * p_state, rng_t * p_rng);

#endif /* GAME_PUZZLE_SOLVER_H */
