/* 手工维护的配置头。 */
#ifndef R_DTC_CFG_H_
#define R_DTC_CFG_H_
#ifdef __cplusplus
extern "C" {
#endif

#define DTC_CFG_PARAM_CHECKING_ENABLE (BSP_CFG_PARAM_CHECKING_ENABLE)
/* 链接脚本 Debug/fsp_gen.ld 里已经有 *(.fsp_dtc_vector_table) 段，不用改 ld。 */
#define DTC_CFG_VECTOR_TABLE_SECTION_NAME BSP_UNINIT_SECTION_PREFIX ".fsp_dtc_vector_table"

#ifdef __cplusplus
}
#endif
#endif /* R_DTC_CFG_H_ */
