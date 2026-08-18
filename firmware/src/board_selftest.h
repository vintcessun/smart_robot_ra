/* 上电自检：扫 IIC2 和 MDIO 两条总线，判断外接模块在不在。见 .c 里的说明。 */
#ifndef BOARD_SELFTEST_H
#define BOARD_SELFTEST_H

void board_selftest_run(void);
void board_selftest_i2c(void);
void board_selftest_mdio(void);
void board_selftest_mdio_swap(void);

#endif /* BOARD_SELFTEST_H */
