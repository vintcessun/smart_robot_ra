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

## 屏幕上有什么

开机顺序：**三条彩条 -> TATA 开机图 -> 开机自检页（只在有问题时出现）-> 游戏菜单**。

| 屏 | 内容 |
|---|---|
| 开机自检页 | 屏幕/触摸/声音/网络/上位机/内存/舵机七行，出问题的行有浅红底。一切正常就跳过它直接进菜单；触摸坏了就永久停在这一页（那时候屏幕是唯一还能说话的器官），背光慢闪表示还活着 |
| 游戏菜单 | 2x2 四张卡片：三子棋 / 记忆翻牌 / 打地鼠 / 华容道 |
| 三子棋 | 会**故意放水**的 AI，三档难度的目标胜率 85% / 62% / 40%（是设定值，不是副产品，见 `game_ttt_ai.h` 里那个积分控制器） |
| 记忆翻牌 | 4 / 6 / 9 对牌三关 |
| 打地鼠 | 地鼠就是机器人自己那 22 张表情图；节奏跟着得分自己收紧 |
| 华容道 | "提示"是真 IDA\* 解算器，报的"最少还要 N 步"是最优解不是估计 |
| 模型说话时 | 游戏暂停，整屏画机器人的表情（上位机用 `CMD_FACE` 挑），说完自己恢复 |

上位机那三条命令：

```powershell
python tools\set_game.py 0                    # 直接开三子棋（0xFF / menu = 回菜单）
python tools\set_face.py 19 --speaking        # 换表情并让它显示出来
python tools\set_face.py --speaking-off       # 把屏幕还给游戏
```

## 界面不用板子也能验

`sim/` 把 `firmware/src/` 下**同一份 .c** 在电脑上编一遍，硬件那层换成一块内存
帧缓冲 + 虚拟时钟 + 脚本化的手指（`sim/game_port_sim.c`）。界面代码只认
`game_port.h` 那几个函数，谁偷偷 include 了 `hal_data.h`，电脑上这份就编不过。

```powershell
python tools\run_ui_sim.py             # 全跑
python tools\run_ui_sim.py --tests     # 只跑逻辑断言（几秒）
python tools\run_ui_sim.py --screens   # 只出图 -> sim\out\*.png
```

跑出来三样：

* **字表覆盖检查** —— 直接扫 .c 源码里会画到屏幕上的字符串，缺一个字就红。
  缺字在屏幕上是一个白窟窿，烧到板子上才看得见就太晚了。
* **227 条逻辑断言** —— 触摸事件层的三条坑、三子棋几千局蒙特卡洛（实测胜率
  84/62/40，对着设定的 85/62/40）、华容道 60 局照提示走到底步数分毫不差、
  打地鼠节奏单调收紧且有下限、UTF-8 解码和排版。
* **23 张截图** —— 菜单、四个游戏、说话时的表情、自检页各一张。

模拟器里还有一条**空转检测**：界面里所有的等待最后都该落到 `port_sleep_ms()`，
所以"虚拟时钟不走 = 有人在死转"。板上死转不是白耗电那么简单 —— UI 线程优先级
12，会把 USBX(14)、舵机(16)、视频发送(18) 全饿死。它抓到过一个真的，见
`docs/concurrency-audit.md` §2.4。

## 板子挂在 NAT 后面时的两条硬约束

当前拓扑里板子走一台 LW-IP303 无线转接器，而**它是 NAT 不是桥接**：板子拿到的是
`192.168.8.161`，从 PC 看过去是 `10.142.195.54`。这带来两条不能省的约束，两条都
已经固化进 `robot-server` 的启动流程，也各有一个自检钉着：

1. **上位机必须持续发 `CMD_PING`**（1 秒一个）。板子在"最近听到过上位机"之前一个
   视频包都不发（`firmware/src/mr_transport.c` 的 `pc_listening`，静默窗口 3 秒）——
   那是为了不对着没人监听的端口狂发把 NAT 映射冲掉。
   钉在 `server/mr_keepalive_smoke.py`。

2. **下行必须从 `:2233` 发出去**，不能用临时源端口。NAT 是地址+端口受限的，只有
   从板子发出去的那个「目标地址:端口」回来的包才转得进内网。用临时端口发的下行
   会被**静默丢掉** —— 本机 `sendto` 成功、日志写 `sent: True`、板子一个字节都没
   收到。启动流程里那一步是 `app._bind_downlink_source_port()`，钉不上会打一条
   warn。钉在 `server/mr_nat_downlink_smoke.py`（直接看收到那个包的源端口）。

直连或桥接的拓扑下这两条都不是必需的，但留着没坏处。

## 视频不通先看哪两个数

板子的 RTT 里：

    NETX  ... ip_rx=N ...            <- 板子收到过多少 IP 包
    UVC-HS MJPEG: 778 KB/s, 33 fps   <- 摄像头本身

`ip_rx` 不涨 = **板子一个包都没收到**，别怀疑上位机，先查网线/转接器；这时候
`UVC-HS` 那行照样正常，因为摄像头和网络没关系。两个数一起看，一眼分得开
"摄像头坏了" / "链路断了" / "上位机没发保活"。

## 已知偏差和限制

| 事项 | 说明 |
|---|---|
| **采样率 15.944 kHz 不是 16 kHz**（−0.35%） | GPTCLK 300 MHz ÷49 = 6.1224 MHz MCLK，SSIE ÷12 = 510.2 kHz BCLK，÷32 = LRCK。÷49 已是最优整数解（÷48 → +1.7%，÷50 → −2.3%），而且改时钟树会让已验证的 codec 系数（REG02=0x48）失效 |
| **音频不在这块板上** | 音频走**专用 ESP32-S3 音频板**（TCP:9100，`AUDIO_LINK=tcp`）。瑞萨这块板的 `AUDIO_SERVICE_ENABLE 0`，ES8311 代码留着没编 |
| **舵机动作有总闸** | `.env` 的 `SERVO_MOTION_ENABLED=false` 时一个动作命令都不发。闸在 `MrRobotConnection.send_servo/send_servo_frame`，模型的两个工具、Studio 关键帧、人脸跟踪自动转头全被一起挡住。**只挡动作不挡读位置** |
| **表情不再一直挂在屏上** | 屏幕现在是小游戏，表情只在模型说话时（`CMD_SPEAKING 1`）整屏出现。手工验证表情要 `python tools\set_face.py 19 --speaking` |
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
| 12 | `UI touch` | 12 KB | GT911 + ST7796：开机自检页 -> 游戏菜单 -> 四个小游戏（可缺席）|
| 14 | USBX Host UVC | 20 KB | 摄像头枚举与取帧 |
| 16 | `motion` | 2 KB | LX-16A 舵机总线（串口独占） |
| 18 | `User Thread` | 4 KB | 整帧 MJPEG 切片 → kind=1 → 8005 |

UI 线程 12 KB 是量出来的不是拍的：最深一条是华容道求提示的 IDA\* 递归 32 层
（`search()` 栈帧 96 字节 = 3 KB）。控制口每 30 秒打一行
`UI stack: 最高用过 N / 12288 字节`，实际余量看那个数。

**音频必须高于视频发送**：视频循环里用的是 `tx_thread_relinquish()`，它只让给
同优先级的就绪线程；音频要是排在下面，20 ms 的节拍会被一帧 MJPEG 的十几个分片挡住。
