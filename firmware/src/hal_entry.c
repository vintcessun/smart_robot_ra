#if 0 /* Touch/LCD application is intentionally disabled in the standalone USB-HS UVC test. */
#include "hal_data.h"
#include "app_touch_paint.h"

void hal_entry(void)
{
    fsp_err_t err = app_touch_paint_run();
    if (FSP_SUCCESS != err)
    {
        __BKPT(0);
    }

    for (;;)
    {
        R_BSP_SoftwareDelay(1000U, BSP_DELAY_UNITS_MILLISECONDS);
    }
}
#endif
