// FlClash 双出站覆写。监听器仅接受本机连接。
function main(config) {
  const routes = [
    { name: "antigravity", type: "http", listen: "127.0.0.1", port: 17890, proxy: "Antigravity 出站" },
    { name: "codex", type: "http", listen: "127.0.0.1", port: 17891, proxy: "Codex 出站" },
  ];
  const groups = config["proxy-groups"] || [];
  const listeners = config.listeners || [];
  const replaced = (listener) => routes.some((route) =>
    route.name === listener.name && route.port === Number(listener.port) &&
    route.type === listener.type && route.proxy === listener.proxy &&
    route.listen === listener.listen
  );
  const reserved = ["port", "mixed-port", "socks-port", "redir-port", "tproxy-port"];
  if (routes.some((route) =>
    reserved.some((key) => Number(config[key]) === route.port) ||
    listeners.some((listener) =>
      (listener.name === route.name || Number(listener.port) === route.port) && !replaced(listener)
    ) ||
    groups.some((group) =>
      group.name === route.proxy &&
      (group.type !== "select" || !listeners.some((listener) =>
        listener.proxy === route.proxy && replaced(listener)
      ))
    )
  )) return config;

  const choices = [...new Set((config.proxies || []).map((node) => node.name).filter(Boolean))];
  const providers = Object.keys(config["proxy-providers"] || {});
  if (!choices.length && !providers.length) return config;
  config["proxy-groups"] = [
    ...groups.filter((group) => !routes.some((route) => group.name === route.proxy)),
    ...routes.map((route) => ({
      name: route.proxy, type: "select",
      ...(choices.length ? { proxies: choices } : {}),
      ...(providers.length ? { use: providers } : {}),
    })),
  ];
  config.listeners = [...listeners.filter((listener) => !replaced(listener)), ...routes];
  const loopback = [
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR6,::1/128,DIRECT,no-resolve",
    "DOMAIN,localhost,DIRECT",
  ];
  config.rules = [...loopback, ...(config.rules || []).filter((rule) => !loopback.includes(rule))];
  return config;
}
