# RA8P1 + USBHS UVC + DP83848

该工程将 CPKHMI-RA8P1 的 USBHS UVC 摄像头采集与 DP83848/NetX Duo 合并：

- USBHS Host 采集 UVC MJPEG，固定为 640 × 480、目标 25 fps。
- RA8P1 使用临时静态地址 `192.168.1.10/24`，响应 ICMP Ping。
- 完整 JPEG 被分成最多 1400 字节的 UDP 数据块，发往电脑 `192.168.1.123:50000`。
- 当前微雪 DP83848 模块的实测 Clause-22 PHY 地址为 `3`（ID `2000:5C90`）。
- 电脑脚本重新组帧并通过 OpenCV 显示实时画面。
- 工程采用 Flat 单工程结构，USB、摄像头、DP83848、NetX Duo 和应用代码生成一个固件镜像。

## 接线

摄像头接板上的 USBHS Host Type-C 口，JDBG 接电脑用于供电、烧录和 RTT。DP83848 模块 P2 接线如下，两块板必须共地并使用 3.3 V 逻辑：

| Waveshare P2 | 信号 | RA8P1 引脚 / FSP 功能 |
|---|---|---|
| 1、2 | 3.3 V | 3.3 V |
| 3、4 | GND | GND |
| 5 | MDIO | P414 / ET1_MDIO |
| 6 | MDC | P415 / ET1_MDC |
| 7 | OSCIN，模块输出 50 MHz | P905 / RMII1_REF50CK |
| 8 | CRS_DV | P206 / RMII1_CRS_DV |
| 9 | RXD0 | P906 / RMII1_RXD0 |
| 10 | RXD1 | P907 / RMII1_RXD1 |
| 11 | TX_EN | P310 / RMII1_TX_EN |
| 12 | TXD0 | P307 / RMII1_TXD0 |
| 13 | TXD1 | P306 / RMII1_TXD1 |
| 14–20 | NC | 不接 |

P3 RESET 可以不接，模块板上已有 10 kΩ 上拉。模块 RJ45 用普通网线直接连接电脑当前配置为 `192.168.1.123/24` 的以太网口；RMII 侧 TX/RX 按同名信号连接，不交叉。

## 编译与烧录

根目录是 Flat 应用工程，编译输出：

- `Debug/dp83848_camera_uvc.elf`
- `Debug/dp83848_camera_uvc.hex`
- `Debug/dp83848_camera_uvc.srec`

烧录时只需写入 `Debug/dp83848_camera_uvc.hex`，不需要配套 Secure 子工程。

当前工程基于 FSP 6.4.0、GCC Arm Embedded 13.2.Rel1。网络源码和构建片段已经人工整合；不要直接点击 **Generate Project Content** 覆盖生成文件，否则需要重新合并 NetX Duo、RMAC、DP83848 定制 PHY 和中断向量。

## Ping 和摄像头显示

电脑有线网卡保持 `192.168.1.123/24`，无需默认网关。烧录并复位后：

```powershell
ping 192.168.1.10
```

首次运行电脑接收端：

```powershell
python -m pip install -r pc_receiver\requirements.txt
python pc_receiver\receive_mjpeg_udp.py
```

如果 Windows 防火墙弹窗，应允许 Python 在专用网络接收 UDP。窗口中按 `Q` 或 `Esc` 退出；保存最近完整 JPEG 可使用：

```powershell
python pc_receiver\receive_mjpeg_udp.py --save latest.jpg
```

RTT 正常日志包含 DP83848 ID、静态 IP，以及每秒发送帧数、失败帧数和采集缓冲丢帧数。若 PHY ID 是 `ffff`/`0000`，检查 3.3 V、共地、MDIO/MDC 和 PHY 地址；ID 正确但无链路时，检查 P2-7 到 P905 的 50 MHz 时钟与 RJ45 链路灯。
