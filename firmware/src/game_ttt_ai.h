/* 三子棋的棋理，以及"故意让孩子赢"那套策略。
 *
 * # 这个文件为什么只依赖 game_rng.h
 *
 * 除了随机数它一个依赖都没有：不碰屏幕、不碰 ThreadX、不碰 FSP。这是**故意
 * 的**。胜率是要标定的数，不是拍脑袋的常数，标定要跑几万局蒙特卡洛。烧一次板
 * 子几十秒，在电脑上跑一秒钟就出结果 —— 所以这个文件必须能被一个普通的 PC 程
 * 序直接编进去跑（见 sim/ 下的测试）。
 *
 * # 怎么控制胜率
 *
 * 三子棋是**先手必不败**的游戏：双方都下满分棋必定平局，所以一个不犯错的机器
 * 人永远不会输，孩子一局都赢不到。想让孩子赢就只有一条路 —— **机器人得会犯
 * 错**。
 *
 * 犯错用 ε-greedy：算出每一步的 minimax 分数，以 sharpness 的概率走最优的那一
 * 档，否则从**其余**的走法里随便挑一个。挑"其余"而不是"随便挑一个"，是因为最
 * 优档常常有好几个等价点，在里面挑不算犯错。
 *
 * 光有固定的犯错率不够：三岁和七岁的孩子差得远。所以再叠一层**动态难度**
 * （ttt_opponent_record）：孩子赢了机器人就变精一点，孩子输了就退好几步。
 */
#ifndef GAME_TTT_AI_H
#define GAME_TTT_AI_H

#include <stdbool.h>
#include <stdint.h>

#include "game_rng.h"

typedef enum e_ttt_cell
{
    TTT_EMPTY = 0,
    TTT_CHILD,  /* 孩子的子。画成红色的 O */
    TTT_ROBOT,  /* 机器人的子。画成蓝色的 X */
} ttt_cell_t;

typedef enum e_ttt_outcome
{
    TTT_ONGOING = 0,
    TTT_CHILD_WIN,
    TTT_ROBOT_WIN,
    TTT_DRAW,
} ttt_outcome_t;

/* 难度档。孩子自己在屏幕上按，也是动态难度的活动范围。 */
typedef enum e_ttt_level
{
    TTT_EASY = 0,
    TTT_NORMAL,
    TTT_HARD,
} ttt_level_t;

/* 棋盘：9 格，0..8 从左上往右下按行编号，值是 ttt_cell_t。 */
#define TTT_CELLS (9)

/* 已经连成三个的那条线，没有就返回 false。赢的时候要把它高亮出来。 */
bool ttt_winning_line(uint8_t const * p_board, uint8_t * p_line3);

/* 赢家，还没分出来就是 TTT_EMPTY。 */
ttt_cell_t ttt_winner(uint8_t const * p_board);

bool ttt_is_full(uint8_t const * p_board);

/* 这一局的结果，还没结束就是 TTT_ONGOING。 */
ttt_outcome_t ttt_outcome(uint8_t const * p_board);

/* who 下哪一格立刻就赢，没有返回 -1。 */
int ttt_immediate_win(uint8_t const * p_board, ttt_cell_t who);

/* 每个空格的 minimax 分数（me 下在那里之后的结果）。p_has[i] = 那一格是空的。
 *
 * 根结点用满窗口调用，所以这些分数是**精确值**不是剪枝出来的上下界 —— 放水策
 * 略要拿它们分档，界限值会分错档。 */
void ttt_score_moves(uint8_t const * p_board, ttt_cell_t me, int8_t * p_scores, bool * p_has);

char const * ttt_level_label(ttt_level_t level);

/* **这一档想让孩子赢多少局**，百分比。
 *
 * 这是整个难度系统的设定值，不是副产品：ttt_opponent_record() 是个积分控制器，
 * 稳态胜率精确等于这个数。想让孩子多赢就改这里，别去动别的常数。
 *
 * 连"挑战"都给到 40%，是因为这台机器的用户是小孩：一个赢不了的对手不叫难，
 * 叫没意思。 */
uint8_t ttt_level_target_win_percent(ttt_level_t level);

/* 按一下难度按钮：简单 -> 普通 -> 挑战 -> 简单。 */
ttt_level_t ttt_level_next(ttt_level_t level);

typedef struct st_ttt_opponent
{
    ttt_level_t level;
    uint8_t     sharp;   /* 走最优解的概率，0..100 */
    int16_t     credit;  /* 积分器，单位是"百分之一步" */
} ttt_opponent_t;

void ttt_opponent_init(ttt_opponent_t * p_opponent, ttt_level_t level);

/* 换档，精明程度和积分器都重置到新档的起点。 */
void ttt_opponent_set_level(ttt_opponent_t * p_opponent, ttt_level_t level);

/* 下一手。棋局已经结束或者没有空格就返回 -1。 */
int ttt_opponent_choose(ttt_opponent_t const * p_opponent, uint8_t const * p_board, rng_t * p_rng);

/* 一局下完，按结果调整难度。
 *
 * 为什么是积分器而不是"赢了加一输了减三"：固定步长只有**一个**平衡点，稳态时
 * `p*涨 == (1-p)*跌`，胜率被步长的比值锁死，三档难度就调不出三个不同的胜率。
 * 换成按目标胜率 T 记账：
 *
 *     孩子赢    credit += 100 - T
 *     没赢      credit -= T
 *
 * 攒够 100 就把精明程度挪一格。稳态是 E[Δcredit] == 0，也就是 p == T/100 ——
 * **胜率精确等于设定值**，跟步长、跟"精明程度对应多少胜率"那条曲线的形状都无
 * 关，曲线只影响收敛快慢。 */
void ttt_opponent_record(ttt_opponent_t * p_opponent, ttt_outcome_t outcome);

/* 一个"六七岁孩子"的模型走法，**只用来标定胜率**。
 *
 * 它不是游戏的一部分 —— 真的孩子在屏幕上自己点。但"孩子赢 60%"这句话必须有个
 * 对照的对手才有意义。这个模型是标尺：眼前能赢的一定会赢；对方要成三了七成会
 * 去堵；剩下的先占中间再占角，也是七成。 */
int ttt_model_child_move(uint8_t const * p_board, rng_t * p_rng);

#endif /* GAME_TTT_AI_H */
