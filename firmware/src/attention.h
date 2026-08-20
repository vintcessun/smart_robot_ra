/* 「机器人正在说话 / 现在是什么表情 / 上位机要开哪个游戏」这三个状态。
 *
 * 它是**控制线程和 UI 线程唯一的交汇点**：控制线程收到 CMD_SPEAKING / CMD_FACE
 * / CMD_GAME 之后往这里写，UI 线程读。单独一个模块是因为两边谁也不该依赖谁 ——
 * 屏幕没接的时候控制口照收，网线没插的时候游戏照玩。
 *
 * # 线程安全（这一段是这个文件存在的主要理由）
 *
 * 三个状态各自**只有一个写者**，读者只读。M85 上对齐的 32 位读写是单指令、
 * 不可撕裂的，所以不需要锁：
 *
 *     s_speaking      写者 = 控制线程        读者 = UI 线程
 *     s_face          写者 = 控制线程        读者 = UI 线程
 *     s_game_request  写者 = 控制线程        读者 = UI 线程
 *     s_game_taken    写者 = UI 线程         读者 = UI 线程（判 pending 时也读 request）
 *
 * 「开游戏请求」是唯一一个两边都要动的东西：上位机写一个下标，UI 线程处理完要
 * 把它清掉。**清掉的那一下如果也写 s_game_request，就是两个写者**，中间夹一条
 * 新命令就会被吞。所以这里不清 request，而是让 UI 线程往自己独占的
 * s_game_taken 里记"处理到哪一条"了 —— 每条命令带一个自增序号，
 * `request != taken` 就是"有新的"。一个写者一个字，谁也不覆盖谁。
 *
 * 没用 ThreadX 的信号量/事件标志，是因为 UI 线程本来就在 10 ms 轮询触摸
 * （见 game_input.h），顺手多读三个字的代价可以忽略，而少一个内核对象就少一
 * 处要论证的时序。
 */
#ifndef ATTENTION_H
#define ATTENTION_H

#include <stdbool.h>
#include <stdint.h>

/* 「没有表情」/「没有指定游戏」。跟 MR_GAME_MENU 一致。 */
#define ATTENTION_NO_FACE (0xFFU)
#define ATTENTION_NO_GAME (0xFFU)

/* ---- 控制线程这边 ---------------------------------------------------- */

/* 模型开口 / 说完了。 */
void attention_set_speaking(bool speaking);

/* 换表情。index 是 faces_gen.h 里的下标；越界当成"没有表情"。 */
void attention_set_face(uint8_t index);

/* 上位机要求打开某个小游戏。ATTENTION_NO_GAME 表示"回菜单"。 */
void attention_request_game(uint8_t index);

/* ---- UI 线程这边 ------------------------------------------------------ */

bool attention_is_speaking(void);

/* 当前表情下标；上位机还没指定过就是 ATTENTION_NO_FACE。 */
uint8_t attention_face(void);

/* 有没有还没处理的开游戏请求。正在玩的游戏据此决定要不要退出去。 */
bool attention_game_pending(void);

/* 取走请求（取完就不再 pending）。没有请求返回 false。
 * *p_index 可能是 ATTENTION_NO_GAME，那表示"回菜单"。 */
bool attention_take_game_request(uint8_t * p_index);

/* 状态的一个总版本号。UI 线程拿它判断"我等着的这段时间里有没有事发生"，
 * 不用逐个比较三个状态。 */
uint32_t attention_generation(void);

#endif /* ATTENTION_H */
