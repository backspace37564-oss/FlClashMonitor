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
  "api.minimax.cn",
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
const monitorApps = /* MONITOR_APPS */null/* MONITOR_APPS_END */;
const legacyManagedRules = /* MONITOR_LEGACY_RULES_START */[]/* MONITOR_LEGACY_RULES_END */;

function main(config) {
  const routes = [
    { name: "antigravity", group: googleTarget, type: "http", listen: "127.0.0.1", port: 17890, proxy: googleTarget, "allow-lan": false },
    { name: "codex", group: codexTarget, type: "http", listen: "127.0.0.1", port: 17891, rule: "codex-routing", "allow-lan": false },
    { name: "claude", group: claudeTarget, type: "http", listen: "127.0.0.1", port: 17892, proxy: claudeTarget, "allow-lan": false },
    // Monitor-owned local listener, not an official Muse endpoint or port.
    { name: "muse", group: museTarget, type: "http", listen: "127.0.0.1", port: 17893, proxy: museTarget, "allow-lan": false },
  ];
  const groups = config["proxy-groups"] || [];
  const listeners = config.listeners || [];
  // A previously generated sub-rule alone does not prove listener ownership.
  const listenerKeys = new Set(["name", "port", "listen", "type", "allow-lan", "proxy", "rule"]);
  const owned = (listener) => routes.some((route) =>
    route.name === listener.name && route.port === Number(listener.port) &&
    listener.type === "http" && listener.listen === "127.0.0.1" &&
    listener["allow-lan"] === false && Object.keys(listener).every((key) => listenerKeys.has(key)) &&
    (route.rule ? listener.rule === route.rule && !listener.proxy :
      listener.proxy === route.proxy && !listener.rule));
  const reserved = ["port", "mixed-port", "socks-port", "redir-port", "tproxy-port"];
  if (new Set(routes.map((route) => route.group)).size !== routes.length ||
      routes.some((route) => route.group === otherTarget ||
        groups.some((group) => group.name === route.group && group.type !== "select") ||
        (config.proxies || []).some((node) => node.name === route.group))) return config;
  if (routes.some((route) =>
    reserved.some((key) => Number(config[key]) === route.port) ||
    listeners.some((listener) =>
      (Number(listener.port) === route.port || listener.name === route.name) && !owned(listener)
    )
  )) return config;
  const subRules = config["sub-rules"] && typeof config["sub-rules"] === "object"
    ? config["sub-rules"] : {};
  const domesticStateKey = "monitor-domestic-routing";
  const previousState = subRules[domesticStateKey];
  if (previousState !== undefined &&
      (!Array.isArray(previousState) || previousState[previousState.length - 1] !== "MATCH,DIRECT" ||
       !previousState.some((rule) => String(rule).startsWith("GEOSITE,google,")) ||
       !listeners.some((item) => item.name === "codex" && owned(item)))) return config;
  if (subRules["codex-routing"] !== undefined && (!previousState ||
      !Array.isArray(subRules["codex-routing"]) ||
      subRules["codex-routing"][subRules["codex-routing"].length - 1] !== `MATCH,${codexTarget}`)) return config;

  const choices = [...new Set((config.proxies || []).map((node) => node.name).filter(Boolean))];
  const providers = Object.keys(config["proxy-providers"] || {});
  if (!choices.length && !providers.length) return config;
  config["proxy-groups"] = [
    ...groups,
    ...routes.filter((route) => !groups.some((group) => group.name === route.group)).map((route) => ({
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
    ...namedCodexRules,
    `GEOSITE,google,${googleTarget}`,
    `MATCH,${codexTarget}`,
  ];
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
  const canBindOther = otherTarget === "DIRECT" || groups.some((group) =>
    group.name === otherTarget && ["select", "url-test", "fallback", "load-balance"].includes(group.type));
  // Only a local installation has a profile key. The clipboard template
  // contains no application names or references to the user's files.
  const firstApps = [], otherApps = [];
  if (monitorApps && canBindOther) {
    const current = config["rule-providers"] || {};
    const targets = { google: googleTarget, codex: codexTarget, claude: claudeTarget,
                      muse: museTarget, other: otherTarget, direct: "DIRECT" };
    const additions = {};
    let valid = typeof current === "object" && !Array.isArray(current);
    for (const [priority, rules] of [["first", firstApps], ["rest", otherApps]]) {
      for (const key of Object.keys(targets)) {
        const name = ["FMApp", monitorApps.key, priority, key].join("-");
        const rule = ["RULE-SET", name, targets[key]].join(",");
        const path = monitorApps.paths[name];
        const old = current[name];
        if (!path || (old !== undefined && (!old || old.type !== "file" || old.format !== "text" ||
            old.behavior !== "classical" || old.path !== path || Object.keys(old).length !== 4 ||
            !previousManagedRules.includes(rule)))) valid = false;
        additions[name] = { type: "file", format: "text", behavior: "classical", path };
        rules.push(rule);
      }
    }
    if (valid) config["rule-providers"] = { ...current, ...additions };
    else firstApps.length = otherApps.length = 0;
  }
  const managedRules = [
    ...domesticRules,
    ...firstApps,
    ...namedCodexRules,
    ...namedClaudeRules,
    ...namedMuseRules,
    `GEOSITE,google,${googleTarget}`,
    `PROCESS-NAME,codex.exe,${codexTarget}`,
    ...otherApps,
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
  // A refreshed subscription can drop or rename its fallback group. Keep its
  // own fallback in that case. Never insert a dangling MATCH or assume DIRECT.
  if (canBindOther) {
    const fallback = existingRules.findIndex((rule) => /^MATCH,/i.test(String(rule)));
    if (fallback >= 0) existingRules[fallback] = `MATCH,${otherTarget}`;
    else existingRules.push(`MATCH,${otherTarget}`);
  }
  config.rules = [
    ...loopback,
    ...managedRules,
    ...existingRules,
  ];
  return config;
}
