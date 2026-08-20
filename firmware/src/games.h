/* 触摸屏益智小游戏：菜单 + 四个游戏，以及它们共用的那点上下文。
 *
 * 开机之后屏幕就交给 games_run()：开机图 -> 自检页（有问题才出现）-> 菜单 ->
 * 游戏 -> 菜单，不返回。舵机、摄像头、以太网在别的线程里照常跑。
 *
 * # 模型说话的时候游戏要停
 *
 * 上位机的模型一出话，控制口就下发 CMD_SPEAKING，attention.c 记下这个状态，
 * 下面每个"等输入"的地方都先过一道闸（ctx_gate）：整屏画机器人的**表情**、挂
 * 起、说完再放行。孩子正跟机器人讲话的时候，屏幕不该还在收戳三子棋的手指。
 *
 * # 四个游戏各练什么
 *
 *     三子棋      下棋、找连线      胜率直接设定（game_ttt_ai.h）
 *     记忆翻牌    短时记忆          牌的对数 4 / 6 / 9
 *     打地鼠      反应、手眼协调    出现间隔和停留时间跟着得分收紧
 *     华容道      空间推理、规划    打乱步数，随时可以求提示
 *
 * # 一条贯穿全模块的约束：只重画变了的那一块
 *
 * 全屏 480x320 的 RGB565 是 300 KB，推一遍要 275 ms。每个游戏都是"进场画一次
 * 静态版面，之后只更新变化的格子"。哪个循环偷懒整屏重画，屏幕上就会看到肉眼
 * 可见的一次翻页。
 */
#ifndef GAMES_H
#define GAMES_H

#include <stdbool.h>
#include <stdint.h>

#include "game_input.h"
#include "game_rng.h"
#include "game_ui.h"

/* 菜单上的四个游戏，顺序就是卡片顺序，也是 CMD_GAME 的下标。 */
#define GAME_COUNT (4)
extern char const * const g_game_names[GAME_COUNT];

/* 一局游戏要用的东西。打包成一个结构体是为了让每个游戏的签名都是
 * play(ctx)，也让"等一个点击"这种事有个统一的地方实现。 */
typedef struct st_game_ctx
{
    input_t  input;
    rng_t    rng;
    /* 屏幕被暂停画面盖过，游戏该重画自己了。见 ctx_take_dirty()。 */
    bool     dirty;
    /* 上一次暂停停了多久（毫秒），见 ctx_take_paused()。 */
    uint32_t paused_ms;
    /* 暂停画面上正显示的表情，避免每轮都重画。 */
    uint8_t  gate_face;
    bool     gate_drawn;
} game_ctx_t;

/* 屏幕是不是被暂停画面盖过了，盖过就清标志并返回 true。
 *
 * 每个游戏在自己的主循环顶上查一次，为真就把自己整个重画一遍。这是四个游戏里
 * 唯一要为「暂停」写的代码 —— 暂停画面本身、等待、恢复，全在 ctx_gate() 里。
 *
 * 为什么要游戏自己重画而不是这里统一恢复：盖住的像素**没地方存**（没有帧缓
 * 冲），只能让知道该画什么的人重画。 */
bool ctx_take_dirty(game_ctx_t * p_ctx);

/* 上位机是不是在叫这块屏去开别的游戏。为真就 return，回到菜单那一层。 */
bool ctx_switch_requested(void);

/* 上一次暂停了多久（毫秒），取走之后清零。
 *
 * 有计时的游戏（打地鼠）要拿它把自己的各种 deadline 整体往后推 —— 不推的话，
 * 机器人说了十秒钟话，孩子回来一看"漏掉"涨了一大截，那是替他背的锅。 */
uint32_t ctx_take_paused(game_ctx_t * p_ctx);

/* 等下一个触摸事件。等待本身跟"模型开始说话"赛跑。 */
input_event_t ctx_event(game_ctx_t * p_ctx, int * p_x, int * p_y);

/* 等一次点击（手指抬起）。按钮、落子、翻牌都用这个 —— 按下去再滑开就不算数，
 * 跟所有触摸界面的习惯一致。 */
void ctx_tap(game_ctx_t * p_ctx, int * p_x, int * p_y);

/* 等一个事件，最多等到 deadline_ms（port_now_ms 的刻度）。超时返回 INPUT_NONE。 */
input_event_t ctx_event_until(game_ctx_t * p_ctx, uint32_t deadline_ms, int * p_x, int * p_y);

/* 等一次点击，最多等到 deadline_ms。超时返回 false。 */
bool ctx_tap_until(game_ctx_t * p_ctx, uint32_t deadline_ms, int * p_x, int * p_y);

/* 停一会儿，期间的触摸照读不误但**丢掉**。
 *
 * 不能直接 sleep：机器人"想一会儿"的时候孩子多半正戳着屏幕，不把这段时间的读
 * 数喂给状态机的话，等延时结束状态机还停在"没有手指"，那根一直没抬起来的手指
 * 会立刻被当成一次新的按下。 */
void ctx_sleep(game_ctx_t * p_ctx, uint32_t ms);

/* 等到屏幕上**没有**手指为止，然后清掉输入状态。
 *
 * 换场景时用：上一屏那次点击的手指还压在屏上的话，新界面刚画出来就会吃到一次
 * 抬起事件，表现是"菜单一点就闪过去了"。 */
void ctx_settle(game_ctx_t * p_ctx);

/* deadline 比较，处理 port_now_ms() 的回绕（约 49 天）。 */
static inline bool time_reached(uint32_t now, uint32_t deadline)
{
    return (int32_t) (now - deadline) >= 0;
}

/* 画一张表情。index 越界就画开机图。scale=4 正好铺满全屏，scale=1 是 120x80。
 * 失败（解码不出来）返回 false。 */
bool game_draw_face(uint32_t index, int x, int y, uint16_t scale, uint16_t fg, uint16_t bg);

/* 开机之后就跑这个：自检页 -> 菜单 -> 游戏 -> 菜单，不返回。
 * touch_ok = false 时停在自检页（屏幕是唯一还能说话的器官）。 */
void games_run(bool touch_ok, uint64_t seed);

/* ---- 自检页（game_health.c） ---- */

/* 一切正常就什么都不做直接返回 false；有问题就画出来给人看，返回 true。 */
bool health_page_show_if_needed(game_ctx_t * p_ctx);

/* 没有触摸时：把自检页画出来然后停在那儿，背光慢闪表示"还活着"。不返回。 */
void health_page_show_static(void);

/* ---- 四个游戏（各自一个 .c） ---- */

void ttt_play(game_ctx_t * p_ctx);
void ttt_icon(rect_t area, uint16_t face);

void memory_play(game_ctx_t * p_ctx);
void memory_icon(rect_t area, uint16_t face);

void whack_play(game_ctx_t * p_ctx);
void whack_icon(rect_t area, uint16_t face);

/* 打地鼠按当前得分算节奏：出现间隔和停留时间，毫秒。
 * 纯函数，PC 端的测试断言它是单调收紧且有下限的 —— 没下限的话玩得好的孩子会把
 * 间隔逼到 0，屏幕直接变成闪光灯。 */
void whack_pace(uint32_t score, uint32_t * p_interval_ms, uint32_t * p_dwell_ms);

void puzzle_play(game_ctx_t * p_ctx);
void puzzle_icon(rect_t area, uint16_t face);

#endif /* GAMES_H */
