/* generated vector header file - do not edit */
        #ifndef VECTOR_DATA_H
        #define VECTOR_DATA_H
        #ifdef __cplusplus
        extern "C" {
        #endif
                /* Number of interrupts allocated */
        #ifndef VECTOR_DATA_IRQ_COUNT
        #define VECTOR_DATA_IRQ_COUNT    (28)
        #endif
        /* ISR prototypes */
        void usbfs_interrupt_handler(void);
        void usbfs_resume_handler(void);
        void usbfs_d0fifo_handler(void);
        void usbfs_d1fifo_handler(void);
        void usbhs_interrupt_handler(void);
        void usbhs_d0fifo_handler(void);
        void usbhs_d1fifo_handler(void);
        void layer3_switch_gwdi_isr(void);
        void layer3_switch_eaei_isr(void);
        /* --- 手工追加：ES8311 音频 --- */
        void ssi_txi_isr(void);
        void ssi_rxi_isr(void);
        void ssi_int_isr(void);
        void iic_master_rxi_isr(void);
        void iic_master_txi_isr(void);
        void iic_master_tei_isr(void);
        void iic_master_eri_isr(void);
        /* --- 手工追加：触摸屏 --- */
        void sci_b_i2c_txi_isr(void);
        void sci_b_i2c_tei_isr(void);
        void sci_b_spi_rxi_isr(void);
        void sci_b_spi_txi_isr(void);
        void sci_b_spi_tei_isr(void);
        void sci_b_spi_eri_isr(void);
        void gt911_irq_isr(void);
        /* --- 手工追加：舵机总线 SCI6 UART --- */
        void sci_b_uart_rxi_isr(void);
        void sci_b_uart_txi_isr(void);
        void sci_b_uart_tei_isr(void);
        void sci_b_uart_eri_isr(void);

        /* Vector table allocations */
        #define VECTOR_NUMBER_USBFS_INT ((IRQn_Type) 0) /* USBFS INT (USBFS interrupt) */
        #define USBFS_INT_IRQn          ((IRQn_Type) 0) /* USBFS INT (USBFS interrupt) */
        #define VECTOR_NUMBER_USBFS_RESUME ((IRQn_Type) 1) /* USBFS RESUME (USBFS resume interrupt) */
        #define USBFS_RESUME_IRQn          ((IRQn_Type) 1) /* USBFS RESUME (USBFS resume interrupt) */
        #define VECTOR_NUMBER_USBFS_FIFO_0 ((IRQn_Type) 2) /* USBFS FIFO 0 (DMA/DTC transfer request 0) */
        #define USBFS_FIFO_0_IRQn          ((IRQn_Type) 2) /* USBFS FIFO 0 (DMA/DTC transfer request 0) */
        #define VECTOR_NUMBER_USBFS_FIFO_1 ((IRQn_Type) 3) /* USBFS FIFO 1 (DMA/DTC transfer request 1) */
        #define USBFS_FIFO_1_IRQn          ((IRQn_Type) 3) /* USBFS FIFO 1 (DMA/DTC transfer request 1) */
        #define VECTOR_NUMBER_USBHS_USB_INT_RESUME ((IRQn_Type) 4) /* USBHS USB INT RESUME (USBHS interrupt) */
        #define USBHS_USB_INT_RESUME_IRQn          ((IRQn_Type) 4) /* USBHS USB INT RESUME (USBHS interrupt) */
        #define VECTOR_NUMBER_USBHS_FIFO_0 ((IRQn_Type) 5) /* USBHS FIFO 0 (DMA transfer request 0) */
        #define USBHS_FIFO_0_IRQn          ((IRQn_Type) 5) /* USBHS FIFO 0 (DMA transfer request 0) */
        #define VECTOR_NUMBER_USBHS_FIFO_1 ((IRQn_Type) 6) /* USBHS FIFO 1 (DMA transfer request 1) */
        #define USBHS_FIFO_1_IRQn          ((IRQn_Type) 6) /* USBHS FIFO 1 (DMA transfer request 1) */
        #define VECTOR_NUMBER_ETHER_GWDI0 ((IRQn_Type) 7) /* ETHER GWDI0 (GWCA Data Interrupt 0) */
        #define ETHER_GWDI0_IRQn          ((IRQn_Type) 7)
        #define VECTOR_NUMBER_ETHER_EAEI0 ((IRQn_Type) 8) /* ETHER EAEI0 (ETHA0 Error Interrupt) */
        #define ETHER_EAEI0_IRQn          ((IRQn_Type) 8)
        #define VECTOR_NUMBER_ETHER_EAEI1 ((IRQn_Type) 9) /* ETHER EAEI1 (ETHA1 Error Interrupt) */
        #define ETHER_EAEI1_IRQn          ((IRQn_Type) 9)
        /* --- 手工追加：ES8311 音频 --- */
        #define VECTOR_NUMBER_SSI0_TXI ((IRQn_Type) 10) /* SSI0 TXI (Transmit data empty) */
        #define SSI0_TXI_IRQn          ((IRQn_Type) 10)
        #define VECTOR_NUMBER_SSI0_RXI ((IRQn_Type) 11) /* SSI0 RXI (Receive data full) */
        #define SSI0_RXI_IRQn          ((IRQn_Type) 11)
        #define VECTOR_NUMBER_SSI0_INT ((IRQn_Type) 12) /* SSI0 INT (Idle / error) */
        #define SSI0_INT_IRQn          ((IRQn_Type) 12)
        #define VECTOR_NUMBER_IIC2_RXI ((IRQn_Type) 13) /* IIC2 RXI (Receive data full) */
        #define IIC2_RXI_IRQn          ((IRQn_Type) 13)
        #define VECTOR_NUMBER_IIC2_TXI ((IRQn_Type) 14) /* IIC2 TXI (Transmit data empty) */
        #define IIC2_TXI_IRQn          ((IRQn_Type) 14)
        #define VECTOR_NUMBER_IIC2_TEI ((IRQn_Type) 15) /* IIC2 TEI (Transmit end) */
        #define IIC2_TEI_IRQn          ((IRQn_Type) 15)
        #define VECTOR_NUMBER_IIC2_ERI ((IRQn_Type) 16) /* IIC2 ERI (Transfer error) */
        #define IIC2_ERI_IRQn          ((IRQn_Type) 16)
        /* --- 手工追加：触摸屏 --- */
        #define VECTOR_NUMBER_SCI1_TXI ((IRQn_Type) 17) /* SCI1 TXI (GT911 simple I2C) */
        #define SCI1_TXI_IRQn          ((IRQn_Type) 17)
        #define VECTOR_NUMBER_SCI1_TEI ((IRQn_Type) 18) /* SCI1 TEI */
        #define SCI1_TEI_IRQn          ((IRQn_Type) 18)
        #define VECTOR_NUMBER_SCI4_RXI ((IRQn_Type) 19) /* SCI4 RXI (ST7796 SPI) */
        #define SCI4_RXI_IRQn          ((IRQn_Type) 19)
        #define VECTOR_NUMBER_SCI4_TXI ((IRQn_Type) 20) /* SCI4 TXI */
        #define SCI4_TXI_IRQn          ((IRQn_Type) 20)
        #define VECTOR_NUMBER_SCI4_TEI ((IRQn_Type) 21) /* SCI4 TEI */
        #define SCI4_TEI_IRQn          ((IRQn_Type) 21)
        #define VECTOR_NUMBER_SCI4_ERI ((IRQn_Type) 22) /* SCI4 ERI */
        #define SCI4_ERI_IRQn          ((IRQn_Type) 22)
        #define VECTOR_NUMBER_ICU_IRQ11 ((IRQn_Type) 23) /* GT911 INT on P006 */
        #define ICU_IRQ11_IRQn          ((IRQn_Type) 23)
        /* --- 手工追加：舵机总线 SCI6 UART（TXD6=P908 / RXD6=P909）--- */
        #define VECTOR_NUMBER_SCI6_RXI ((IRQn_Type) 24) /* SCI6 RXI */
        #define SCI6_RXI_IRQn          ((IRQn_Type) 24)
        #define VECTOR_NUMBER_SCI6_TXI ((IRQn_Type) 25) /* SCI6 TXI */
        #define SCI6_TXI_IRQn          ((IRQn_Type) 25)
        #define VECTOR_NUMBER_SCI6_TEI ((IRQn_Type) 26) /* SCI6 TEI */
        #define SCI6_TEI_IRQn          ((IRQn_Type) 26)
        #define VECTOR_NUMBER_SCI6_ERI ((IRQn_Type) 27) /* SCI6 ERI */
        #define SCI6_ERI_IRQn          ((IRQn_Type) 27)
        /* The number of entries required for the ICU vector table. */
        #define BSP_ICU_VECTOR_NUM_ENTRIES (28)

        #ifdef __cplusplus
        }
        #endif
        #endif /* VECTOR_DATA_H */
