/* 触摸屏线程。屏幕没接就自己让开，不影响音视频，见 .c 里的说明。 */
#ifndef UI_THREAD_ENTRY_H
#define UI_THREAD_ENTRY_H

#include "hal_data.h"

/* 建 UI 线程（优先级 12，栈 6 KB）并启动。 */
fsp_err_t ui_thread_start(void);

#endif /* UI_THREAD_ENTRY_H */
