/* 内置表情位图（自动生成，不要手改）。
 *
 * 解出来是 1 bit/像素、行优先、MSB = 最左像素、置位 = 墨的 120x80 逻辑网格；
 * 画的时候每个逻辑像素铺成 FACE_SCALE x FACE_SCALE，正好铺满 480x320 面板。
 *
 * 存的是位级行程编码（27600 -> 4796 字节）。为什么非压不可：本机 J-Link 只能
 * 写 MRAM 的前 160 KB，见 tools/gen_faces_c.py 顶上的说明。
 */
#ifndef FACES_GEN_H
#define FACES_GEN_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define FACE_COUNT        (22U)
#define FACE_WIDTH        (120U)
#define FACE_HEIGHT       (80U)
#define FACE_SCALE        (4U)
#define FACE_STRIDE       (15U)
#define FACE_IMAGE_BYTES  (FACE_STRIDE * FACE_HEIGHT)
#define FACE_TOTAL_BITS   (FACE_WIDTH * FACE_HEIGHT)

/* 开机图排在所有表情之后，用这个下标取。 */
#define FACE_STARTUP      (FACE_COUNT)

extern char const * const g_face_names[FACE_COUNT];

/* 把第 index 张图解到 p_out（至少 FACE_IMAGE_BYTES 字节）。
 * index 取 0..FACE_COUNT，其中 FACE_STARTUP 是开机图。失败返回 false。 */
bool face_decode(uint32_t index, uint8_t * p_out);

#endif /* FACES_GEN_H */
