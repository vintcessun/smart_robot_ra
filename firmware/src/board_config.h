#ifndef BOARD_CONFIG_H
#define BOARD_CONFIG_H

#include "hal_data.h"
#include "touch_data.h"

#define LCD_ORIENTATION                 (2)

#if (LCD_ORIENTATION == 0) || (LCD_ORIENTATION == 1)
 #define LCD_H_RES                      (320U)
 #define LCD_V_RES                      (480U)
#else
 #define LCD_H_RES                      (480U)
 #define LCD_V_RES                      (320U)
#endif

#define CTP_SHARE_LCD_RST               (1)
/* Use P006 during reset for GT911 address selection, then as an input. */
#define GT911_USE_INT_PIN               (1)
#define LCD_USE_BLK_PIN                 (0)

#define LCD_SPI_INSTANCE                g_sci_spi4
#define TOUCH_I2C_INSTANCE              g_i2c1

#define PIN_LCD_RST                     BSP_IO_PORT_05_PIN_11
#define PIN_LCD_DC                      BSP_IO_PORT_04_PIN_02
#define PIN_LCD_CS                      BSP_IO_PORT_05_PIN_15
#if LCD_USE_BLK_PIN
 #define PIN_LCD_BLK                    BSP_IO_PORT_00_PIN_00
#endif
#if GT911_USE_INT_PIN
 #define PIN_CTP_INT                    BSP_IO_PORT_00_PIN_06
#endif

#if CTP_SHARE_LCD_RST
 #define PIN_CTP_RST                    PIN_LCD_RST
#else
 /* Change this to the separately wired CTP_RST pin. */
 #define PIN_CTP_RST                    BSP_IO_PORT_04_PIN_10
#endif

#define GT911_PRIMARY_ADDR              (0x5DU)
#define GT911_ALTERNATE_ADDR            (0x14U)
#define GT911_MAX_TOUCH                 (5U)

#define LCD_SPI_TIMEOUT_MS              (250U)
#define TOUCH_I2C_TIMEOUT_MS            (100U)

#endif
