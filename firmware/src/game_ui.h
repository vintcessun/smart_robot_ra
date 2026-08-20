/* 界面基本件：配色、矩形、按钮、圆，还有每个游戏共用的标题栏。
 *
 * 全部直接画到面板上，没有中间层 —— 480x320x2 = 300 KB 的帧缓冲这块板放得下
 * （RAM 有 1.9 MB），但**推一遍要 275 ms**（SPI 8.93 MHz），有没有帧缓冲都改
 * 不了这个数。所以规矩跟 ESP32 那版一模一样，而且更硬：
 *
 *     只重画变了的那一块。
 *
 * 哪个循环偷懒整屏重画，屏幕上就是肉眼可见的一次翻页。ESP32 那版全屏 60 ms
 * 还能忍，这里是它的四倍多。
 */
#ifndef GAME_UI_H
#define GAME_UI_H

#include <stdbool.h>
#include <stdint.h>

#include "game_port.h"

/* 8-8-8 压成面板要的 RGB565。写成宏而不是 inline 函数，好让配色表能当
 * 静态初值用（C 里静态初值必须是常量表达式）。 */
#define UI_RGB(r, g, b)                                  \
    ((uint16_t) ((((uint16_t) (r) & 0xF8U) << 8) |       \
                 (((uint16_t) (g) & 0xFCU) << 3) |       \
                 (((uint16_t) (b) & 0xFFU) >> 3)))

/* ---- 配色 -------------------------------------------------------------
 * 给小孩看的：底色不用纯白（反光刺眼），前景用高对比的深灰而不是纯黑，
 * 强调色饱和但不荧光。和 ESP32 那版逐个数值一致。 */
#define UI_BG          UI_RGB(248, 246, 236)  /* 页面底色，米白 */
#define UI_HEADER_BG   UI_RGB(70, 110, 175)   /* 标题栏底色 */
#define UI_HEADER_INK  UI_RGB(255, 255, 255)  /* 标题栏文字 */
#define UI_INK         UI_RGB(40, 42, 52)     /* 正文文字 */
#define UI_MUTED       UI_RGB(126, 130, 142)  /* 次要文字 */
#define UI_BUTTON      UI_RGB(236, 232, 216)  /* 普通按钮底色 */
#define UI_EDGE        UI_RGB(186, 182, 168)  /* 按钮边框 / 分隔线 */
#define UI_ACCENT      UI_RGB(232, 96, 72)    /* 强调色，也是孩子的棋子色 */
#define UI_GOOD        UI_RGB(56, 166, 104)   /* 成功 / 赢了 */
#define UI_WARN        UI_RGB(238, 176, 48)   /* 提醒 / 倒计时 */
#define UI_ROBOT       UI_RGB(70, 110, 175)   /* 机器人的棋子色 */
#define UI_SLATE       UI_RGB(96, 104, 124)   /* 棋盘、卡背这类深色块 */

/* 菜单四张卡片的颜色，跟游戏一一对应。 */
extern uint16_t const g_ui_card_colors[4];

/* 标题栏高度。所有游戏共用，所以正文区永远是 UI_HEADER_H..GAME_SCREEN_H。 */
#define UI_HEADER_H (40)

/* 一个矩形，左上角加宽高（半开区间，跟 port_fill 一致）。 */
typedef struct st_rect
{
    int x;
    int y;
    int w;
    int h;
} rect_t;

static inline rect_t rect_make(int x, int y, int w, int h)
{
    rect_t const r = {x, y, w, h};
    return r;
}

static inline int rect_right(rect_t r)
{
    return r.x + r.w;
}

static inline int rect_bottom(rect_t r)
{
    return r.y + r.h;
}

static inline int rect_center_x(rect_t r)
{
    return r.x + (r.w / 2);
}

static inline int rect_center_y(rect_t r)
{
    return r.y + (r.h / 2);
}

/* 四边各缩进 by 像素。负数就是向外扩。 */
static inline rect_t rect_inset(rect_t r, int by)
{
    return rect_make(r.x + by, r.y + by, r.w - (2 * by), r.h - (2 * by));
}

static inline bool rect_contains(rect_t r, int px, int py)
{
    return (px >= r.x) && (px < rect_right(r)) && (py >= r.y) && (py < rect_bottom(r));
}

/* 命中判定用的**放大过**的矩形。
 *
 * 小孩手指粗、按不准，按钮画多大就判多大的话，边上一圈按下去没反应会让人以为
 * 屏坏了。所以视觉尺寸和命中尺寸分开：画的是原矩形，判的是这个。 */
static inline rect_t rect_touch_area(rect_t r)
{
    return rect_inset(r, -8);
}

/* 返回按钮，固定在左上角。每个游戏都在同一个位置，孩子只要学一次。 */
static inline rect_t ui_back_button(void)
{
    return rect_make(6, 5, 76, 30);
}

/* 标题栏右边那块状态区，游戏自己往里写分数 / 提示。 */
static inline rect_t ui_header_status(void)
{
    return rect_make(200, 4, GAME_SCREEN_W - 206, UI_HEADER_H - 8);
}

void ui_fill(rect_t rect, uint16_t color);
void ui_frame(rect_t rect, int thickness, uint16_t color);
void ui_disc(int cx, int cy, int radius, uint16_t color);
void ui_ring(int cx, int cy, int radius, int thickness, uint16_t color, uint16_t hole);
void ui_stroke_line(int x0, int y0, int x1, int y1, int thickness, uint16_t color);
void ui_button(rect_t rect, char const * label, uint16_t face, uint16_t ink, uint16_t scale);

/* 标题栏：底色 + 返回按钮 + 标题。每个游戏进场时画一次。 */
void ui_header(char const * title);

/* 往状态区右对齐写一行字，先擦后写。 */
void ui_set_status(char const * text, uint16_t ink);

/* 清空正文区（标题栏以下），底色 UI_BG。 */
void ui_clear_body(void);

/* 屏幕正中的一句大字，用来报"你赢了"这种结果。
 * 画一条横幅而不是整屏铺满：横幅底下的棋盘还留着，孩子能看见自己是怎么赢的。 */
void ui_banner(char const * message, uint16_t face, uint16_t ink);

/* 只横跨 x0..x1 的横幅。
 * 有侧栏的游戏要用这个：整屏宽的横幅会把右边的比分盖掉一半，而"赢了几局"恰恰
 * 是孩子最想看的那个数。 */
void ui_banner_at(int x0, int x1, char const * message, uint16_t face, uint16_t ink);

#endif /* GAME_UI_H */
