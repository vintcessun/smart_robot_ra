#include "hal_data.h"

void hal_entry (void)
{
    /* FSP startup has configured clocks and security attribution.  Pin mux,
     * Ethernet and all application behavior belong to the non-secure image. */
    R_BSP_NonSecureEnter();

    while (1)
    {
        __WFI();
    }
}
