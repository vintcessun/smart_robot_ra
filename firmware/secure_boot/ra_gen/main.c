/* Minimal secure main.  All application and Ethernet code is non-secure. */
#include "bsp_api.h"

void hal_entry (void);

int main (void)
{
    hal_entry();
    return 0;
}
