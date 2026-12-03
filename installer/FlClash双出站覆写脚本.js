// FlClash 覆写脚本：为 Antigravity 与 Codex 创建独立出站策略组及本地 HTTP 监听端口
// - Antigravity 出站 -> 127.0.0.1:17890
// - Codex 出站       -> 127.0.0.1:17891
// 适用于任意机场订阅，动态收集当前订阅的全部可用节点，不包含任何个人节点或密钥信息。

const main = (config) => {
  const loopbackRules = [
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR6,::1/128,DIRECT,no-resolve",
    "DOMAIN,localhost,DIRECT",
  ];
  const loopbackRuleSet = new Set(loopbackRules);
  config.rules = [
    ...loopbackRules,
    ...(config.rules || []).filter((rule) => !loopbackRuleSet.has(rule)),
  ];

  const routes = [
    { name: "Antigravity 出站", listener: "antigravity", port: 17890 },
    { name: "Codex 出站", listener: "codex", port: 17891 },
  ];
  const groupNames = new Set(routes.map((route) => route.name));
  const groups = (config["proxy-groups"] || []).filter((group) => !groupNames.has(group.name));
  const providerNames = Object.keys(config["proxy-providers"] || {});
  const choices = [...new Set([
    ...(config.proxies || []).map((proxy) => proxy.name),
    ...groups.filter((group) => group.type === "select").map((group) => group.name),
    ...groups.filter((group) => group.type !== "select").map((group) => group.name),
  ])];
  if (!choices.length && !providerNames.length) return config;

  const replacedListeners = new Set(routes.map((route) => route.listener));
  config["proxy-groups"] = [
    ...groups,
    ...routes.map((route) => {
      const group = { name: route.name, type: "select" };
      if (choices.length) group.proxies = choices;
      if (providerNames.length) group.use = providerNames;
      return group;
    }),
  ];
  config.listeners = [
    ...(config.listeners || []).filter((listener) => !replacedListeners.has(listener.name)),
    ...routes.map((route) => ({
      name: route.listener,
      type: "http",
      listen: "127.0.0.1",
      port: route.port,
      proxy: route.name,
    })),
  ];
  return config;
};
