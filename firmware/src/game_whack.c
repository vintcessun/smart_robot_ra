/* 打地鼠：洞里冒出一张脸，在它缩回去之前戳中它。
 *
 * # 地鼠就是机器人自己的表情
 *
 * 冒出来的脸直接用 faces_gen.c 里那 22 张表情图 —— 就是主固件给机器人做表情用
 * 的同一批资产，零新美术。能直接用是因为尺寸正好：表情图存的是 120x80 的逻辑
 * 网格（满屏时按 SCALE=4 放大），这里按 scale=1 画就是 120x80 像素，而一个洞是
 * 144x121，装得下。（记忆翻牌的牌太小装不下，所以那边的牌面是画出来的。）
 *
 * # 难度不用选，它自己跟
 *
 * 没有难度按钮：出现间隔和停留时间跟着当前得分收紧（whack_pace）。小孩戳得越
 * 准，地鼠就冒得越快、缩得越早。打不中的时候节奏自动松回来 —— 这是四个游戏里
 * 最不需要大人干预的一个。
 */
#include "game_prelude.h"

#include "games.h"

#include "faces_gen.h"
#include "game_port.h"
#include "game_text.h"

#define COLS  (3)
#define ROWS  (2)
#define HOLES (COLS * ROWS)
#define GAP   (8)

/* 一局多久。 */
#define ROUND_SECS (40U)

/* 每个洞的底色，冒出来的时候换成亮色，戳中的一瞬间闪一下绿。 */
#define HOLE_IDLE UI_RGB(214, 210, 196)
#define HOLE_LIVE UI_RGB(255, 236, 176)
#define HOLE_HIT  UI_RGB(150, 226, 160)
#define HOLE_EDGE UI_RGB(178, 172, 156)

void whack_pace(uint32_t score, uint32_t * p_interval_ms, uint32_t * p_dwell_ms)
{
    /* 20 分之后就不再加速了，再快就不是反应力是运气了。 */
    uint32_t const step = (score > 20U) ? 20U : score;
    *p_interval_ms = 900U - (step * 25U);  /* 900 -> 400 */
    *p_dwell_ms    = 1500U - (step * 45U); /* 1500 -> 600 */
}

static rect_t table_rect(void)
{
    return rect_make(8, UI_HEADER_H + 6, GAME_SCREEN_W - 16, GAME_SCREEN_H - UI_HEADER_H - 14);
}

static rect_t hole_rect(uint32_t index)
{
    rect_t const table = table_rect();
    int const    w     = (table.w - (GAP * (COLS + 1))) / COLS;
    int const    h     = (table.h - (GAP * (ROWS + 1))) / ROWS;
    int const    col   = (int) index % COLS;
    int const    row   = (int) index / COLS;
    return rect_make(table.x + GAP + (col * (w + GAP)),
                     table.y + GAP + (row * (h + GAP)),
                     w, h);
}

static int hole_at(int x, int y)
{
    for (uint32_t i = 0U; i < HOLES; i++)
    {
        if (rect_contains(hole_rect(i), x, y))
        {
            return (int) i;
        }
    }
    return -1;
}

static void draw_empty(uint32_t index)
{
    rect_t const rect = hole_rect(index);
    ui_fill(rect, HOLE_IDLE);
    ui_frame(rect, 3, HOLE_EDGE);
}

/* 把一张表情画进洞里。back 决定底色（正常冒头 / 刚被戳中）。 */
static void draw_mole(uint32_t index, uint32_t face, uint16_t back)
{
    rect_t const rect = hole_rect(index);
    ui_fill(rect, back);
    ui_frame(rect, 3, HOLE_EDGE);

    int const x = rect_center_x(rect) - ((int) FACE_WIDTH / 2);
    int const y = rect_center_y(rect) - ((int) FACE_HEIGHT / 2);
    /* 存的就是 120x80，按 1:1 画。表情满屏时用的是 FACE_SCALE(=4)。 */
    (void) game_draw_face(face, x, y, 1U, UI_INK, back);
}

/* 菜单图标：三个洞，中间那个冒了个头。 */
void whack_icon(rect_t area, uint16_t face)
{
    (void) face;
    int const r  = 16;
    int const y  = rect_center_y(area);
    int const xs[3] = {rect_center_x(area) - 44, rect_center_x(area), rect_center_x(area) + 44};

    for (uint32_t slot = 0U; slot < 3U; slot++)
    {
        int const cx = xs[slot];
        ui_disc(cx, y, r, HOLE_EDGE);
        if (1U == slot)
        {
            ui_disc(cx, y - 4, r - 3, HOLE_LIVE);
            ui_disc(cx - 5, y - 8, 2, UI_INK);
            ui_disc(cx + 5, y - 8, 2, UI_INK);
            ui_fill(rect_make(cx - 4, y + 1, 9, 2), UI_INK);
        }
    }
}

/* 顶栏：得分 + 剩余秒数。 */
static void draw_status(uint32_t score, uint32_t missed, uint32_t seconds)
{
    rect_t const area = ui_header_status();
    ui_fill(area, UI_HEADER_BG);

    int const y = rect_center_y(area) - ((int) text_height(1) / 2);
    int       x = area.x;
    digits_t  digits;

    x = text_draw(x, y, "打中", UI_HEADER_INK, UI_HEADER_BG, 1);
    x = text_draw(x + 4, y, digits_str(&digits, score), UI_HEADER_INK, UI_HEADER_BG, 1);
    x = text_draw(x + 16, y, "漏掉", UI_HEADER_INK, UI_HEADER_BG, 1);
    x = text_draw(x + 4, y, digits_str(&digits, missed), UI_HEADER_INK, UI_HEADER_BG, 1);

    /* 剩余时间右对齐，位数变化时不会把左边的分数挤动。 */
    digits_t     remaining;
    char const * left  = digits_padded(&remaining, seconds, 2U);
    int const    width = (int) text_width(left, 1) + (int) text_width("秒", 1);
    int const    right = rect_right(area) - width;
    if (right > (x + 8))
    {
        int const after = text_draw(right, y, left, UI_HEADER_INK, UI_HEADER_BG, 1);
        (void) text_draw(after, y, "秒", UI_HEADER_INK, UI_HEADER_BG, 1);
    }
}

/* 开局前的"准备 -> 开始"。给孩子一点时间把手放好。 */
static void countdown(game_ctx_t * p_ctx)
{
    static char const * const words[2]  = {"准备", "开始"};
    uint16_t const            colors[2] = {UI_WARN, UI_GOOD};

    int const center = GAME_SCREEN_W / 2;
    int const y      = (GAME_SCREEN_H / 2) - ((int) text_height(2) / 2);

    for (uint32_t i = 0U; i < 2U; i++)
    {
        rect_t const rect = rect_make(center - 90, y - 8, 180, (int) text_height(2) + 16);
        ui_fill(rect, colors[i]);
        text_draw_centered(center, y, words[i], UI_HEADER_INK, colors[i], 2);
        ctx_sleep(p_ctx, 700U);
    }

    /* 把提示擦掉，露出底下的洞。中间那两个洞被盖到了，重画。 */
    ui_clear_body();
    for (uint32_t index = 0U; index < HOLES; index++)
    {
        draw_empty(index);
    }
    ctx_settle(p_ctx);
}

/* 结束横幅下面那行"得分 N"。 */
static void result_line(uint32_t score)
{
    int const center = GAME_SCREEN_W / 2;
    int const y      = (GAME_SCREEN_H / 2) + 40;

    digits_t     digits;
    char const * value = digits_str(&digits, score);
    int const    width = (int) text_width("得分", 1) + 8 + (int) text_width(value, 1);

    ui_fill(rect_make(0, y, GAME_SCREEN_W, (int) text_height(1)), UI_BG);
    int const x = text_draw(center - (width / 2), y, "得分", UI_INK, UI_BG, 1);
    (void) text_draw(x + 8, y, value, UI_ACCENT, UI_BG, 1);
}

/* 跑一局。中途走人返回 false。 */
static bool run_round(game_ctx_t * p_ctx, uint32_t * p_score, uint32_t * p_missed)
{
    /* end 是可变的：被暂停时整体往后推，见下面 take_paused 那一段。 */
    uint32_t end = port_now_ms() + (ROUND_SECS * 1000U);

    /* 每个洞现在有没有地鼠。 */
    bool     live[HOLES]   = {false};
    uint32_t face[HOLES]   = {0U};
    uint32_t expiry[HOLES] = {0U};

    uint32_t next_spawn = port_now_ms();
    uint32_t score      = 0U;
    uint32_t missed     = 0U;
    uint32_t shown_secs = 0xFFFFFFFFU;

    for (;;)
    {
        uint32_t const now = port_now_ms();
        if (time_reached(now, end))
        {
            break;
        }

        /* 1. 到点没被戳中的，缩回去，记一次漏掉。 */
        for (uint32_t index = 0U; index < HOLES; index++)
        {
            if (live[index] && time_reached(now, expiry[index]))
            {
                live[index] = false;
                missed++;
                draw_empty(index);
            }
        }

        /* 2. 该冒新的了。同时最多两只，再多小孩看不过来。 */
        uint32_t alive = 0U;
        for (uint32_t index = 0U; index < HOLES; index++)
        {
            if (live[index])
            {
                alive++;
            }
        }
        uint32_t interval;
        uint32_t dwell;
        whack_pace(score, &interval, &dwell);
        if (time_reached(now, next_spawn) && (alive < 2U))
        {
            uint8_t  free_holes[HOLES];
            uint32_t free_count = 0U;
            for (uint32_t index = 0U; index < HOLES; index++)
            {
                if (!live[index])
                {
                    free_holes[free_count] = (uint8_t) index;
                    free_count++;
                }
            }
            if (free_count > 0U)
            {
                uint32_t const index = free_holes[rng_below(&p_ctx->rng, free_count)];
                live[index]   = true;
                face[index]   = rng_below(&p_ctx->rng, (uint32_t) FACE_COUNT);
                expiry[index] = now + dwell;
                draw_mole(index, face[index], HOLE_LIVE);
            }
            next_spawn = now + interval;
        }

        /* 3. 秒数只在变的时候重画 —— 每轮都重画顶栏的话，SPI 全花在刷那两个数
         *    字上，地鼠反而卡。 */
        uint32_t const seconds = (end - now) / 1000U;
        if (seconds != shown_secs)
        {
            shown_secs = seconds;
            draw_status(score, missed, seconds);
        }

        /* 4. 等到"下一件必须做的事"为止：某只地鼠到点、该冒新的、或者 250 ms
         *    的兜底（为了刷计时）。 */
        uint32_t deadline = end;
        if (time_reached(deadline, next_spawn))
        {
            deadline = next_spawn;
        }
        uint32_t const cap = now + 250U;
        if (time_reached(deadline, cap))
        {
            deadline = cap;
        }
        for (uint32_t index = 0U; index < HOLES; index++)
        {
            if (live[index] && time_reached(deadline, expiry[index]))
            {
                deadline = expiry[index];
            }
        }

        /* deadline 至少要在一个轮询周期之后。
         *
         * 不加这一条会**空转烧 CPU**：台上已经有两只地鼠（spawn 被 `alive < 2`
         * 挡住）时 next_spawn 不再往后推，很快就变成过去时刻，而 deadline 取的
         * 是几个时刻里最早的那个 —— 于是 ctx_event_until() 每次一进去就发现
         * "已经超时了"，立刻返回，既不轮询也不睡，整个循环变成一个死转。
         *
         * **现在这套参数下它不会发生**，但只是个巧合：dwell 始终小于 2 倍
         * interval（1500/900 和 600/400 都是 1.5 倍），所以每次该冒新的时台上
         * 顶多剩一只，`alive < 2` 恒成立。谁把 whack_pace() 调成 dwell >= 2 倍
         * interval，死转立刻就有了 —— 而那是个看起来完全无害的数值调整。
         *
         * 在 ESP32 那版上死转只是白耗电；在这块板上要命得多：UI 线程优先级 12，
         * 空转会把 USBX(14)、舵机(16)、视频发送(18) 全饿死，现象是"玩打地鼠的
         * 时候画面停了"。参考工程同样是 `end.min(next_spawn).min(now+250ms)`，
         * 同样没有这个下限。
         *
         * 验证过：把 dwell 临时改成 4000 再拿掉这一条，sim 的空转检测立刻报
         * "转了 200001 圈而虚拟时钟一格没动"；加回来就过。 */
        uint32_t const floor_at = now + INPUT_POLL_MS;
        if (time_reached(floor_at, deadline))
        {
            deadline = floor_at;
        }

        int                 x     = 0;
        int                 y     = 0;
        input_event_t const event = ctx_event_until(p_ctx, deadline, &x, &y);

        if (ctx_switch_requested())
        {
            *p_missed = missed;
            return false;
        }

        /* 被暂停过：把所有 deadline 往后推同样长的时间，再重画。机器人说话那几
         * 秒不该算进这一局，也不该让台上的地鼠白白过期。 */
        uint32_t const paused = ctx_take_paused(p_ctx);
        if (ctx_take_dirty(p_ctx))
        {
            end        += paused;
            next_spawn += paused;
            for (uint32_t index = 0U; index < HOLES; index++)
            {
                if (live[index])
                {
                    expiry[index] += paused;
                }
            }
            ui_header(g_game_names[2]);
            ui_clear_body();
            for (uint32_t index = 0U; index < HOLES; index++)
            {
                if (live[index])
                {
                    draw_mole(index, face[index], HOLE_LIVE);
                }
                else
                {
                    draw_empty(index);
                }
            }
            /* 强制下一轮重画顶栏（秒数多半已经变了）。 */
            shown_secs = 0xFFFFFFFFU;
            continue;
        }

        /* 打地鼠认**按下**不认抬起：手指碰到就该算，等抬起会慢半拍。 */
        if (INPUT_PRESS == event)
        {
            if (rect_contains(rect_touch_area(ui_back_button()), x, y))
            {
                *p_missed = missed;
                return false;
            }
            int const index = hole_at(x, y);
            if ((index >= 0) && live[index])
            {
                score++;
                live[index] = false;
                /* 闪一下绿再清空，让孩子确认这一下是打中了。 */
                draw_mole((uint32_t) index, face[index], HOLE_HIT);
                draw_status(score, missed, shown_secs);
                ctx_sleep(p_ctx, 90U);
                draw_empty((uint32_t) index);
            }
        }
    }

    *p_score  = score;
    *p_missed = missed;
    return true;
}

void whack_play(game_ctx_t * p_ctx)
{
    ui_header(g_game_names[2]);

    for (;;)
    {
        ui_clear_body();
        for (uint32_t index = 0U; index < HOLES; index++)
        {
            draw_empty(index);
        }
        countdown(p_ctx);

        uint32_t score  = 0U;
        uint32_t missed = 0U;
        if (!run_round(p_ctx, &score, &missed))
        {
            return;
        }
        GAME_LOG("打地鼠: 打中 %u，漏掉 %u\r\n", (unsigned) score, (unsigned) missed);

        ui_banner("结束", UI_ROBOT, UI_HEADER_INK);
        result_line(score);
        ctx_settle(p_ctx);

        int x = 0;
        int y = 0;
        ctx_tap(p_ctx, &x, &y);
        if (rect_contains(rect_touch_area(ui_back_button()), x, y))
        {
            return;
        }
    }
}
