/* 每个界面/游戏的 .c **第一行**都 include 这个。里面只有两条编译指示。
 *
 * 1. `-Os`。工程整体是 `-O2`，因为视频那条路（USB 等时传输 -> 乒乓缓冲 ->
 *    分片 -> NetX）是实打实的热路径。界面不是：一次全屏填充 480x320x2 = 300 KB
 *    走 8.93 MHz 的 SPI 要 275 ms，那 275 ms 里 CPU 是让出去的，指令怎么排都
 *    看不出差别。而 flash 是**紧的** —— 本机 J-Link 只能写 MRAM 的前 160 KB
 *    （见 tools/flash.ps1），整套界面二十来 KB，`-Os` 能省下一两 KB。
 *
 *    只在新文件上加 `-Os`、不动全局，是因为动全局就动了视频那条已经调通的路，
 *    而那条路的问题（USB 块池线性泄漏）查过好几轮，不值得为一两 KB 再搅一次。
 *
 * 2. 关掉 `-Waggregate-return`。工程的编译参数里开着它，而界面代码到处传
 *    `rect_t`（一个矩形四个 int）。这条警告是 K&R 时代的遗物 —— 那时候结构体
 *    返回值的 ABI 各家不一样，现在 AAPCS 定得清清楚楚。为了绕开它把每个
 *    `rect_make()` 改成填出参，只会让版面代码难读一倍。
 */
#ifndef GAME_PRELUDE_H
#define GAME_PRELUDE_H

#if defined(__GNUC__) && !defined(GAME_HOST_BUILD)
 #pragma GCC optimize("Os")
#endif

#if defined(__GNUC__)
 #pragma GCC diagnostic ignored "-Waggregate-return"
#endif

#endif /* GAME_PRELUDE_H */
