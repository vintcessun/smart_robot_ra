#include "ra8p1_touch_port.h"
#include "board_config.h"
#include "tx_api.h"

/* 原工程是裸机 while(1)，等传输完成靠 5 us 量子的忙等自旋（见下面 wait_flag
 * 的原注释）。搬进 ThreadX 之后那样写会以 UI 线程的优先级独占 CPU —— 一次全屏
 * 填充 480*320*2 = 300 KB @8.93 MHz 要 275 ms，这 275 ms 里视频和音频全被饿死。
 * 所以改成信号量：回调里 put，线程里 get，等待期间 CPU 让出去。
 *
 * SPI 和 I2C 各一个信号量，初值 0；只有 UI 线程一个消费者。 */
static TX_SEMAPHORE s_spi_sem;
static TX_SEMAPHORE s_i2c_sem;
static bool s_sem_ready;
static volatile bool s_spi_error;
static volatile bool s_i2c_error;

void lcd_spi_callback(spi_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }

    s_spi_error = (SPI_EVENT_TRANSFER_COMPLETE != p_args->event);
    (void) tx_semaphore_put(&s_spi_sem);
}

void touch_i2c_callback(i2c_master_callback_args_t * p_args)
{
    if (NULL == p_args)
    {
        return;
    }

    if ((I2C_MASTER_EVENT_TX_COMPLETE == p_args->event) ||
        (I2C_MASTER_EVENT_RX_COMPLETE == p_args->event))
    {
        s_i2c_error = false;
        (void) tx_semaphore_put(&s_i2c_sem);
    }
    else if (I2C_MASTER_EVENT_ABORTED == p_args->event)
    {
        s_i2c_error = true;
        (void) tx_semaphore_put(&s_i2c_sem);
    }
}

void touch_port_delay_ms(uint32_t delay_ms)
{
    /* LCD 复位序列里有 120 ms / 200 ms 的等待。裸机时代 R_BSP_SoftwareDelay
     * 是对的，在 RTOS 里那就是白占 320 ms 的 CPU。tx_thread_sleep 的 tick
     * 是 1 ms（tx_user.h 里 TX_TIMER_TICKS_PER_SECOND = 1000）。 */
    if (0U == delay_ms)
    {
        return;
    }
    tx_thread_sleep((ULONG) delay_ms);
}

static fsp_err_t wait_sem(TX_SEMAPHORE * p_sem, volatile bool * error, uint32_t timeout_ms)
{
    /* 原注释保留作背景：8.93 MHz 的 SPI 和 390 kHz 的 I2C 上，一次传输通常
     * 几十微秒就完了；裸机版用 1 ms 轮询量子会给每条 LCD 命令加至少 1 ms，
     * 一笔 Bresenham 画线能累积出好几秒的延迟。所以那边改成了 5 us 自旋。
     *
     * 在 RTOS 里正确的做法不是把量子调小，是根本别自旋：等信号量，
     * 中断一到立刻被唤醒，等待期间 CPU 归别人。 */
    UINT const status = tx_semaphore_get(p_sem, (ULONG) timeout_ms);
    if (TX_SUCCESS != status)
    {
        return FSP_ERR_TIMEOUT;
    }
    return *error ? FSP_ERR_ABORTED : FSP_SUCCESS;
}


fsp_err_t touch_port_init(void)
{
    if (!s_sem_ready)
    {
        if ((TX_SUCCESS != tx_semaphore_create(&s_spi_sem, (CHAR *) "lcd spi", 0U)) ||
            (TX_SUCCESS != tx_semaphore_create(&s_i2c_sem, (CHAR *) "ctp i2c", 0U)))
        {
            return FSP_ERR_INTERNAL;
        }
        s_sem_ready = true;
    }

    fsp_err_t err = LCD_SPI_INSTANCE.p_api->open(LCD_SPI_INSTANCE.p_ctrl, LCD_SPI_INSTANCE.p_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        return err;
    }

    err = TOUCH_I2C_INSTANCE.p_api->open(TOUCH_I2C_INSTANCE.p_ctrl, TOUCH_I2C_INSTANCE.p_cfg);
    if ((FSP_SUCCESS != err) && (FSP_ERR_ALREADY_OPEN != err))
    {
        return err;
    }

    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_DC, false), FSP_ERR_ABORTED);
#if LCD_USE_BLK_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_BLK, false), FSP_ERR_ABORTED);
#endif
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_CS, true), FSP_ERR_ABORTED);
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_output(PIN_LCD_RST, true), FSP_ERR_ABORTED);
#if GT911_USE_INT_PIN
    FSP_ERROR_RETURN(FSP_SUCCESS == touch_port_pin_input_pullup(PIN_CTP_INT), FSP_ERR_ABORTED);
#endif

    return FSP_SUCCESS;
}

fsp_err_t touch_port_spi_write(uint8_t const * data, size_t length)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    while (TX_SUCCESS == tx_semaphore_get(&s_spi_sem, TX_NO_WAIT)) { }
    s_spi_error = false;
    fsp_err_t err = touch_port_pin_write(PIN_LCD_CS, false);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    err = LCD_SPI_INSTANCE.p_api->write(LCD_SPI_INSTANCE.p_ctrl,
                                                   data,
                                                   (uint32_t) length,
                                                   SPI_BIT_WIDTH_8_BITS);
    if (FSP_SUCCESS != err)
    {
        (void) touch_port_pin_write(PIN_LCD_CS, true);
        return err;
    }

    err = wait_sem(&s_spi_sem, &s_spi_error, LCD_SPI_TIMEOUT_MS);
    fsp_err_t cs_err = touch_port_pin_write(PIN_LCD_CS, true);
    return (FSP_SUCCESS == err) ? cs_err : err;
}

fsp_err_t touch_port_i2c_select(uint8_t address_7bit)
{
    return TOUCH_I2C_INSTANCE.p_api->slaveAddressSet(TOUCH_I2C_INSTANCE.p_ctrl,
                                                     address_7bit,
                                                     I2C_MASTER_ADDR_MODE_7BIT);
}

fsp_err_t touch_port_i2c_write(uint8_t const * data, size_t length, bool restart)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    while (TX_SUCCESS == tx_semaphore_get(&s_i2c_sem, TX_NO_WAIT)) { }
    s_i2c_error = false;
    fsp_err_t err = TOUCH_I2C_INSTANCE.p_api->write(TOUCH_I2C_INSTANCE.p_ctrl,
                                                    (uint8_t *) data,
                                                    (uint32_t) length,
                                                    restart);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    return wait_sem(&s_i2c_sem, &s_i2c_error, TOUCH_I2C_TIMEOUT_MS);
}

fsp_err_t touch_port_i2c_read(uint8_t * data, size_t length, bool restart)
{
    if ((NULL == data) || (0U == length) || (length > UINT32_MAX))
    {
        return FSP_ERR_INVALID_ARGUMENT;
    }

    while (TX_SUCCESS == tx_semaphore_get(&s_i2c_sem, TX_NO_WAIT)) { }
    s_i2c_error = false;
    fsp_err_t err = TOUCH_I2C_INSTANCE.p_api->read(TOUCH_I2C_INSTANCE.p_ctrl,
                                                   data,
                                                   (uint32_t) length,
                                                   restart);
    if (FSP_SUCCESS != err)
    {
        return err;
    }

    return wait_sem(&s_i2c_sem, &s_i2c_error, TOUCH_I2C_TIMEOUT_MS);
}

fsp_err_t touch_port_pin_write(bsp_io_port_pin_t pin, bool high)
{
    return R_IOPORT_PinWrite(&g_ioport_ctrl, pin, high ? BSP_IO_LEVEL_HIGH : BSP_IO_LEVEL_LOW);
}

fsp_err_t touch_port_pin_output(bsp_io_port_pin_t pin, bool initial_high)
{
    uint32_t cfg = IOPORT_CFG_PORT_DIRECTION_OUTPUT |
                   (initial_high ? IOPORT_CFG_PORT_OUTPUT_HIGH : IOPORT_CFG_PORT_OUTPUT_LOW);
    return R_IOPORT_PinCfg(&g_ioport_ctrl, pin, cfg);
}

fsp_err_t touch_port_pin_input_pullup(bsp_io_port_pin_t pin)
{
    return R_IOPORT_PinCfg(&g_ioport_ctrl,
                           pin,
                           IOPORT_CFG_PORT_DIRECTION_INPUT | IOPORT_CFG_PULLUP_ENABLE);
}
