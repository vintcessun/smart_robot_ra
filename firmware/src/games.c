#include "game_prelude.h"

#include "games.h"

#include "attention.h"
#include "faces_gen.h"
#include "game_port.h"
#include "game_text.h"

char const * const g_game_names[GAME_COUNT] = {
    "三子棋", "记忆翻牌", "打地鼠", "华容道",
};

/* 一张表情解开是 1200 字节。放静态不放栈上：UI 线程栈就那么大，而且**只有 UI
 * 线程会碰它** —— 所有绘制都在这一个线程里，不需要加锁。 */
static uint8_t s_face_buffer[FACE_IMAGE_BYTES];

bool game_draw_face(uint32_t index, int x, int y, uint16_t scale, uint16_t fg, uint16_t bg)
{
    uint32_t const which = (index < FACE_COUNT) ? index : (uint32_t) FACE_STARTUP;
    if (!face_decode(which, s_face_buffer))
    {
        return false;
    }
    port_bitmap_1bpp(x, y, s_face_buffer,
                     (uint16_t) FACE_WIDTH, (uint16_t) FACE_HEIGHT,
                     (uint16_t) FACE_STRIDE, scale, fg, bg);
    return true;
}

bool ctx_take_dirty(game_ctx_t * p_ctx)
{
    bool const was = p_ctx->dirty;
    p_ctx->dirty = false;
    return was;
}

bool ctx_switch_requested(void)
{
    return attention_game_pending();
}

uint32_t ctx_take_paused(game_ctx_t * p_ctx)
{
    uint32_t const was = p_ctx->paused_ms;
    p_ctx->paused_ms = 0U;
    return was;
}

/* 说话时整屏显示机器人的**表情**，不是一条写着"我先说句话"的横幅。
 *
 * 表情图本来就是满屏的（120x80 存储 x SCALE 4 = 480x320），而且模型会按情绪挑
 * （上位机的 set_face -> CMD_FACE -> attention_set_face）。孩子看到的是机器人
 * 在说话时的脸，而不是一行字。 */
static void gate_draw(game_ctx_t * p_ctx)
{
    uint8_t const face = attention_face();
    if (p_ctx->gate_drawn && (face == p_ctx->gate_face))
    {
        return;
    }
    p_ctx->gate_face  = face;
    p_ctx->gate_drawn = true;
    /* 上位机一个表情都没指定过时退回开机图，而不是留着上一屏 —— 孩子得看出
     * "机器人正在说话"这件事。 */
    (void) game_draw_face((ATTENTION_NO_FACE == face) ? (uint32_t) FACE_STARTUP : face,
                          0, 0, (uint16_t) FACE_SCALE, 0x0000U, 0xFFFFU);
}

/* 机器人正在说话就停在这儿，说完再放行。每个等输入的地方都先过这道闸。 */
static void ctx_gate(game_ctx_t * p_ctx)
{
    if (!attention_is_speaking())
    {
        return;
    }

    uint32_t const started = port_now_ms();
    GAME_LOG("games: 模型在说话，暂停\r\n");
    p_ctx->gate_drawn = false;
    while (attention_is_speaking())
    {
        gate_draw(p_ctx);
        /* 表情随时可能换，所以醒得比触摸轮询还勤一点没坏处；这里没有别的活干。 */
        port_sleep_ms(INPUT_POLL_MS);
    }
    GAME_LOG("games: 模型说完了，继续\r\n");

    /* 暂停画面盖掉了整屏，游戏得重画。同时把这段时间里压在屏上的手指吃掉，
     * 免得一恢复就误点。 */
    p_ctx->dirty      = true;
    p_ctx->paused_ms += port_now_ms() - started;
    ctx_settle(p_ctx);
}

/* 过一次闸，然后看有没有理由**别再等下去了**。有就造一个落在屏外的抬起事件让
 * 调用方立刻返回。
 *
 * 两个理由：
 *
 * 1. 闸把屏幕盖过了（说完话回来），游戏得重画自己。
 * 2. 上位机叫这块屏去开别的游戏。
 *
 * 为什么要造一个假事件：每个游戏的循环都是
 *
 *     等一次点击 -> 查 switch_requested -> 查 dirty -> 处理这次点击
 *
 * "等一次点击"那一步会一直挂着，后面三步就都到不了。表现分别是：说完话两秒了
 * 屏幕上还挂着那张脸（PC 走查第 19 张图），以及**上位机叫开游戏没反应，要孩子
 * 先碰一下屏幕才切**（真板子上抓到的：日志里 `MR ctrl: GAME 2` 收到了，却没有
 * 对应的 `games: 进入 打地鼠`）。
 *
 * 第 2 条以前一直没被发现，是因为打地鼠有计时器、本来就会定期醒来查一次 ——
 * 走查里"上位机叫回菜单"那条路走的正好是打地鼠，把毛病盖住了。参考工程也一样：
 * 它的 `tap()` 虽然会被 attention 的信号叫醒，但醒了之后 `continue` 回去接着
 * 等，并不把控制权还给游戏。
 *
 * 坐标给 (-1, -1)：所有按钮命中判定都是 rect_contains，负坐标谁都不命中，所以
 * 这个假事件在"忘了查"的路径上也不会误触发任何东西。 */
static bool wait_should_break(game_ctx_t * p_ctx, int * p_x, int * p_y)
{
    ctx_gate(p_ctx);
    if (!p_ctx->dirty && !attention_game_pending())
    {
        return false;
    }
    *p_x = -1;
    *p_y = -1;
    return true;
}

/* 读一次触摸并喂给状态机。读失败当作没有触摸 —— I2C 偶发错误不该让游戏卡死。 */
static input_event_t poll_once(game_ctx_t * p_ctx, int * p_x, int * p_y)
{
    game_touch_t data;
    if (!port_touch_read(&data))
    {
        data.count   = 0U;
        data.pressed = false;
    }
    return input_feed(&p_ctx->input, &data, p_x, p_y);
}

input_event_t ctx_event(game_ctx_t * p_ctx, int * p_x, int * p_y)
{
    for (;;)
    {
        if (wait_should_break(p_ctx, p_x, p_y))
        {
            return INPUT_RELEASE;
        }
        input_event_t const event = poll_once(p_ctx, p_x, p_y);
        if (INPUT_NONE != event)
        {
            return event;
        }
        port_sleep_ms(INPUT_POLL_MS);
    }
}

void ctx_tap(game_ctx_t * p_ctx, int * p_x, int * p_y)
{
    for (;;)
    {
        if (INPUT_RELEASE == ctx_event(p_ctx, p_x, p_y))
        {
            return;
        }
    }
}

input_event_t ctx_event_until(game_ctx_t * p_ctx, uint32_t deadline_ms, int * p_x, int * p_y)
{
    for (;;)
    {
        if (wait_should_break(p_ctx, p_x, p_y))
        {
            return INPUT_RELEASE;
        }
        if (time_reached(port_now_ms(), deadline_ms))
        {
            return INPUT_NONE;
        }
        input_event_t const event = poll_once(p_ctx, p_x, p_y);
        if (INPUT_NONE != event)
        {
            return event;
        }
        port_sleep_ms(INPUT_POLL_MS);
    }
}

bool ctx_tap_until(game_ctx_t * p_ctx, uint32_t deadline_ms, int * p_x, int * p_y)
{
    for (;;)
    {
        input_event_t const event = ctx_event_until(p_ctx, deadline_ms, p_x, p_y);
        if (INPUT_NONE == event)
        {
            return false;
        }
        if (INPUT_RELEASE == event)
        {
            return true;
        }
    }
}

void ctx_sleep(game_ctx_t * p_ctx, uint32_t ms)
{
    uint32_t const deadline = port_now_ms() + ms;
    while (!time_reached(port_now_ms(), deadline))
    {
        int x = 0;
        int y = 0;
        (void) poll_once(p_ctx, &x, &y);
        port_sleep_ms(INPUT_POLL_MS);
    }
}

void ctx_settle(game_ctx_t * p_ctx)
{
    /* 等手指抬起，但**最多等这么久**。
     *
     * 没有上限的话，触摸控制器一旦卡在"一直有手指"（GT911 偶尔会这样，尤其是屏
     * 边缘受压或者 INT 线受扰之后），整个 UI 线程就永远停在这里 —— 表现是"屏幕
     * 定住了，但网络和摄像头还在跑"，最难往触摸上想的一种现象。
     *
     * 2 秒比任何一次真实的按下都长得多；超时就当它抬起了，照样清状态。真卡住的
     * 话下一次 input_feed 会重新认出"有手指"，界面顶多多吃一次误点，不会死。 */
    uint32_t const deadline = port_now_ms() + 2000U;
    while (!time_reached(port_now_ms(), deadline))
    {
        game_touch_t data;
        if (!port_touch_read(&data))
        {
            break;
        }
        if (!(data.pressed && (0U != data.count)))
        {
            break;
        }
        int x = 0;
        int y = 0;
        (void) input_feed(&p_ctx->input, &data, &x, &y);
        port_sleep_ms(INPUT_POLL_MS);
    }
    input_reset(&p_ctx->input);
}

/* ---- 菜单 ------------------------------------------------------------- */

/* 菜单卡片的位置。2x2，卡片够大，小孩不用瞄。 */
static rect_t card_rect(uint32_t index)
{
    int const margin = 16;
    int const gap    = 14;
    int const w      = (GAME_SCREEN_W - (margin * 2) - gap) / 2;
    int const h      = (GAME_SCREEN_H - UI_HEADER_H - (margin * 2) - gap) / 2;
    int const col    = (int) (index % 2U);
    int const row    = (int) (index / 2U);
    return rect_make(margin + (col * (w + gap)),
                     UI_HEADER_H + margin + (row * (h + gap)),
                     w, h);
}

static void draw_menu(void)
{
    port_fill(0, 0, GAME_SCREEN_W, UI_HEADER_H, UI_HEADER_BG);
    text_draw_centered(GAME_SCREEN_W / 2,
                       (UI_HEADER_H / 2) - ((int) text_height(1) / 2),
                       "益智小游戏", UI_HEADER_INK, UI_HEADER_BG, 1);
    ui_clear_body();

    for (uint32_t index = 0U; index < GAME_COUNT; index++)
    {
        rect_t const   card = card_rect(index);
        uint16_t const face = g_ui_card_colors[index];
        ui_fill(card, face);

        /* 上半张画个图标，下半张写名字。图标由各游戏自己画，谁的画风谁负责。 */
        rect_t const art = rect_make(card.x, card.y + 8, card.w, card.h - 44);
        switch (index)
        {
            case 0:  ttt_icon(art, face);    break;
            case 1:  memory_icon(art, face); break;
            case 2:  whack_icon(art, face);  break;
            default: puzzle_icon(art, face); break;
        }
        text_draw_centered(rect_center_x(card), rect_bottom(card) - 34,
                           g_game_names[index], UI_HEADER_INK, face, 1);
    }
}

/* 画菜单，等孩子选一个，返回下标。
 *
 * 外层循环是给"暂停画面盖过屏幕"用的：那时候整个菜单要重画一遍。 */
static uint32_t menu(game_ctx_t * p_ctx)
{
    for (;;)
    {
        draw_menu();
        ctx_settle(p_ctx);
        for (;;)
        {
            int x = 0;
            int y = 0;
            /* 等孩子点，同时也等上位机叫。菜单上干等着的时候最可能收到
             * 「我们玩三子棋吧」，那时候没人会去碰屏幕。 */
            bool const tapped = ctx_tap_until(p_ctx, port_now_ms() + 120U, &x, &y);

            uint8_t requested = ATTENTION_NO_GAME;
            if (attention_take_game_request(&requested) && (requested < GAME_COUNT))
            {
                return requested;
            }
            if (ctx_take_dirty(p_ctx))
            {
                break;
            }
            if (!tapped)
            {
                continue;
            }
            for (uint32_t index = 0U; index < GAME_COUNT; index++)
            {
                if (rect_contains(card_rect(index), x, y))
                {
                    return index;
                }
            }
        }
    }
}

void games_run(bool touch_ok, uint64_t seed)
{
    if (!touch_ok)
    {
        /* 触摸控制器没应答。屏还是好的，所以把话写在屏上，而不是只在日志里报错
         * —— 拿着板子的人不一定开着 RTT。给的是**整页自检**而不是一句"触摸坏
         * 了"：这时候屏幕是唯一还能说话的器官，顺带把网络、声音的状态也说了。 */
        health_page_show_static();
    }

    static game_ctx_t s_ctx;
    input_reset(&s_ctx.input);
    rng_seed(&s_ctx.rng, seed);
    s_ctx.dirty      = false;
    s_ctx.paused_ms  = 0U;
    s_ctx.gate_drawn = false;

    /* 开机图之后是自检：有问题就显示给人看，没问题直接进菜单。 */
    (void) health_page_show_if_needed(&s_ctx);

    for (;;)
    {
        /* 上位机叫了就直接开那个，否则等孩子在菜单上挑。 */
        uint32_t choice;
        uint8_t  requested = ATTENTION_NO_GAME;
        if (attention_take_game_request(&requested) && (requested < GAME_COUNT))
        {
            choice = requested;
        }
        else
        {
            choice = menu(&s_ctx);
        }

        GAME_LOG("games: 进入 %s\r\n", g_game_names[choice]);
        switch (choice)
        {
            case 0:  ttt_play(&s_ctx);    break;
            case 1:  memory_play(&s_ctx); break;
            case 2:  whack_play(&s_ctx);  break;
            default: puzzle_play(&s_ctx); break;
        }
        GAME_LOG("games: 回到菜单\r\n");
    }
}
