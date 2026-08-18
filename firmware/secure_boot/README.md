# RA8P1 + Waveshare DP83848 RMII test

This is a standalone FSP 6.4.0 hardware-validation project. It brings up the
RA8P1 RMAC through the Waveshare DP83848 board, verifies the PHY over MDIO, and
then requests an IPv4 address by DHCP using NetX Duo.

## Wiring

Power both boards at 3.3 V logic level and connect all grounds together.

| Waveshare P2 | Signal | RA8P1 pin / FSP function |
|---|---|---|
| 1, 2 | 3.3V | 3.3V |
| 3, 4 | GND | GND |
| 5 | MDIO | P414 / ET1_MDIO |
| 6 | MDC | P415 / ET1_MDC |
| 7 | OSCIN (50 MHz output from module) | P905 / RMII1_REF50CK |
| 8 | CRS_DV | P206 / RMII1_CRS_DV |
| 9 | RXD0 | P906 / RMII1_RXD0 |
| 10 | RXD1 | P907 / RMII1_RXD1 |
| 11 | TX_EN | P310 / RMII1_TX_EN |
| 12 | TXD0 | P307 / RMII1_TXD0 |
| 13 | TXD1 | P306 / RMII1_TXD1 |
| 14-20 | NC | Do not connect |

P3 RESET may be left unconnected for this first test. The Waveshare board has
an onboard 10 kOhm pull-up. Do not connect RESET directly to 3.3 V if firmware
control may be added later.

Connect the module RJ45 socket to a router LAN port. Use a normal straight
Ethernet cable; RMII TX/RX signals between MAC and PHY are connected by name and
are not crossed.

## What was added

- RMAC/RMII1 pin configuration for the wiring above.
- DP83848 custom PHY initialization. Register RBR (0x17) is set to RMII mode,
  RMII revision 1.2.
- DP83848 PHY-ID check: PHYIDR1 = 0x2000 and PHYIDR2 model bits = 0x5C90.
- A startup MDIO diagnostic before waiting for link and DHCP.
- FSP 6.4.0 `r_rmac_phy` custom-callback member-name correction. Preserve the
  local changes in `ra/fsp/src/r_rmac_phy/r_rmac_phy.c` if code is regenerated.

The PHY address is configured as 0, matching the Waveshare module straps.
The 50 MHz clock is supplied by the module to RA8P1.

## Build and flash

Import this directory as an existing project in e2 studio/FSP 6.4.0 and build
the Debug configuration. The already verified image is:

`Debug/CPKHMI_RA8P1_DP83848_RMII_TEST.hex`

Flash that image with e2 studio or Renesas Flash Programmer. The similarly
named vendor example image, if present outside `Debug`, is not this firmware.

## Expected RTT output

Open J-Link RTT Viewer, channel 0, reset the board, and look for a line similar
to:

```text
DP83848: ID1=0x2000 ID2=0x5c9x BMSR=0x.... RBR=0x0021
```

The low nibble of ID2 is the silicon revision and may vary. RBR bit 5 must be
set. With the RJ45 cable connected to a DHCP-enabled router, the example then
reports link-up and the assigned IPv4 address.

If ID1/ID2 read as `0xffff` or `0x0000`, first check 3.3 V, common ground,
MDIO/MDC, and PHY address. If the ID is correct but link never comes up, check
the 50 MHz clock at P2-7/P905 and the RJ45 cable/router port.
