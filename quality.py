"""Progressive probe execution and privacy-bounded node quality history."""

from collections import deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from statistics import median
import time
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class ProbeResult:
    status: str
    delay: int | None
    source: str
    url: str


def probe_url_hash(url):
    parsed = urlsplit(str(url or ""))
    safe = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return hashlib.sha256(safe.encode("utf-8")).hexdigest()[:16]


def node_fingerprint(item):
    return {
        "server": item.get("server", ""),
        "port": item.get("port", ""),
        "type": item.get("type", ""),
        "provider": item.get("provider-name", item.get("provider", "")),
    }


def subscription_signature(proxies, bindings):
    groups = {}
    nodes = {}
    for name, item in proxies.items():
        if "all" in item:
            groups[name] = list(item.get("all") or [])
        else:
            nodes[name] = node_fingerprint(item) | {"testUrl": item.get("testUrl", "")}
    payload = json.dumps({"groups": groups, "nodes": nodes, "bindings": bindings},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def quality_score(samples, threshold, now=None):
    """Score full-scan samples with robust median/MAD and confidence gates."""
    values = list(samples)
    count = len(values)
    if count < 3:
        return {"score": None, "grade": "—", "label": "样本不足", "count": count,
                "recommend": False, "stale": False}
    successful = [item["delay"] for item in values if item.get("status") == "success"
                  and type(item.get("delay")) is int and item["delay"] > 0]
    success_ratio = len(successful) / count
    if not successful:
        return {"score": 0, "grade": "D", "label": "不可用", "count": count,
                "recommend": False, "stale": False}
    center = median(successful)
    deviations = [abs(value - center) for value in successful]
    mad = median(deviations)
    latency_ratio = max(0.0, min(1.0, 1 - center / (max(1, threshold) * 2)))
    stability_ratio = 0.5 if len(successful) < 5 else max(0.0, min(1.0, 1 - mad / center))
    score = round(50 * success_ratio + 30 * latency_ratio + 20 * stability_ratio)
    recommend = success_ratio >= 0.8 and center <= threshold * 2
    if score >= 85:
        grade, label = "A", "优秀"
    elif score >= 70:
        grade, label = "B", "良好"
    elif score >= 55:
        grade, label = "C", "一般"
    else:
        grade, label = "D", "较差"
    if count < 5:
        label = "暂定" if recommend else "样本不足"
        recommend = False
    if not recommend and count >= 5:
        label = "较差"
        grade = "D"
    latest = max((item.get("time", 0) for item in values), default=0)
    stale = bool(now and latest and now - latest > 7200)
    return {"score": score, "grade": grade, "label": label, "count": count,
            "recommend": recommend, "stale": stale, "median": round(center, 1)}


class QualityStore:
    def __init__(self, path, max_bytes=1_000_000):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.data = {}
        self.dirty = False

    def load(self):
        self.data = {}
        try:
            if self.path.stat().st_size > self.max_bytes:
                return self
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self
            for key, samples in raw.items():
                if not isinstance(samples, list):
                    continue
                valid = [item for item in samples if isinstance(item, dict)
                         and item.get("status") in {"success", "failed", "timeout"}
                         and type(item.get("time")) in (int, float)]
                if valid:
                    self.data[key] = deque(valid[-20:], maxlen=20)
        except (OSError, ValueError, TypeError):
            self.data = {}
        return self

    @staticmethod
    def key(route, provider, node, url):
        return "\u001f".join((route, provider or "", node, probe_url_hash(url)))

    def record(self, route, provider, node, url, result, signature, fingerprint, source="full"):
        if result.status not in {"success", "failed", "timeout"}:
            return
        key = self.key(route, provider, node, url)
        if key not in self.data:
            self.data[key] = deque(maxlen=20)
        self.data[key].append({
            "status": result.status, "delay": result.delay, "time": time.time(),
            "source": source, "signature": signature, "fingerprint": fingerprint,
        })
        self.dirty = True

    def samples(self, route, provider, node, url, signature, fingerprint, source="full"):
        key = self.key(route, provider, node, url)
        return [item for item in self.data.get(key, ())
                if item.get("source") == source and item.get("signature") == signature
                and item.get("fingerprint") == fingerprint]

    def score(self, route, provider, node, url, threshold, signature, fingerprint, now=None):
        samples = self.samples(route, provider, node, url, signature, fingerprint)
        return quality_score(samples, threshold, now=now)

    def prune(self, valid_keys):
        valid = set(valid_keys)
        for key in tuple(self.data):
            if key not in valid:
                self.data.pop(key, None)
                self.dirty = True

    def save(self):
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {key: list(samples) for key, samples in self.data.items()}
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        while len(encoded) > self.max_bytes and payload:
            oldest = min(payload, key=lambda key: max(
                (item.get("time", 0) for item in payload[key]), default=0
            ))
            payload.pop(oldest)
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > self.max_bytes:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(encoded)
        tmp.replace(self.path)
        self.data = {key: deque(samples[-20:], maxlen=20) for key, samples in payload.items()}
        self.dirty = False


def probe_shard(settings, groups, proxies, valid, controller_cls):
    """Probe one URL union with one group request when possible, then fill gaps."""
    from monitor import Controller, members, settings_for_group

    groups = tuple(groups)
    if not groups:
        return {}
    by_group = {group: set(members(proxies, group)) for _route, group in groups}
    union = set().union(*by_group.values()) if by_group else set()
    if not union:
        return {}
    if not valid():
        return {}
    best = max(groups, key=lambda item: len(by_group[item[1]] & union))
    best_group = best[1]
    api = controller_cls(settings_for_group(settings, best_group))
    url = api.s.url
    found = {}
    try:
        response = api.group_delay(best_group, url=url, timeout_ms=max(15000, api.s.threshold * 2 + 10000))
        if not isinstance(response, dict):
            raise ValueError("invalid group delay response")
        for node, delay in response.items():
            if node in union and type(delay) is int and delay > 0:
                found[node] = ProbeResult("success", delay, "group", url)
    except Exception:
        found = {}

    missing = sorted(union - found.keys())
    results = {}
    for route, group in groups:
        for node in by_group[group]:
            if node in found:
                results[(route, node)] = found[node]
    if not missing:
        return results

    from concurrent.futures import ThreadPoolExecutor
    def fallback(node):
        return node, api.delay_result(node, url=url) if valid() else ProbeResult("cancelled", None, "node", url)
    with ThreadPoolExecutor(max_workers=min(8, len(missing))) as executor:
        fallback_results = dict(executor.map(fallback, missing))
    for route, group in groups:
        for node in by_group[group]:
            if node in fallback_results:
                results[(route, node)] = fallback_results[node]
    return results
