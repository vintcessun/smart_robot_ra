/* 上电自检：驱动-回读、位翻转 I2C/MDIO 扫描、时钟脚采样。见 .c 里的说明。 */
#ifndef BOARD_SELFTEST_H
#define BOARD_SELFTEST_H

void board_selftest_run(void);
void board_selftest_pins(void);
void board_selftest_i2c_bitbang(void);
void board_selftest_mdio(void);
void board_selftest_clocks(void);

#endif /* BOARD_SELFTEST_H */
