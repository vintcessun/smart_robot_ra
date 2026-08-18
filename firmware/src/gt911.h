#ifndef GT911_H
#define GT911_H

#include <stdbool.h>
#include <stdint.h>
#include "board_config.h"

typedef struct st_gt911_data
{
    uint16_t x[GT911_MAX_TOUCH];
    uint16_t y[GT911_MAX_TOUCH];
    uint8_t count;
    bool pressed;
} gt911_data_t;

fsp_err_t gt911_init(void);
fsp_err_t gt911_read(gt911_data_t * output);

#endif
