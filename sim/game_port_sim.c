#include "game_port_sim.h"

#include "attention.h"

#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define FB_PIXELS ((size_t) GAME_SCREEN_W * (size_t) GAME_SCREEN_H)

static uint16_t s_fb[FB_PIXELS];
static uint32_t s_now_ms;
static uint64_t s_pixels_drawn;

/* 当前手指。 */
static bool s_finger_down;
static int  s_finger_x;
static int  s_finger_y;
/* SIM_TAP 排下来的自动抬起时刻。 */
static bool     s_auto_up_pending;
static uint32_t s_auto_up_at;

static sim_action_t const * s_script;
static size_t               s_script_count;
static size_t               s_script_next;
static uint32_t             s_end_ms;
static jmp_buf              s_escape;
static bool                 s_running;

static char s_out_dir[256] = "sim/out";

void sim_set_output_dir(char const * dir)
{
    (void) snprintf(s_out_dir, sizeof(s_out_dir), "%s", dir);
}

uint16_t sim_pixel(int x, int y)
{
    if ((x < 0) || (y < 0) || (x >= GAME_SCREEN_W) || (y >= GAME_SCREEN_H))
    {
        return 0U;
    }
    return s_fb[((size_t) y * GAME_SCREEN_W) + (size_t) x];
}

uint64_t sim_pixels_drawn(void)
{
    return s_pixels_drawn;
}

void sim_reset_pixels_drawn(void)
{
    s_pixels_drawn = 0U;
}

/* 存成 PPM(P6)。转 PNG 交给 tools/run_ui_sim.py —— 在 C 里写一个 PNG 编码器
 * （哪怕是不压缩的）也是几十行只为测试服务的代码，不如让 Python 做。 */
void sim_screenshot(char const * name)
{
    char path[512];
    (void) snprintf(path, sizeof(path), "%s/%s.ppm", s_out_dir, name);

    FILE * f = fopen(path, "wb");
    if (NULL == f)
    {
        (void) fprintf(stderr, "sim: 存不了 %s\n", path);
        return;
    }
    (void) fprintf(f, "P6\n%d %d\n255\n", GAME_SCREEN_W, GAME_SCREEN_H);
    for (size_t i = 0U; i < FB_PIXELS; i++)
    {
        uint16_t const c = s_fb[i];
        /* RGB565 -> RGB888，低位用高位补，这样 0xFFFF 出来是纯白而不是 248。 */
        uint8_t const r = (uint8_t) (((c >> 11) & 0x1FU) * 255U / 31U);
        uint8_t const g = (uint8_t) (((c >> 5) & 0x3FU) * 255U / 63U);
        uint8_t const b = (uint8_t) ((c & 0x1FU) * 255U / 31U);
        (void) fputc(r, f);
        (void) fputc(g, f);
        (void) fputc(b, f);
    }
    (void) fclose(f);
}

/* ---- game_port.h 的实现 ---------------------------------------------- */

void port_fill(int x0, int y0, int x1, int y1, uint16_t color)
{
    if (x0 < 0)
    {
        x0 = 0;
    }
    if (y0 < 0)
    {
        y0 = 0;
    }
    if (x1 > GAME_SCREEN_W)
    {
        x1 = GAME_SCREEN_W;
    }
    if (y1 > GAME_SCREEN_H)
    {
        y1 = GAME_SCREEN_H;
    }
    for (int y = y0; y < y1; y++)
    {
        for (int x = x0; x < x1; x++)
        {
            s_fb[((size_t) y * GAME_SCREEN_W) + (size_t) x] = color;
            s_pixels_drawn++;
        }
    }
}

void port_bitmap_1bpp(int             x,
                      int             y,
                      uint8_t const * p_bits,
                      uint16_t        width,
                      uint16_t        height,
                      uint16_t        stride,
                      uint16_t        scale,
                      uint16_t        fg,
                      uint16_t        bg)
{
    for (uint16_t row = 0U; row < height; row++)
    {
        for (uint16_t col = 0U; col < width; col++)
        {
            uint8_t const byte = p_bits[((size_t) row * stride) + (col >> 3)];
            bool const    ink  = 0U != (byte & (uint8_t) (1U << (7U - (col & 7U))));
            int const     px   = x + ((int) col * (int) scale);
            int const     py   = y + ((int) row * (int) scale);
            port_fill(px, py, px + (int) scale, py + (int) scale, ink ? fg : bg);
        }
    }
}

/* 空转检测：读了多少次触摸而时钟一格没动。
 *
 * 界面里所有"等"最后都落到 port_sleep_ms()，所以**时钟不走 = 谁在死转**。板上
 * 死转只是白耗电吗？不是：UI 线程优先级 12，空转会把 USBX(14)、舵机(16)、视频
 * 发送(18) 全饿死，现象是"玩着玩着画面停了"，而且极难往界面上想。
 *
 * 这个计数器抓过一个真的：打地鼠台上有两只地鼠时 spawn 被挡住，next_spawn 变成
 * 过去时刻，ctx_event_until() 每次一进去就"已经超时"，立刻返回，不睡也不轮询。 */
static uint32_t s_reads_without_tick;
#define SPIN_LIMIT (200000U)

static void note_progress_without_tick(void)
{
    s_reads_without_tick++;
    if (s_reads_without_tick > SPIN_LIMIT)
    {
        (void) fprintf(stderr,
                       "sim: **死转** —— 转了 %u 圈而虚拟时钟一格没动。\n"
                       "     界面里所有的等待最后都该落到 port_sleep_ms()，\n"
                       "     有一条路没落上。板上的表现是 UI 线程空转把低优先级\n"
                       "     的 USBX/舵机/视频全饿死。\n",
                       (unsigned) s_reads_without_tick);
        abort();
    }
}

bool port_touch_read(game_touch_t * p_out)
{
    note_progress_without_tick();
    memset(p_out, 0, sizeof(*p_out));
    if (s_finger_down)
    {
        p_out->x[0]    = (uint16_t) s_finger_x;
        p_out->y[0]    = (uint16_t) s_finger_y;
        p_out->count   = 1U;
        p_out->pressed = true;
    }
    return true;
}

uint32_t port_now_ms(void)
{
    /* 查时间这条路也要数。**光数 port_touch_read 是不够的**：真出问题的那种循环
     * 是「算个 deadline -> ctx_event_until 一进去就发现已经超时 -> 立刻返回」，
     * 整圈下来一次触摸都没读，只查了时间。第一版检测器就是漏在这儿，把打地鼠的
     * 死转放过去了。 */
    note_progress_without_tick();
    return s_now_ms;
}

static void apply_action(sim_action_t const * p_action)
{
    switch (p_action->kind)
    {
        case SIM_DOWN:
            s_finger_down = true;
            s_finger_x    = p_action->a;
            s_finger_y    = p_action->b;
            break;

        case SIM_UP:
            s_finger_down = false;
            break;

        case SIM_TAP:
            s_finger_down     = true;
            s_finger_x        = p_action->a;
            s_finger_y        = p_action->b;
            s_auto_up_pending = true;
            /* 80 ms：比 GT911 的漏报容错窗口（3 x 10 ms）长得多，是一次真人点击
             * 的下限。太短会被输入层当成漏报吃掉。 */
            s_auto_up_at      = s_now_ms + 80U;
            break;

        case SIM_SHOT:
            sim_screenshot(p_action->name);
            break;

        case SIM_SPEAKING:
            attention_set_speaking(0 != p_action->a);
            break;

        case SIM_FACE:
            attention_set_face((uint8_t) p_action->a);
            break;

        default:
            attention_request_game((uint8_t) p_action->a);
            break;
    }
}

void port_sleep_ms(uint32_t ms)
{
    /* 0 表示"让一次 CPU"。虚拟时钟里也得往前走一格，否则一个 relinquish 循环
     * 会把模拟器卡死。 */
    s_now_ms += (0U == ms) ? 1U : ms;
    s_reads_without_tick = 0U;

    if (s_auto_up_pending && ((int32_t) (s_now_ms - s_auto_up_at) >= 0))
    {
        s_auto_up_pending = false;
        s_finger_down     = false;
    }

    while ((s_script_next < s_script_count) &&
           ((int32_t) (s_now_ms - s_script[s_script_next].at_ms) >= 0))
    {
        apply_action(&s_script[s_script_next]);
        s_script_next++;
    }

    if (s_running && ((int32_t) (s_now_ms - s_end_ms) >= 0))
    {
        longjmp(s_escape, 1);
    }
}

void port_backlight(bool on)
{
    (void) on;
}

/* 电脑上是单线程跑的，临界区什么都不用做。 */
void port_lock(void)
{
}

void port_unlock(void)
{
}

/* ---- 驱动 ------------------------------------------------------------- */

bool sim_run(void (* entry)(void),
             sim_action_t const * p_script,
             size_t               count,
             uint32_t             end_ms)
{
    s_script       = p_script;
    s_script_count = count;
    s_script_next  = 0U;
    s_end_ms       = s_now_ms + end_ms;
    s_finger_down  = false;
    s_auto_up_pending = false;

    /* 脚本里的时刻是相对这次 sim_run 开始算的，换算成绝对虚拟时刻。 */
    static sim_action_t s_absolute[512];
    if (count > (sizeof(s_absolute) / sizeof(s_absolute[0])))
    {
        (void) fprintf(stderr, "sim: 脚本太长\n");
        return false;
    }
    for (size_t i = 0U; i < count; i++)
    {
        s_absolute[i]       = p_script[i];
        s_absolute[i].at_ms = s_now_ms + p_script[i].at_ms;
    }
    s_script = s_absolute;

    s_running = true;
    if (0 == setjmp(s_escape))
    {
        entry();
        s_running = false;
        return true;   /* 自己返回了 */
    }
    s_running = false;
    return false;      /* 时间用完，被拽出来 */
}
