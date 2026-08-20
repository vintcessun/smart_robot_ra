#include "game_prelude.h"

#include "game_input.h"

void input_reset(input_t * p_input)
{
    /* 丢掉当前这一次按下，不产生抬起事件。
     *
     * 切游戏、开新一局的时候调用：上一屏没抬完的那根手指不该在新界面上点出一
     * 下。手指还压着的话，会等它真的抬起来再重新开始计。 */
    p_input->down  = false;
    p_input->empty = (uint8_t) INPUT_RELEASE_READS;
}

input_event_t input_feed(input_t * p_input, game_touch_t const * p_data, int * p_x, int * p_y)
{
    bool const has_point = p_data->pressed && (0U != p_data->count);

    if (has_point)
    {
        int const px = (int) p_data->x[0];
        int const py = (int) p_data->y[0];

        p_input->empty = 0U;
        if (!p_input->down)
        {
            p_input->down     = true;
            p_input->x        = px;
            p_input->y        = py;
            p_input->report_x = px;
            p_input->report_y = py;
            *p_x = px;
            *p_y = py;
            return INPUT_PRESS;
        }

        int const dx    = (px > p_input->report_x) ? (px - p_input->report_x)
                                                   : (p_input->report_x - px);
        int const dy    = (py > p_input->report_y) ? (py - p_input->report_y)
                                                   : (p_input->report_y - py);
        /* 按住的位置一直更新，但只有走得够远才报事件 —— 于是抬起用的坐标始终
         * 是最新的，跟报不报拖动无关。 */
        p_input->x = px;
        p_input->y = py;
        if ((dx + dy) >= INPUT_DRAG_SLOP)
        {
            p_input->report_x = px;
            p_input->report_y = py;
            *p_x = px;
            *p_y = py;
            return INPUT_DRAG;
        }
        return INPUT_NONE;
    }

    if (!p_input->down)
    {
        return INPUT_NONE;
    }

    p_input->empty++;
    if (p_input->empty < INPUT_RELEASE_READS)
    {
        /* 还在容错窗口里，当作手指没走。 */
        return INPUT_NONE;
    }

    p_input->down = false;
    *p_x = p_input->x;
    *p_y = p_input->y;
    return INPUT_RELEASE;
}
