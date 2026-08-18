/* 手工维护的配置头（configuration.xml 里没有 SSI 模块，Generate 生成不出来）。 */
#ifndef R_SSI_CFG_H_
#define R_SSI_CFG_H_
#ifdef __cplusplus
extern "C" {
#endif

#define SSI_CFG_PARAM_CHECKING_ENABLE (BSP_CFG_PARAM_CHECKING_ENABLE)
/* 收发都挂 DTC：20 ms 一块 1280 B，靠 CPU 逐字搬会把中断时间吃光。 */
#define SSI_CFG_DTC_ENABLE (1)

#ifdef __cplusplus
}
#endif
#endif /* R_SSI_CFG_H_ */
