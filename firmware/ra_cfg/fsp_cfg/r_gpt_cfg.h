/* 手工维护的配置头。GPT 在这个工程里只干一件事：给 SSIE 产 AUDIO_CLK。 */
#ifndef R_GPT_CFG_H_
#define R_GPT_CFG_H_
#ifdef __cplusplus
extern "C" {
#endif

#define GPT_CFG_PARAM_CHECKING_ENABLE (BSP_CFG_PARAM_CHECKING_ENABLE)
/* 需要 GTIOCA 输出（MCLK 要从 P713 出去，同时内部喂给 SSIE）。 */
#define GPT_CFG_OUTPUT_SUPPORT_ENABLE (1)
#define GPT_CFG_WRITE_PROTECT_ENABLE (0)
#define GPT_CFG_GPTCLK_BYPASS (0)

#ifdef __cplusplus
}
#endif
#endif /* R_GPT_CFG_H_ */
