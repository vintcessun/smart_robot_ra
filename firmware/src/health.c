#include "game_prelude.h"

#include "health.h"
#include "game_port.h"

/* 定长表 + 临界区：子系统是编译期就定死的一张表，报状态发生在好几个线程里，
 * 这样最省事，也不用堆。 */
static health_entry_t s_table[HEALTH_COUNT];

static char const * const s_labels[HEALTH_COUNT] = {
    "屏幕", "触摸", "声音", "网络", "上位机", "内存", "舵机",
};

char const * health_label(health_subsystem_t which)
{
    return (which < HEALTH_COUNT) ? s_labels[which] : "";
}

void health_report(health_subsystem_t which, health_state_t state, char const * note)
{
    if (which >= HEALTH_COUNT)
    {
        return;
    }
    port_lock();
    s_table[which].state = state;
    s_table[which].note  = note;
    port_unlock();
}

void health_report_ip(health_subsystem_t which,
                      health_state_t     state,
                      char const *       note,
                      uint32_t           ip)
{
    if (which >= HEALTH_COUNT)
    {
        return;
    }
    port_lock();
    s_table[which].state = state;
    s_table[which].note  = note;
    s_table[which].ip    = ip;
    port_unlock();
}

void health_get(health_subsystem_t which, health_entry_t * p_out)
{
    if (which >= HEALTH_COUNT)
    {
        p_out->state = HEALTH_PENDING;
        p_out->note  = 0;
        p_out->ip    = 0U;
        return;
    }
    port_lock();
    *p_out = s_table[which];
    port_unlock();
}

void health_snapshot(health_entry_t * p_out)
{
    port_lock();
    for (uint32_t i = 0U; i < (uint32_t) HEALTH_COUNT; i++)
    {
        p_out[i] = s_table[i];
    }
    port_unlock();
}

bool health_has_problem(void)
{
    bool problem = false;
    port_lock();
    for (uint32_t i = 0U; i < (uint32_t) HEALTH_COUNT; i++)
    {
        if (health_is_problem(s_table[i].state))
        {
            problem = true;
            break;
        }
    }
    port_unlock();
    return problem;
}
