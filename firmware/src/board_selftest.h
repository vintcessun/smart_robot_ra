/* 上电自检：驱动-回读、位翻转 I2C/MDIO 扫描、时钟脚采样。见 .c 里的说明。 */
#ifndef BOARD_SELFTEST_H
#define BOARD_SELFTEST_H

/* 自检默认**关闭**。
 *
 * 它是为了定位"外接模块到底在不在总线上"写的，模块正常之后就该让开：
 * MCLK 起来之后那一轮会在总线上跑约 700 次位翻转 I2C 事务，而 ES8311 的原始
 * 调试代码里就写明"杜邦线上 BCLK/LRCK 一跑起来 I2C 就不可靠"——
 * 实测这轮扫描会让紧跟其后的 codec 初始化在 reg 0x02 上被 NAK。
 *
 * 下次再遇到"模块不应答"，把这个改成 1 重新烧一遍即可。 */
#ifndef BOARD_SELFTEST_ENABLE
 #define BOARD_SELFTEST_ENABLE (0)
#endif

/* 上电时跑一遍（在 mr_transport_init() 之前 —— 那之后 RMAC 会接管 P414/P415）。 */
void board_selftest_run(void);

void board_selftest_pins(void);
void board_selftest_i2c_bitbang(void);
void board_selftest_mdio(void);
void board_selftest_clocks(void);

/* MCLK（GPT2 -> P713）起来之后再跑一遍。
 *
 * 为什么要分两次：ES8311 的 I2C 状态机要靠 MCLK 才转 —— 已验证的启动顺序
 * （tmp/es8311_startup_fix/audio_service.c）就是"先只起 MCLK，再配 codec"。
 * 上电自检那一轮跑在 GPT 启动之前，那时扫不到 codec 是正常的，说明不了问题。
 * 这一轮才是判定 ES8311 在不在的那次。 */
void board_selftest_after_mclk(void);

#endif /* BOARD_SELFTEST_H */
