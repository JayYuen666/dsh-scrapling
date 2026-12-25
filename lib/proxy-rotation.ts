// 代理轮换策略的可选值：只供部署配置与设置卡使用，不进入任何工具 schema。
// cyclic 沿用上游默认的依次轮换；random 每次请求从列表里随机挑一个。

export const PROXY_ROTATION_STRATEGIES = ["cyclic", "random"] as const;

export type ProxyRotationStrategy = (typeof PROXY_ROTATION_STRATEGIES)[number];
