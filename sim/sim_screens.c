/* 在电脑上把整套界面走一遍，每个画面存一张图。
 *
 * 这是"没有板子也能验收界面"的那一半（另一半是 sim/test_games.c，查逻辑）。
 * 跑完 sim/out/ 下会有十几张 PNG，菜单、四个游戏、说话时的表情、开机自检页各
 * 一张，人扫一眼就知道版面对不对 —— 比烧一次板子再拿手机拍屏幕快得多。
 *
 * 每个场景都是一次独立的 sim_run()：games_run() 从头跑（自检页 -> 菜单），要进
 * 哪个游戏就在 t=0 发一条"上位机叫开游戏"的请求。所以这些脚本**同时也在测
 * CMD_GAME 那条路** —— 不是绕开菜单作弊，是走的真实入口。
 */
#include "game_port_sim.h"

#include "attention.h"
#include "games.h"
#include "health.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define SCRIPT(name) static sim_action_t const name[]
#define COUNT_OF(a)  (sizeof(a) / sizeof((a)[0]))

/* ---- 版面上的关键坐标（跟各游戏里的常量对齐，改版面记得回来改） ---- */

/* 菜单 2x2 卡片的中心。margin 16 / gap 14 / 卡片 217x117。 */
#define CARD0_X (124)
#define CARD0_Y (114)
#define CARD1_X (355)
#define CARD1_Y (114)
#define CARD2_X (124)
#define CARD2_Y (245)
#define CARD3_X (355)
#define CARD3_Y (245)

/* 返回按钮 rect(6,5,76,30) 的中心。 */
#define BACK_X (44)
#define BACK_Y (20)

static int s_failures;

static void check(bool ok, char const * what)
{
    if (!ok)
    {
        (void) printf("  [X] %s\n", what);
        s_failures++;
    }
    else
    {
        (void) printf("  [v] %s\n", what);
    }
}

static void entry_games(void)
{
    games_run(true, 0x0123456789ABCDEFULL);
}

static void entry_health_static(void)
{
    health_page_show_static();
}

/* ---- 场景 1：菜单 ------------------------------------------------------ */

SCRIPT(s_menu) = {
    {600U, SIM_SHOT, 0, 0, "01-menu"},
};

/* ---- 场景 2：三子棋 ---------------------------------------------------- */

/* 棋盘 BOARD_X 24 / BOARD_Y 56 / CELL 80，格子中心 = 24+80c+40, 56+80r+40。 */
#define TTT_CELL_X(c) (24 + (80 * (c)) + 40)
#define TTT_CELL_Y(r) (56 + (80 * (r)) + 40)
/* 难度按钮 rect(280,186,192,46)、重来按钮 rect(280,244,192,46) 的中心。 */
#define TTT_LEVEL_X  (376)
#define TTT_LEVEL_Y  (209)

SCRIPT(s_ttt) = {
    {0U, SIM_GAME, 0, 0, NULL},
    {900U, SIM_SHOT, 0, 0, "02-tictactoe"},
    /* 孩子占中间。机器人"想" 420 ms 再落子。 */
    {1100U, SIM_TAP, TTT_CELL_X(1), TTT_CELL_Y(1), NULL},
    {2200U, SIM_SHOT, 0, 0, "03-tictactoe-after-move"},
    /* 换难度：按钮颜色和字都该变。 */
    {2400U, SIM_TAP, TTT_LEVEL_X, TTT_LEVEL_Y, NULL},
    {2900U, SIM_SHOT, 0, 0, "04-tictactoe-level"},
    /* 再下几手，把一局走到底，看胜负横幅。 */
    {3100U, SIM_TAP, TTT_CELL_X(0), TTT_CELL_Y(0), NULL},
    {4000U, SIM_TAP, TTT_CELL_X(2), TTT_CELL_Y(2), NULL},
    {4900U, SIM_TAP, TTT_CELL_X(0), TTT_CELL_Y(1), NULL},
    {5800U, SIM_TAP, TTT_CELL_X(2), TTT_CELL_Y(0), NULL},
    {6700U, SIM_TAP, TTT_CELL_X(0), TTT_CELL_Y(2), NULL},
    {7600U, SIM_TAP, TTT_CELL_X(1), TTT_CELL_Y(0), NULL},
    {8500U, SIM_SHOT, 0, 0, "05-tictactoe-endgame"},
};

/* ---- 场景 3：记忆翻牌 -------------------------------------------------- */

/* 第一关 8 张牌，4 列 2 行；牌桌 (8,46,464,266)、gap 8、牌 106x121。 */
#define MEM_CARD_X(c) (8 + 8 + ((c) * (106 + 8)) + 53)
#define MEM_CARD_Y(r) (46 + 8 + ((r) * (121 + 8)) + 60)

SCRIPT(s_memory) = {
    {0U, SIM_GAME, 1, 0, NULL},
    {900U, SIM_SHOT, 0, 0, "06-memory"},
    {1100U, SIM_TAP, MEM_CARD_X(0), MEM_CARD_Y(0), NULL},
    {1400U, SIM_SHOT, 0, 0, "07-memory-one-open"},
    {1600U, SIM_TAP, MEM_CARD_X(1), MEM_CARD_Y(0), NULL},
    {1800U, SIM_SHOT, 0, 0, "08-memory-two-open"},
    {3000U, SIM_TAP, MEM_CARD_X(2), MEM_CARD_Y(0), NULL},
    {3400U, SIM_TAP, MEM_CARD_X(3), MEM_CARD_Y(0), NULL},
    {4600U, SIM_SHOT, 0, 0, "09-memory-more"},
};

/* ---- 场景 4：打地鼠 ---------------------------------------------------- */

/* 洞 3x2；牌桌同上，洞 144x121。 */
#define HOLE_X(c) (8 + 8 + ((c) * (144 + 8)) + 72)
#define HOLE_Y(r) (46 + 8 + ((r) * (121 + 8)) + 60)

SCRIPT(s_whack) = {
    {0U, SIM_GAME, 2, 0, NULL},
    {700U, SIM_SHOT, 0, 0, "10-whack-ready"},
    {2200U, SIM_SHOT, 0, 0, "11-whack-playing"},
    /* 挨个洞戳一遍，总能戳中几只。 */
    {2400U, SIM_TAP, HOLE_X(0), HOLE_Y(0), NULL},
    {2900U, SIM_TAP, HOLE_X(1), HOLE_Y(0), NULL},
    {3400U, SIM_TAP, HOLE_X(2), HOLE_Y(0), NULL},
    {3900U, SIM_TAP, HOLE_X(0), HOLE_Y(1), NULL},
    {4400U, SIM_TAP, HOLE_X(1), HOLE_Y(1), NULL},
    {4900U, SIM_TAP, HOLE_X(2), HOLE_Y(1), NULL},
    {5400U, SIM_SHOT, 0, 0, "12-whack-score"},
};

/* ---- 场景 5：华容道 ---------------------------------------------------- */

/* 棋盘 BOARD_X 30 / BOARD_Y 50 / CELL 84。 */
#define PZ_TILE_X(c) (30 + (84 * (c)) + 42)
#define PZ_TILE_Y(r) (50 + (84 * (r)) + 42)
/* 提示按钮 rect(296,132,176,50) 的中心。 */
#define PZ_HINT_X (384)
#define PZ_HINT_Y (157)

SCRIPT(s_puzzle) = {
    {0U, SIM_GAME, 3, 0, NULL},
    {900U, SIM_SHOT, 0, 0, "13-puzzle"},
    /* 点一格试试整排推动。 */
    {1100U, SIM_TAP, PZ_TILE_X(1), PZ_TILE_Y(2), NULL},
    {1500U, SIM_SHOT, 0, 0, "14-puzzle-after-tap"},
    /* 求提示：那一格会闪三下，同时侧栏出现"最少 N 步"。 */
    {1700U, SIM_TAP, PZ_HINT_X, PZ_HINT_Y, NULL},
    {2100U, SIM_SHOT, 0, 0, "15-puzzle-hint"},
};

/* ---- 场景 6：模型说话时整屏换成表情 ------------------------------------ */

SCRIPT(s_speaking) = {
    {0U, SIM_GAME, 0, 0, NULL},
    {900U, SIM_SHOT, 0, 0, "16-before-speaking"},
    {1000U, SIM_FACE, 19, 0, NULL},      /* 19 = smile */
    {1000U, SIM_SPEAKING, 1, 0, NULL},
    {1400U, SIM_SHOT, 0, 0, "17-speaking-face"},
    {1600U, SIM_FACE, 3, 0, NULL},       /* 3 = angry，说话中途换表情 */
    {2000U, SIM_SHOT, 0, 0, "18-speaking-face-changed"},
    {2200U, SIM_SPEAKING, 0, 0, NULL},
    {2800U, SIM_SHOT, 0, 0, "19-after-speaking"},
};

/* ---- 场景 7：开机自检页 ------------------------------------------------ */

SCRIPT(s_health) = {
    {900U, SIM_SHOT, 0, 0, "20-health-page"},
};

SCRIPT(s_health_static) = {
    {900U, SIM_SHOT, 0, 0, "21-health-static"},
};

/* ---- 上位机叫"回菜单" -------------------------------------------------- */

SCRIPT(s_back_to_menu) = {
    {0U, SIM_GAME, 2, 0, NULL},          /* 先进打地鼠 */
    {2000U, SIM_SHOT, 0, 0, "22-in-game"},
    {2200U, SIM_GAME, 0xFF, 0, NULL},    /* MR_GAME_MENU：退回菜单 */
    {3000U, SIM_SHOT, 0, 0, "23-back-to-menu"},
};

/* ---- 场景 10：游戏正开着的时候上位机叫开**另一个**游戏 ----------------
 *
 * 这一条是真板子上抓出来的：日志里 `MR ctrl: GAME 2` 收到了，却没有对应的
 * `games: 进入 打地鼠` —— 因为三子棋那时候正挂在"等一次点击"上，而
 * ctx_switch_requested() 是在拿到点击**之后**才查的。要孩子先碰一下屏幕，
 * 上位机的命令才生效。
 *
 * 用三子棋起头是关键：打地鼠有计时器，本来就会定期醒来查一次，所以场景 7 那条
 * 路一直是过的，把这个毛病盖住了。 */
SCRIPT(s_switch_in_game) = {
    {0U, SIM_GAME, 0, 0, NULL},          /* 三子棋（阻塞在等点击上） */
    {900U, SIM_SHOT, 0, 0, "24-before-switch"},
    {1200U, SIM_GAME, 1, 0, NULL},       /* 不碰屏幕，直接叫开记忆翻牌 */
    {2400U, SIM_SHOT, 0, 0, "25-switched"},
};

int main(int argc, char ** argv)
{
    if (argc > 1)
    {
        sim_set_output_dir(argv[1]);
    }

    (void) printf("== 界面走查 ==\n");

    /* 一切正常时**不该**出现自检页 —— 直接进菜单。 */
    health_report(HEALTH_DISPLAY, HEALTH_OK, NULL);
    health_report(HEALTH_TOUCH, HEALTH_OK, NULL);

    (void) printf("场景 1：菜单\n");
    (void) sim_run(entry_games, s_menu, COUNT_OF(s_menu), 1200U);
    check(sim_pixel(5, 5) == (uint16_t) UI_HEADER_BG, "菜单顶上是标题栏底色");
    check(sim_pixel(240, 300) != (uint16_t) UI_HEADER_BG, "正文区不是标题栏底色");

    (void) printf("场景 2：三子棋\n");
    (void) sim_run(entry_games, s_ttt, COUNT_OF(s_ttt), 9000U);

    (void) printf("场景 3：记忆翻牌\n");
    (void) sim_run(entry_games, s_memory, COUNT_OF(s_memory), 5000U);

    (void) printf("场景 4：打地鼠\n");
    (void) sim_run(entry_games, s_whack, COUNT_OF(s_whack), 5800U);

    (void) printf("场景 5：华容道\n");
    (void) sim_run(entry_games, s_puzzle, COUNT_OF(s_puzzle), 2500U);

    (void) printf("场景 6：说话时的表情\n");
    (void) sim_run(entry_games, s_speaking, COUNT_OF(s_speaking), 3200U);
    check(!attention_is_speaking(), "说完之后 speaking 已经清掉");

    (void) printf("场景 7：上位机叫回菜单\n");
    (void) sim_run(entry_games, s_back_to_menu, COUNT_OF(s_back_to_menu), 3400U);
    check(sim_pixel(5, 5) == (uint16_t) UI_HEADER_BG, "回到菜单了");

    (void) printf("场景 10：游戏里切到另一个游戏（不碰屏幕）\n");
    (void) sim_run(entry_games, s_switch_in_game, COUNT_OF(s_switch_in_game), 2600U);
    /* 记忆翻牌的牌背是这个蓝。取牌 0 内部一点、避开 2 像素的边框和居中的"?"。
     * 三子棋那一屏这个位置是米白的正文底色，混不了。 */
    check(sim_pixel(MEM_CARD_X(0) - 33, MEM_CARD_Y(0) - 40) == (uint16_t) UI_RGB(84, 132, 190),
          "上位机在游戏里叫开别的游戏，不用碰屏幕就切过去了");

    (void) printf("场景 8：开机自检页（有问题时才出现）\n");
    health_report(HEALTH_TOUCH, HEALTH_WARN, "没有响应");
    health_report_ip(HEALTH_NETWORK, HEALTH_OK, NULL, 0x0A8EC33CU); /* 10.142.195.60 */
    health_report_ip(HEALTH_SERVER, HEALTH_OK, NULL, 0x0A8EC322U);  /* 10.142.195.34 */
    health_report(HEALTH_AUDIO, HEALTH_FAIL, "没有应答");
    health_report(HEALTH_SERVO, HEALTH_OK, NULL);
    (void) sim_run(entry_games, s_health, COUNT_OF(s_health), 1200U);

    (void) printf("场景 9：没有触摸时停在自检页\n");
    health_report(HEALTH_TOUCH, HEALTH_FAIL, "没有响应");
    (void) sim_run(entry_health_static, s_health_static, COUNT_OF(s_health_static), 1200U);

    (void) printf("\n%s（%d 条断言没过）\n", (0 == s_failures) ? "界面走查通过" : "界面走查有问题",
                  s_failures);
    return (0 == s_failures) ? EXIT_SUCCESS : EXIT_FAILURE;
}
