// FlClash 六路分流覆写。监听器仅接受本机连接。
const googleTarget = /* MONITOR_GOOGLE_TARGET */"Antigravity 出站"/* MONITOR_GOOGLE_TARGET_END */;
const codexTarget = /* MONITOR_CODEX_TARGET */"Codex 出站"/* MONITOR_CODEX_TARGET_END */;
const claudeTarget = /* MONITOR_CLAUDE_TARGET */"Claude 出站"/* MONITOR_CLAUDE_TARGET_END */;
const museTarget = /* MONITOR_MUSE_TARGET */"Muse 出站"/* MONITOR_MUSE_TARGET_END */;
const otherTarget = /* MONITOR_OTHER_TARGET */"🚀 节点选择"/* MONITOR_OTHER_TARGET_END */;
const domesticDomains = /* MONITOR_DOMESTIC_START */[
  "deepseek.com",
  "kimi.com",
  "moonshot.cn",
  "bigmodel.cn",
  "zhipuai.cn",
  "chatglm.cn",
  "dashscope.aliyuncs.com",
  "modelscope.cn",
  "qianfan.baidubce.com",
  "aip.baidubce.com",
  "doubao.com",
  "ark.cn-beijing.volces.com",
  "hunyuan.tencentcloudapi.com",
  "minimax.chat",
  "minimaxi.com",
  "stepfun.com",
  "xf-yun.com",
  "siliconflow.cn",
  "baichuan-ai.com",
  "lingyiwanwu.com",
  "sensenova.cn",
  "modelbest.cn",
  "infini-ai.com"
]/* MONITOR_DOMESTIC_END */;
const codexDomains = /* MONITOR_CODEX_START */[
  "chatgpt.com",
  "openai.com",
  "oaistatic.com",
  "oaiusercontent.com"
]/* MONITOR_CODEX_END */;
const claudeDomains = /* MONITOR_CLAUDE_START */[
  "anthropic.com",
  "claude.ai",
  "claude.com",
  "claudeusercontent.com"
]/* MONITOR_CLAUDE_END */;
const museDomains = /* MONITOR_MUSE_START */[
  "api.meta.ai",
  "dev.meta.ai",
  "muse.ai"
]/* MONITOR_MUSE_END */;
const legacyManagedRules = /* MONITOR_LEGACY_RULES_START */[]/* MONITOR_LEGACY_RULES_END */;

function main(config) {
  const routes = [
    { name: "antigravity", group: googleTarget, type: "http", listen: "127.0.0.1", port: 17890, proxy: googleTarget },
    { name: "codex", group: codexTarget, type: "http", listen: "127.0.0.1", port: 17891, rule: "codex-routing" },
    { name: "claude", group: claudeTarget, type: "http", listen: "127.0.0.1", port: 17892, proxy: claudeTarget, "allow-lan": false },
    // Monitor-owned local listener, not an official Muse endpoint or port.
    { name: "muse", group: museTarget, type: "http", listen: "127.0.0.1", port: 17893, proxy: museTarget, "allow-lan": false },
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
  const domesticRules = [...new Set(domesticDomains)].map((domain) => `DOMAIN-SUFFIX,${domain},DIRECT`);
  const namedCodexRules = codexDomains.map((domain) => `DOMAIN-SUFFIX,${domain},${codexTarget}`);
  const namedClaudeRules = claudeDomains.map((domain) => `DOMAIN-SUFFIX,${domain},${claudeTarget}`);
  const namedMuseRules = museDomains.map((domain) => `DOMAIN-SUFFIX,${domain},${museTarget}`);
  const codexSubRules = [
    ...domesticRules,
    `GEOSITE,google,${googleTarget}`,
    ...namedCodexRules,
    `MATCH,${codexTarget}`,
  ];
  const subRules = config["sub-rules"] && typeof config["sub-rules"] === "object"
    ? config["sub-rules"] : {};
  const domesticStateKey = "monitor-domestic-routing";
  const previousManagedRules = [...new Set([
    ...legacyManagedRules,
    ...(Array.isArray(subRules[domesticStateKey])
      ? subRules[domesticStateKey].filter((rule) => !/^MATCH,/i.test(String(rule)))
      : []),
  ])];
  subRules["codex-routing"] = codexSubRules;
  // Keep the last owned list in an unused sub-rule so removed domains can be
  // cleaned on the next run without introducing non-Mihomo config keys.
  config["sub-rules"] = subRules;
  const managedRules = [
    ...domesticRules,
    `GEOSITE,google,${googleTarget}`,
    `DOMAIN-KEYWORD,google,${googleTarget}`,
    ...namedCodexRules,
    ...namedClaudeRules,
    ...namedMuseRules,
    `PROCESS-NAME,cc-switch.exe,${codexTarget}`,
    `PROCESS-NAME,codex.exe,${codexTarget}`,
  ];
  subRules[domesticStateKey] = [...managedRules, "MATCH,DIRECT"];
  const loopback = [
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR6,::1/128,DIRECT,no-resolve",
    "DOMAIN,localhost,DIRECT",
  ];
  const existingRules = (config.rules || []).filter(
    (rule) => !loopback.includes(rule) && !managedRules.includes(rule) &&
      !previousManagedRules.includes(rule)
  );
  const fallback = existingRules.findIndex((rule) => /^MATCH,/i.test(String(rule)));
  if (fallback >= 0) existingRules[fallback] = `MATCH,${otherTarget}`;
  else existingRules.push(`MATCH,${otherTarget}`);
  config.rules = [
    ...loopback,
    ...managedRules,
    ...existingRules,
  ];
  return config;
}
