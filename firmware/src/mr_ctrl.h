/* MR v1 控制口（udp/2233）：收上位机命令 + 每 5 秒主动报到。
 *
 * 上位机靠 PONG 认板子（server/robot_server/boards.py）：16 秒没消息就当这块板
 * 不在，命令直接不发 —— 所以 PONG 不是可选项，没有它整条下行链路都是哑的。
 */
#ifndef MR_CTRL_H
#define MR_CTRL_H

#include "hal_data.h"

/* 建控制线程（优先级 10，栈 3 KB）并启动。必须在 mr_transport_init() 之后调用。 */
fsp_err_t mr_ctrl_start(void);

/* 线程主体，内部是死循环，不返回。一般不用直接调。 */
void mr_ctrl_run(void);

/* 把一条 0x8D SERVO_STATE 发回上位机。p_body[0] 必须已经是 MR_CMD_SERVO_STATE。
 *
 * 给 motion.c 用的：舵机线程读完一批关节的位置之后调这个。控制口的 socket 由
 * mr_transport 管着，发送是线程安全的（NetX 的 udp_socket_send 自己带锁），
 * 所以不用绕回控制线程。 */
void mr_ctrl_send_servo_state(uint8_t const * p_body, uint32_t len);

#endif /* MR_CTRL_H */
