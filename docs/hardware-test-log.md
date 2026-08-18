# 真机测试记录（2026-08-19）

板子：CPKHMI-RA8P1 V1.0，J-Link OB S/N `1087418902`，只接 JDBG 一根 USB 线供电+调试。
固件：`firmware/Debug/dp83848_camera_uvc.srec`（本仓库 commit `7d3b0fe` 之后）。

## 结论一句话

**板载和 USB 那条链路全通；两个外接跳线模块（DP83848、ES8311）在总线层面完全不应答。**
后者不是移植引入的 —— 烧回原厂那份已知能工作的固件，症状一模一样。

---

## 一、已在真机上验证通过

| 项 | 证据 |
|---|---|
| 构建（Debug + Release） | 0 errors，39 warnings 全在 FSP/厂商代码里，我们写的代码 0 warning |
| 烧录 | J-Link，器件名 **`R7KA8P1KF_CPU0`**（不是完整型号 `R7KA8P1KFLCAC`，Keil 那份 JLink 只认前者）。149504 字节写入 + 校验通过 |
| RTT 日志 | `tools\rtt.ps1` 走 RTT telnet，正常 |
| USB UVC 摄像头 | `UVC-HS MJPEG: 476~762 KB/s, 99 fps, 320x240`，枚举出 7 种分辨率 |
| MJPEG 乒乓缓冲 | `bridge_drop=0` |
| MR v1 视频发送 | `sent=6467 failed=0 skipped=0 oversize=0`，分片和 seq 逻辑跑满几千帧无异常 |
| 控制线程 | `MR ctrl: 监听 udp/2233，每 5 秒发一次 PONG`，`rx=0 dropped=0 unknown=0` |
| 触摸屏缺席的降级 | `GT911 没有应答 0x14` → UI 线程每 10 秒重试，视频计数**完全不受影响**（设计如此，屏幕确实没接） |
| 引脚复用（读硅片寄存器核实，不是看代码） | P708/P709 PFS `0x07010402` → PMR=1、PSEL=0x07（IIC2）✓<br>P713 PFS `0x03010400` → PMR=1、PSEL=0x03（GPT）✓<br>P206 `0x17010C00` / P905 `0x17010C02` → RMII ✓ |
| 主栈 | 0x800，音频 ISR 的中转缓冲已挪出栈 |

## 二、被硬件挡住、且已证明不是移植问题

### DP83848 以太网

| 测的什么 | 结果 |
|---|---|
| 位翻转 MDIO 扫全部 32 个 PHY 地址 | **一个都没有** |
| 把 MDIO/MDC 角色对调再扫一遍（软件模拟接反） | **还是一个都没有** → 排除接反 |
| P905 (REF50CK) 连采 8 次 | `0,1,1,0,1,1,0,1` → **50 MHz 参考时钟在跳** |
| P206 (CRS_DV)、P906/P907 (RXD0/1) | 恒 `0` |
| P414 (MDIO) 电平 | 恒 `1`（线上有上拉） |
| PC 有线网卡 | `Status: Disconnected, LinkSpeed: 0 bps` |
| **烧回原厂 `others\dp83848_camera_uvc\Debug\*.srec`** | **`DP83848 MDIO probe failed ... ID=FFFF:FFFF`，与我们的固件完全一致** |

**读法**：模块有电、晶振在跑、和 MCU 共地良好（否则 P905 上不会有干净的时钟），
MCU 侧引脚复用也对。但 PHY 在 MDIO 上完全哑、RJ45 侧也没有链路。

**剩下的嫌疑**（按可能性排序）：
1. 模块的 **MDIO / MDC 两根杜邦线没插牢**（P2-5→P414、P2-6→P415）；
2. 模块的 **RESET（P3）被拉低**，PHY 一直在复位里 —— 板载 10 kΩ 上拉失效或被别的线碰到。
   PHY 在复位状态下：MDIO 不响应、不自协商（PC 网口就是黑的），但模块上那颗
   独立的 50 MHz 晶振照样输出 —— **和实测现象完全吻合，这是当前最像的一个**；
3. RJ45 到 PC 的网线没插到位（PC 网口显示 Disconnected 也符合）。

### ES8311 音频

| 测的什么 | 结果 |
|---|---|
| IIC2 扫全部 112 个 7 位地址（0x08..0x77） | **一个器件都没有** |
| 板上诊断数组 `g_es8311_diag` | `[0]=0xE2`（codec 初始化失败）、`[1]=0x001F`（**第一条写 reg0x00=0x1F 就被 NAK**）、`[2]=0x12` = `FSP_ERR_ABORTED` |
| MCU 侧引脚 | P708/P709 已是 IIC2 外设模式、两根线空闲都是高；P713 已是 GPT（MCLK） |

**读法**：MCU 这边全对，总线上就是没有器件。

**要查的**：模块 10 pin 排针的 **8=VCC3V3 和 9=VCC5V 是不是两根都接了**（WeAct 这块板
两路都要）、10=GND 有没有共地、1=SDA→P708 和 2=SCL→P709 有没有插反或松动。

---

## 三、复现这些测试的命令

```powershell
powershell -File tools\build.ps1                  # 编译
powershell -File tools\flash.ps1 -Probe           # 只连一下，确认认得出 Cortex-M85
powershell -File tools\flash.ps1                  # 烧录
powershell -File tools\rtt.ps1 -Seconds 20        # 看日志，开头就是自检结果
```

外接模块接好之后，自检那几行应该变成：

```
[自检]   PHY 3: ID=2000:5c90  <- DP83848
[自检]   0x18 有应答  <- ES8311 (CE 低)
```

看到这两行再往下测端到端：

```powershell
python tools\mr_probe.py --only ctrl      # 先看 PONG，最省事
python tools\mr_probe.py --only video --show
python tools\mr_probe.py --only audio --save mic.raw
```

PC 有线网卡要设成 `192.168.1.123/24`（现在是没有地址的 169.254 自动地址）。
