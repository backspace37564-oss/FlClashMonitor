// FlClash 三路分流覆写。监听器仅接受本机连接。
const googleTarget = /* MONITOR_GOOGLE_TARGET */"Antigravity 出站"/* MONITOR_GOOGLE_TARGET_END */;
const codexTarget = /* MONITOR_CODEX_TARGET */"Codex 出站"/* MONITOR_CODEX_TARGET_END */;
const otherTarget = /* MONITOR_OTHER_TARGET */"🚀 节点选择"/* MONITOR_OTHER_TARGET_END */;
const domesticDomains = /* MONITOR_DOMESTIC_START */[
  "deepseek.com",
  "kimi.com",
  "moonshot.cn",
  "bigmodel.cn"
]/* MONITOR_DOMESTIC_END */;
const codexDomains = /* MONITOR_CODEX_START */[
  "chatgpt.com",
  "openai.com",
  "oaistatic.com",
  "oaiusercontent.com"
]/* MONITOR_CODEX_END */;

function main(config) {
  const routes = [
    { name: "antigravity", group: googleTarget, type: "http", listen: "127.0.0.1", port: 17890, proxy: googleTarget },
    { name: "codex", group: codexTarget, type: "http", listen: "127.0.0.1", port: 17891, rule: "codex-routing" },
  ];
  const groups = config["proxy-groups"] || [];
  const listeners = config.listeners || [];
  // Route names belong to this override. Replace an older layout in place so
  // upgrades from proxy-based listeners to rule-based listeners stay idempotent.
  const owned = (listener) => routes.some((route) => route.name === listener.name);
  const reserved = ["port", "mixed-port", "socks-port", "redir-port", "tproxy-port"];
  if (routes.some((route) =>
    reserved.some((key) => Number(config[key]) === route.port) ||
    listeners.some((listener) =>
      Number(listener.port) === route.port && !owned(listener)
    )
  )) return config;

  const choices = [...new Set((config.proxies || []).map((node) => node.name).filter(Boolean))];
  const providers = Object.keys(config["proxy-providers"] || {});
  if (!choices.length && !providers.length) return config;
  config["proxy-groups"] = [
    ...groups.filter((group) => !routes.some((route) => group.name === route.group)),
    ...routes.map((route) => ({
      name: route.group, type: "select",
      ...(choices.length ? { proxies: choices } : {}),
      ...(providers.length ? { use: providers } : {}),
    })),
  ];
  config.listeners = [
    ...listeners.filter((listener) => !owned(listener)),
    ...routes.map(({ group, ...listener }) => listener),
  ];
  config["find-process-mode"] = "strict";
  const domesticRules = domesticDomains.map((domain) => `DOMAIN-SUFFIX,${domain},DIRECT`);
  const namedCodexRules = codexDomains.map((domain) => `DOMAIN-SUFFIX,${domain},${codexTarget}`);
  const codexSubRules = [
    ...domesticRules,
    `GEOSITE,google,${googleTarget}`,
    ...namedCodexRules,
    `MATCH,${codexTarget}`,
  ];
  const subRules = config["sub-rules"] && typeof config["sub-rules"] === "object"
    ? config["sub-rules"] : {};
  subRules["codex-routing"] = codexSubRules;
  config["sub-rules"] = subRules;
  const managedRules = [
    ...domesticRules,
    `GEOSITE,google,${googleTarget}`,
    `DOMAIN-KEYWORD,google,${googleTarget}`,
    ...namedCodexRules,
    `PROCESS-NAME,cc-switch.exe,${codexTarget}`,
    `PROCESS-NAME,codex.exe,${codexTarget}`,
  ];
  const loopback = [
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR6,::1/128,DIRECT,no-resolve",
    "DOMAIN,localhost,DIRECT",
  ];
  const existingRules = (config.rules || []).filter(
    (rule) => !loopback.includes(rule) && !managedRules.includes(rule) &&
      !/^DOMAIN-KEYWORD,google,/i.test(String(rule))
  );
  let fallback = existingRules.length - 1;
  while (fallback >= 0 && !String(existingRules[fallback]).startsWith("MATCH,")) fallback--;
  if (fallback >= 0) existingRules[fallback] = `MATCH,${otherTarget}`;
  else existingRules.push(`MATCH,${otherTarget}`);
  config.rules = [
    ...loopback,
    ...managedRules,
    ...existingRules,
  ];
  return config;
}
