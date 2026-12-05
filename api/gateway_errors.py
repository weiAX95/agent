"""网关拒绝码对应的安全客户端提示，聊天与草稿入口共用。"""

GATEWAY_ERROR_MESSAGES = {
    "GATEWAY_RPM_EXCEEDED": "请求过于频繁，请稍后重试。",
    "GATEWAY_CONCURRENCY_EXCEEDED": "当前并发请求已满，请稍后重试。",
    "GATEWAY_RUN_ALREADY_ADMITTED": "本次执行已申请过准入，请勿重复发起。",
    "GATEWAY_ADMISSION_UNAVAILABLE": "网关准入暂不可用，请稍后重试。",
    "GATEWAY_BUDGET_NOT_CONFIGURED": "当前账户尚未配置模型预算。",
    "GATEWAY_BUDGET_EXCEEDED": "当前预算额度不足。",
}
