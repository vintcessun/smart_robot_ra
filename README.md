# smart_robot on CPKHMI-RA8P1

一块 **CPKHMI-RA8P1 扩展板 V1.0**（逐飞科技，`R7KA8P1KFLCAC`，Cortex-M85，板载
SEGGER J-Link OB）+ 一台 PC 上位机。板子干四件事：USB UVC 摄像头采集、以太网推流、
ES8311 录音放音、ST7796 触摸屏；上位机是从 ESP32-S3 工程原样搬过来的 Python 服务端。

```
┌─────────────────────────────────────┐
│ CPKHMI-RA8P1（ThreadX + NetX Duo）  │
│                                     │      MR v1 / UDP
│  USB UVC 摄像头 ──► MJPEG 320x240 ──┼──► video  :8005 ──┐
│  ES8311 麦克风  ──► 16k/16bit/mono ─┼──► audio  :8016 ──┼──► PC
│  ES8311 喇叭    ◄── CMD_PLAY ───────┼◄─┐                │   192.168.1.123
│  ST7796 + GT911（可选，没接也能跑） │  └─ ctrl  :2233 ◄─┘
│                                     │      板子每 5 秒发一条 PONG 报到
│  静态 IP 192.168.1.10/24            │
└─────────────────────────────────────┘
```

## 目录

| 路径 | 是什么 |
|---|---|
| `firmware/` | RA8P1 固件（e2 studio / FSP 6.4.0 / GCC 13.2.rel1 / Azure RTOS） |
| `server/` | 上位机 Python 服务端，**代码一行没改**，只调了 `.env` |
| `tools/` | 构建、烧录、RTT 日志、板子探针、协议一致性检查 |
| `resources/`、`mtw/config/` | 服务端按仓库相对路径找的资源，位置不能挪 |
| `部分接线图/` | 实物接线照片 |

## 快速上手

### 1. 编译

```powershell
powershell -File tools\build.ps1              # 增量编译
powershell -File tools\build.ps1 -Clean       # 先 clean
powershell -File tools\build.ps1 -Regenerate  # 改了 .cproject 或增删源文件后
```

产物：`firmware\Debug\dp83848_camera_uvc.srec`（工程名还是从基座工程继承来的）。

### 2. 烧录 + 看日志

一根 USB 线接核心板的 **USB DEBUG / JDBG** 口，板载 J-Link 同时供电、调试、烧录。

```powershell
powershell -File tools\flash.ps1 -Probe   # 先确认连得上、认得出芯片
powershell -File tools\flash.ps1          # 烧最新的 .srec
powershell -File tools\rtt.ps1            # 看固件的 APP_PRINT 日志
```

### 3. 网络

PC 有线网卡设成 `192.168.1.123/24`（不用填网关），然后：

```powershell
ping 192.168.1.10
```

### 4. 先用探针判读三条通道（不用起服务端）

```powershell
python tools\mr_probe.py                     # 三条一起看
python tools\mr_probe.py --only video --show # 视频，带窗口
python tools\mr_probe.py --only audio --save mic.raw
python tools\mr_probe.py --only ctrl         # 看 PONG
python tools\mr_probe.py --ping              # 主动 PING 一下
```

判读标准：

* **video** —— seq 递增、frag 从 0 数到 frags-1、重组后能 imdecode 出图；
* **audio** —— 每秒约 50 包、payload 恰好 640 字节。存下来试听：
  `ffplay -f s16le -ar 16000 -ac 1 mic.raw`
* **ctrl** —— 每 5 秒一条 `cmd=0x84`，uptime 每次涨约 5000。

### 5. 起服务端

```powershell
cd server
uv sync
uv run robot-server
```

三个门户：仪表盘 `:8081`、Studio `:8082`、家长端 `:8083`。

> 探针和服务端**不能同时跑** —— 8005/8016/2233 三个口只能被一个进程占。

## 几条不能踩的线

### 永远不要点 "Generate Project Content"

`ra_cfg/` 和 `ra_gen/` 里的东西有一大半是**人工合并**的，`configuration.xml` 里根本
没有对应模块：以太网那一整套（rmac / layer3_switch / 自定义 DP83848 PHY / NetX Duo）、
音频（SSIE0 / IIC2 / GPT2 / DTC）、触摸屏（SCI4 SPI / SCI1 I2C）、`pin_data.c` 的
11 处引脚、`vector_data` 的 24 条中断向量 —— 点一次全没。

已经做了防护：`.project` 的 buildSpec 里那两个 `com.renesas.cdt.ddsc.contentgen.*`
builder **已经被摘掉**了，别加回去。（这不是假设 —— 第一次构建时它真的把这些全冲了，
向量表被打回 7 条，靠 git 恢复的。）

### 改了协议就跑一遍一致性检查

MR v1 的定义在两个地方各有一份，两边对不上不会报错，只会"命令发出去了、
对面按另一个含义解了"：

```powershell
python tools\check_protocol_mirror.py -v
```

30 项：包头布局、struct 格式串、16 个命令字、方向位、舵机量程、小游戏个数。

## 已知偏差和限制

| 事项 | 说明 |
|---|---|
| **采样率 15.944 kHz 不是 16 kHz**（−0.35%） | GPTCLK 300 MHz ÷49 = 6.1224 MHz MCLK，SSIE ÷12 = 510.2 kHz BCLK，÷32 = LRCK。÷49 已是最优整数解（÷48 → +1.7%，÷50 → −2.3%），而且改时钟树会让已验证的 codec 系数（REG02=0x48）失效 |
| **舵机 / 表情 / 小游戏命令收下但不执行** | 板上没有舵机；屏幕渲染这一版没做。`mr_ctrl.c` 里收到就打一行 RTT 日志 |
| **触摸屏还没接线** | 代码已合入并编译通过，但没跑过真硬件。探测不到 GT911 时 UI 线程每 10 秒重试一次，不影响音视频 |
| **摄像头固定 320×240 MJPEG** | 基座工程如此。要改分辨率得同时动 `ra_usbx_host_uvc_camera_entry.c` 的 `PIC_WIDTH/HEIGHT` 并重新评估 SRAM |
| **本机没装 Renesas Flash Programmer** | 烧录走 Keil 自带的 `JLink.exe`（它的 JLinkARM.dll 里有 R7KA8P1）。要用 RFP 的话参考工程验证过的命令在计划文档里 |
| **e2 studio 的工具链没注册** | `tools\build.ps1` 用把 GCC 放进 PATH 的办法绕过；在 IDE 里点 Build 之前要先在 Renesas Toolchain Management 里加上 `D:\Software\Arm GNU Toolchain arm-none-eabi\13.2 Rel1` |

## 线程表

ThreadX，数字越小优先级越高。

| 优先级 | 线程 | 栈 | 干什么 |
|---|---|---|---|
| 2 | NetX IP（NetX 内部建） | 4 KB | ARP / ICMP / UDP |
| 6 | `ES8311 audio` | 4 KB | SSIE0 全双工，20 ms 一块；上行 kind=2 → 8016 |
| 10 | `MR control` | 3 KB | 控制口 2233 收发 + 每 5 秒 PONG |
| 12 | `UI touch` | 6 KB | GT911 + ST7796（可缺席） |
| 14 | USBX Host UVC | 20 KB | 摄像头枚举与取帧 |
| 16 | USB FS Stream | 4 KB | 旧 CDC 通路，入口即自挂起 |
| 18 | `User Thread` | 4 KB | 整帧 MJPEG 切片 → kind=1 → 8005 |

**音频必须高于视频发送**：视频循环里用的是 `tx_thread_relinquish()`，它只让给
同优先级的就绪线程；音频要是排在下面，20 ms 的节拍会被一帧 MJPEG 的十几个分片挡住。
