#include "game_prelude.h"

#include "attention.h"

/* 说话状态。写者只有控制线程。 */
static volatile uint32_t s_speaking;

/* 表情下标。写者只有控制线程。 */
static volatile uint32_t s_face = ATTENTION_NO_FACE;

/* 开游戏请求：高 24 位是自增序号，低 8 位是下标。写者只有控制线程。
 * 序号从 1 开始，所以上电时 request(0) != taken(0) 不成立，不会误认为有请求。 */
static volatile uint32_t s_game_request;

/* UI 线程处理到哪一条了。写者只有 UI 线程。 */
static volatile uint32_t s_game_taken;

/* 控制线程私有的序号发生器。 */
static uint32_t s_game_seq;

/* 任何一个状态变了就 +1。写者只有控制线程。 */
static volatile uint32_t s_generation;

void attention_set_speaking(bool speaking)
{
    uint32_t const value = speaking ? 1U : 0U;
    if (s_speaking != value)
    {
        s_speaking = value;
        s_generation++;
    }
}

void attention_set_face(uint8_t index)
{
    if (s_face != (uint32_t) index)
    {
        s_face = (uint32_t) index;
        s_generation++;
    }
}

void attention_request_game(uint8_t index)
{
    /* 序号只用 24 位，回绕之后仍然只要求"和 taken 不同"，所以回绕无害。
     * 唯一的坏情况是恰好绕回 taken 那一条 —— 那要 1600 万条命令不被处理，
     * 而 UI 线程每 10 ms 就取一次。 */
    s_game_seq     = (s_game_seq + 1U) & 0x00FFFFFFU;
    s_game_request = (s_game_seq << 8) | (uint32_t) index;
    s_generation++;
}

bool attention_is_speaking(void)
{
    return 0U != s_speaking;
}

uint8_t attention_face(void)
{
    return (uint8_t) s_face;
}

bool attention_game_pending(void)
{
    return s_game_request != s_game_taken;
}

bool attention_take_game_request(uint8_t * p_index)
{
    uint32_t const request = s_game_request;
    if (request == s_game_taken)
    {
        return false;
    }
    s_game_taken = request;
    *p_index     = (uint8_t) (request & 0xFFU);
    return true;
}

uint32_t attention_generation(void)
{
    return s_generation;
}
