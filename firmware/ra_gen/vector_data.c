/* generated vector source file - do not edit */
        #include "bsp_api.h"
        /* Do not build these data structures if no interrupts are currently allocated because IAR will have build errors. */
        #if VECTOR_DATA_IRQ_COUNT > 0
        BSP_DONT_REMOVE const fsp_vector_t g_vector_table[BSP_ICU_VECTOR_NUM_ENTRIES] BSP_PLACE_IN_SECTION(BSP_SECTION_APPLICATION_VECTORS) =
        {
                        [0] = usbfs_interrupt_handler, /* USBFS INT (USBFS interrupt) */
            [1] = usbfs_resume_handler, /* USBFS RESUME (USBFS resume interrupt) */
            [2] = usbfs_d0fifo_handler, /* USBFS FIFO 0 (DMA/DTC transfer request 0) */
            [3] = usbfs_d1fifo_handler, /* USBFS FIFO 1 (DMA/DTC transfer request 1) */
            [4] = usbhs_interrupt_handler, /* USBHS USB INT RESUME (USBHS interrupt) */
            [5] = usbhs_d0fifo_handler, /* USBHS FIFO 0 (DMA transfer request 0) */
            [6] = usbhs_d1fifo_handler, /* USBHS FIFO 1 (DMA transfer request 1) */
            [7] = layer3_switch_gwdi_isr, /* ETHER GWDI0 */
            [8] = layer3_switch_eaei_isr, /* ETHER EAEI0 */
            [9] = layer3_switch_eaei_isr, /* ETHER EAEI1 */
            /* --- 手工追加：ES8311 音频（SSIE0 全双工 + IIC2 控制口）--- */
            [10] = ssi_txi_isr, /* SSI0 TXI */
            [11] = ssi_rxi_isr, /* SSI0 RXI */
            [12] = ssi_int_isr, /* SSI0 INT (idle/error) */
            [13] = iic_master_rxi_isr, /* IIC2 RXI */
            [14] = iic_master_txi_isr, /* IIC2 TXI */
            [15] = iic_master_tei_isr, /* IIC2 TEI */
            [16] = iic_master_eri_isr, /* IIC2 ERI */
            /* --- 手工追加：触摸屏（ST7796 SPI + GT911 I2C + IRQ11）--- */
            [17] = sci_b_i2c_txi_isr, /* SCI1 TXI (GT911 simple I2C) */
            [18] = sci_b_i2c_tei_isr, /* SCI1 TEI */
            [19] = sci_b_spi_rxi_isr, /* SCI4 RXI (ST7796 SPI) */
            [20] = sci_b_spi_txi_isr, /* SCI4 TXI */
            [21] = sci_b_spi_tei_isr, /* SCI4 TEI */
            [22] = sci_b_spi_eri_isr, /* SCI4 ERI */
            [23] = gt911_irq_isr,     /* ICU IRQ11 (GT911 INT, P006) */
            /* --- 手工追加：舵机总线（LX-16A，SCI8 UART，P805/P806）--- */
            [24] = sci_b_uart_rxi_isr, /* SCI8 RXI */
            [25] = sci_b_uart_txi_isr, /* SCI8 TXI */
            [26] = sci_b_uart_tei_isr, /* SCI8 TEI */
            [27] = sci_b_uart_eri_isr, /* SCI8 ERI */
        };
        #if BSP_FEATURE_ICU_HAS_IELSR
        const bsp_interrupt_event_t g_interrupt_event_link_select[BSP_ICU_VECTOR_NUM_ENTRIES] =
        {
            [0] = BSP_PRV_VECT_ENUM(EVENT_USBFS_INT,GROUP0), /* USBFS INT (USBFS interrupt) */
            [1] = BSP_PRV_VECT_ENUM(EVENT_USBFS_RESUME,GROUP1), /* USBFS RESUME (USBFS resume interrupt) */
            [2] = BSP_PRV_VECT_ENUM(EVENT_USBFS_FIFO_0,GROUP2), /* USBFS FIFO 0 (DMA/DTC transfer request 0) */
            [3] = BSP_PRV_VECT_ENUM(EVENT_USBFS_FIFO_1,GROUP3), /* USBFS FIFO 1 (DMA/DTC transfer request 1) */
            [4] = BSP_PRV_VECT_ENUM(EVENT_USBHS_USB_INT_RESUME,GROUP4), /* USBHS USB INT RESUME (USBHS interrupt) */
            [5] = BSP_PRV_VECT_ENUM(EVENT_USBHS_FIFO_0,GROUP5), /* USBHS FIFO 0 (DMA transfer request 0) */
            [6] = BSP_PRV_VECT_ENUM(EVENT_USBHS_FIFO_1,GROUP6), /* USBHS FIFO 1 (DMA transfer request 1) */
            [7] = BSP_PRV_VECT_ENUM(EVENT_ETHER_GWDI0,GROUP7), /* ETHER GWDI0 */
            [8] = BSP_PRV_VECT_ENUM(EVENT_ETHER_EAEI0,GROUP8), /* ETHER EAEI0 */
            [9] = BSP_PRV_VECT_ENUM(EVENT_ETHER_EAEI1,GROUP9), /* ETHER EAEI1 */
            /* --- 手工追加：ES8311 音频 --- */
            [10] = BSP_PRV_VECT_ENUM(EVENT_SSI0_TXI,GROUP10), /* SSI0 TXI */
            [11] = BSP_PRV_VECT_ENUM(EVENT_SSI0_RXI,GROUP11), /* SSI0 RXI */
            [12] = BSP_PRV_VECT_ENUM(EVENT_SSI0_INT,GROUP12), /* SSI0 INT */
            [13] = BSP_PRV_VECT_ENUM(EVENT_IIC2_RXI,GROUP13), /* IIC2 RXI */
            [14] = BSP_PRV_VECT_ENUM(EVENT_IIC2_TXI,GROUP14), /* IIC2 TXI */
            [15] = BSP_PRV_VECT_ENUM(EVENT_IIC2_TEI,GROUP15), /* IIC2 TEI */
            [16] = BSP_PRV_VECT_ENUM(EVENT_IIC2_ERI,GROUP16), /* IIC2 ERI */
            /* --- 手工追加：触摸屏 --- */
            [17] = BSP_PRV_VECT_ENUM(EVENT_SCI1_TXI,GROUP17), /* SCI1 TXI */
            [18] = BSP_PRV_VECT_ENUM(EVENT_SCI1_TEI,GROUP18), /* SCI1 TEI */
            [19] = BSP_PRV_VECT_ENUM(EVENT_SCI4_RXI,GROUP19), /* SCI4 RXI */
            [20] = BSP_PRV_VECT_ENUM(EVENT_SCI4_TXI,GROUP20), /* SCI4 TXI */
            [21] = BSP_PRV_VECT_ENUM(EVENT_SCI4_TEI,GROUP21), /* SCI4 TEI */
            [22] = BSP_PRV_VECT_ENUM(EVENT_SCI4_ERI,GROUP22), /* SCI4 ERI */
            [23] = BSP_PRV_VECT_ENUM(EVENT_ICU_IRQ11,GROUP23), /* ICU IRQ11 */
            /* --- 手工追加：舵机总线 SCI8 --- */
            [24] = BSP_PRV_VECT_ENUM(EVENT_SCI8_RXI,GROUP24), /* SCI8 RXI */
            [25] = BSP_PRV_VECT_ENUM(EVENT_SCI8_TXI,GROUP25), /* SCI8 TXI */
            [26] = BSP_PRV_VECT_ENUM(EVENT_SCI8_TEI,GROUP26), /* SCI8 TEI */
            [27] = BSP_PRV_VECT_ENUM(EVENT_SCI8_ERI,GROUP27), /* SCI8 ERI */
        };
        #endif
        #endif
