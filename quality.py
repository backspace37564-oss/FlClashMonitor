"""Progressive probe execution and privacy-bounded node quality history."""

from collections import Counter, deque
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
from statistics import median
import threading
from functools import lru_cache
import time
from urllib.parse import urlsplit, urlunsplit

from file_ops import atomic_write
from source_priority import LOCAL_ID
from standalone import pair_policy, probe_copies


@dataclass(frozen=True)
class ProbeResult:
    status: str
    delay: int | None
    source: str
    url: str = field(repr=False)


@lru_cache(maxsize=64)
def probe_url_hash(url):
    parsed = urlsplit(str(url or ""))
    safe = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return hashlib.sha256(safe.encode("utf-8")).hexdigest()[:16]


def quality_url_hash(url):
    """A query can select a different service. Fragments never reach it."""
    target = str(url or "").partition("#")[0]
    return hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]


def probe_policy(policy):
    return quality_url_hash(policy["probe_url"]), policy["threshold"]


def _history_label(label):
    # Provider and node captions can themselves be pasted subscription links.
    if any(marker in label for marker in ("://", "?", "@", "=", "\x1f")):
        return "#" + hashlib.sha256(label.encode("utf-8")).hexdigest()[:32]
    return label


_PROTOCOLS = {name.lower(): name for name in (
    "HTTP", "HTTPS", "SOCKS5", "SS", "SSR", "Shadowsocks", "ShadowsocksR",
    "VMess", "VLESS", "Trojan", "Hysteria", "Hysteria2", "TUIC", "WireGuard",
    "Snell", "SSH", "AnyTLS", "Mieru", "Naive", "MASQUE", "TrustTunnel",
)}


@dataclass
class ProbeSummary:
    """Only counts, allowlisted protocols and local ordinals leave the probe."""
    counts: Counter
    protocols: dict
    sources: dict

    def transport_note(self):
        """Only contrast outcomes from the same probe, not skipped or missing rows."""
        ssh = self.protocols.get('SSH', {})
        if not ssh.get('success'):
            return ''
        failed = []
        for protocol in ('WireGuard', 'TUIC', 'Hysteria2'):
            stats = self.protocols.get(protocol, {})
            negative = stats.get('failed', 0) + stats.get('timeout', 0)
            if negative and negative == sum(stats.values()):
                failed.append(protocol)
        if not failed:
            return ''
        return ('本次 ' + '、'.join(failed) + ' 未测通，SSH 可达。'
                '网页可先试 SSH。需要 UDP 的应用请单独复测，暂不能确定故障位置。')

    def text(self):
        def breakdown(groups):
            rows = sorted(groups.items(), key=lambda entry: -sum(entry[1].values()))
            parts = [f"{label} {counts['success']}/{sum(counts.values())}" for label, counts in rows[:4]]
            if len(rows) > 4:
                parts.append(f"等 {len(rows)} 类")
            return "、".join(parts)

        c = self.counts
        text = (f"成功 {c['success']}，超时 {c['timeout']}，未连通 {c['failed']}，"
                f"跳过 {c['skipped']}，控制器限流 {c['throttled']}")
        if c['unreported']:
            text += f"，整组未返回 {c['unreported']}（可在全部节点单测）"
        if self.protocols:
            text += f" · 协议（成功/总数）{breakdown(self.protocols)} · 来源 {breakdown(self.sources)}"
        if note := self.transport_note():
            text += ' · ' + note
        return text


def probe_summary(statuses, data):
    counts, protocols, sources = Counter(), {}, {}
    labels = {}
    for name, status in statuses.items():
        meta = data.get(name, {})
        protocol = _PROTOCOLS.get(str(meta.get("type", "")).lower(), "其他")
        source = meta.get("rw-source") or meta.get("provider-name") or meta.get("provider") or ""
        label = labels.setdefault(str(source), f"#{len(labels) + 1}")
        counts[status] += 1
        protocols.setdefault(protocol, Counter())[status] += 1
        sources.setdefault(label, Counter())[status] += 1
    return ProbeSummary(counts, protocols, sources)


def grade_for_score(score):
    if score >= 85:
        return "A", "优秀"
    if score >= 70:
        return "B", "良好"
    if score >= 55:
        return "C", "一般"
    return "D", "较差"


def node_fingerprint(item, *, runtime=True):
    return {
        "server": item.get("server", ""),
        "port": item.get("port", ""),
        "type": item.get("type", ""),
        "provider": item.get("provider-name") or item.get("provider") or "",
        **({"id": item["id"]} if runtime and item.get("id") is not None else {}),
        **{k: item[k] for k in ("rw-source", "rw-original") if item.get(k)},
        **({"revision": item["rw-revision"]} if item.get("rw-revision") else {}),
    }


@lru_cache(maxsize=2048)
def _hash_identity(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _identity(fingerprint):
    if isinstance(fingerprint, str) and len(fingerprint) == 32:
        return fingerprint
    return _hash_identity(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")))


def runtime_source_key(item):
    """In-flight scope only. A local subscription may reuse the same public label and ID."""
    return item.get('id'), item.get(LOCAL_ID)


def node_identity(item):
    return _identity(node_fingerprint(item))


class QualitySnapshotChanged(ValueError):
    def __init__(self, snapshot):
        super().__init__("订阅节点已变化，已丢弃本批结果，稍后重新评估。")
        self.snapshot = snapshot


def subscription_layout(proxies, bindings):
    """Snapshot only the fields that participate in persisted quality identity."""
    groups = {}
    nodes = {}
    for name, item in proxies.items():
        if "all" in item:
            groups[name] = list(item.get("all") or [])
        else:
            # A live ID fences a node's own samples, not the entire subscription.
            nodes[name] = node_fingerprint(item, runtime=False) | {"testUrl": item.get("testUrl", "")}
    return {"groups": groups, "nodes": nodes, "bindings": dict(bindings)}


def layout_signature(layout):
    payload = json.dumps(layout, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def subscription_signature(proxies, bindings):
    return layout_signature(subscription_layout(proxies, bindings))


HISTORY_WINDOW = 86400
STALE_AFTER = 7200
CLOCK_SKEW = 60


def _evidence(samples, now):
    # Transport errors, skipped requests and diagnostic controls say nothing
    # about reachability. Rows without a source are legacy full samples.
    values = [item for item in samples if isinstance(item, dict)
              and item.get("source", "full") == "full"
              and (item.get("status") in ("timeout", "failed") or
                   (item.get("status") == "success" and type(item.get("delay")) is int
                    and 0 < item["delay"] <= 600000))]
    stale = False
    if now is not None and values:
        # Twenty hourly scans fit in one day. Do not revive much older history
        # with a single new sample, or let a bad system clock keep it current.
        values = [item for item in values if type(item.get("time")) in (int, float)
                  and now - HISTORY_WINDOW <= item["time"] <= now + CLOCK_SKEW]
        stale = not values or max(item["time"] for item in values) < now - STALE_AFTER
    if all(type(item.get("time")) in (int, float) for item in values):
        values.sort(key=lambda item: item["time"])
    return values, stale


def _recent(values, stale):
    """The last valid full scan is evidence about its target, not live traffic."""
    if stale or not values:
        return ('stale' if stale else 'unknown'), 0, ''
    last = values[-1]['status']
    if last == 'success':
        if len(values) > 1 and values[-2]['status'] != 'success':
            return 'recovering', 0, '刚恢复'
        return last, 0, ''
    streak = 0
    for item in reversed(values):
        if item['status'] == 'success':
            break
        streak += 1
    reason = '超时' if all(item['status'] == 'timeout' for item in values[-streak:]) else '未连通'
    return last, streak, ('上轮' if streak == 1 else f'连续 {streak} 轮') + reason


def _assessment(values, threshold, stale, score, recent_text):
    """Assess observed connectivity only. No inference about bandwidth, IP or accounts."""
    count = len(values)
    delays = [item['delay'] if item['status'] == 'success' else None for item in values]
    good = [delay for delay in delays if delay is not None]
    ok = len(good)
    rate = ok / count if count and not stale else None
    center = median(good) if good and not stale else None
    jitter = median(abs(x - center) for x in good) if center is not None and ok >= 3 else None
    stability = None
    if count >= 5 and jitter is not None:
        # Both adjacent probes must succeed with a difference within 25% of
        # the median (20 ms floor for short paths).
        tolerance = max(20, center / 4)
        stability = sum(a is not None and b is not None and abs(a-b) <= tolerance
                        for a, b in zip(delays, delays[1:])) / (count - 1)

    label = '数据过期' if stale else '观察中' if count < 5 else '已评估'
    purposes = dict.fromkeys(('browsing', 'interactive', 'continuous'), label)
    if stale:
        text = '数据过期，请重新评估。'
    elif count < 5:
        text = f'观察中 · 可达 {ok}/{count}，满 5 轮再评估用途。' if count else '观察中 · 暂无有效样本。'
    else:
        # Display-only suitability rules, never used to select a node.
        browsing = rate >= .8 and center <= 2 * threshold
        interactive = (rate >= .9 and center <= min(300, threshold)
                       and jitter <= 60 and stability >= .75)
        continuous = rate >= .95 and stability >= .8 and center <= 2 * threshold
        purposes = {k: '较适合' if v else '需留意' for k, v in (
            ('browsing', browsing), ('interactive', interactive), ('continuous', continuous))}
        if not ok:
            purposes = dict.fromkeys(purposes, '未连通')
        elif recent_text:
            purposes = dict.fromkeys(purposes, '待复测')
        text = f'可达 {ok}/{count}'
        if center is not None:
            text += f' · 中位 {center:g} ms'
        if jitter is not None:
            text += f' · 波动 MAD {jitter:g} ms · 相邻稳定 {stability:.0%}'
        else:
            text += ' · 成功样本不足，暂不判断波动'
        if not recent_text:
            text += (f"。网页浏览{purposes['browsing']}，实时交互{purposes['interactive']}，"
                     f"持续会话{purposes['continuous']}。")
    if recent_text:
        text = f'最近完整评估 · {recent_text}，建议复测。' + text
    return dict(label=label, text=text, count=count, successes=ok, reachability=rate,
                median_ms=center, jitter_ms=jitter, stability=stability, purposes=purposes,
                score=score if count >= 5 and not stale else None)


def assess_quality(samples, threshold, now=None):
    """Return purpose hints and observed ratios (0..1) for one node and target.

    Pass QualityStore.samples(...) and now=time.time() for persisted data.
    Unavailable measurements are None. Five valid full rounds unlock verdicts.
    """
    return quality_score(samples, threshold, now)['assessment']


def quality_score(samples, threshold, now=None):
    """Keep tentative scoring at three rounds and unlock purpose ratings at five."""
    values, stale = _evidence(samples, now)
    result = _score(values, threshold, stale)
    status, streak, text = _recent(values, stale)
    result.update(recent_status=status, failure_streak=streak, recent_text=text,
                  history_recommend=result['recommend'])
    if text:
        result['recommend'] = False
        if result['history_recommend'] or result['grade'] in ('A', 'B', 'C'):
            result.update(grade='—', label=text)
    result['assessment'] = _assessment(values, threshold, stale, result['score'], text)
    return result


def _score(values, threshold, stale):
    count = len(values)
    if stale:
        return {"score": None, "grade": "—", "label": "数据过期", "count": count,
                "recommend": False, "stale": True}
    if count < 3:
        return {"score": None, "grade": "—", "label": "样本不足", "count": count,
                "recommend": False, "stale": stale}
    successful = [item["delay"] for item in values if item.get("status") == "success"
                  and type(item.get("delay")) is int and item["delay"] > 0]
    success_ratio = len(successful) / count
    if not successful:
        return {"score": 0, "grade": "D", "label": "不可用", "count": count,
                "recommend": False, "stale": stale}
    center = median(successful)
    deviations = [abs(value - center) for value in successful]
    mad = median(deviations)
    latency_ratio = max(0.0, min(1.0, 1 - center / (max(1, threshold) * 2)))
    stability_ratio = max(0.0, 1 - mad / center) if len(successful) >= 3 else 0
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
    return {"score": score, "grade": grade, "label": label, "count": count,
            "recommend": recommend and not stale, "stale": stale, "median": round(center, 1)}


def _copy_score(result):
    assessment = result['assessment']
    return {**result, 'assessment': {**assessment, 'purposes': assessment['purposes'].copy()}}


def _pack_sample(item, anchor):
    """Keep one standalone row per key. Older rows can reuse its endpoint identity."""
    if (item is anchor or item.get("signature") != anchor.get("signature")
            or item.get("fingerprint") != anchor.get("fingerprint")):
        return item
    code = item["delay"] if item["status"] == "success" else -1 if item["status"] == "failed" else 0
    packed = [round(item["time"] * 1000), code]
    if item.get("source") != anchor.get("source"):
        packed.append(item.get("source"))
    return packed


def _unpack_sample(item, anchor):
    if isinstance(item, dict):
        return item
    if (not isinstance(anchor, dict) or not isinstance(item, list) or len(item) not in (2, 3)
            or type(item[0]) is not int or not 0 <= item[0] < 10**15
            or type(item[1]) is not int or not -1 <= item[1] <= 600000):
        return {}
    code = item[1]
    return {**anchor, "time": item[0] / 1000,
            "status": "success" if code > 0 else "timeout" if code == 0 else "failed",
            "delay": code if code > 0 else None, "source": item[2] if len(item) == 3 else anchor.get("source")}


class QualityStore:
    def __init__(self, path, max_bytes=1_000_000):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self._display_cache = {}
        self.data = {}
        self.dirty = False
        self.load_warning = ""
        self.save_blocked = False

    def load(self):
        self._display_cache.clear()
        self.data = {}
        self.load_warning = ""
        self.save_blocked = False
        self.dirty = False
        try:
            size = self.path.stat().st_size
            if size > max(self.max_bytes, 8 * 1024 * 1024):
                self.save_blocked = True
                self.load_warning = "质量历史过大，已保留原文件。本次评分只在内存中保留。"
                return self
            if size > self.max_bytes:
                self.dirty = True
                self.load_warning = "质量历史超过保存上限，下次保存时将优先保留近期评分样本。"
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("质量历史格式错误")
            for key, samples in raw.items():
                if not isinstance(samples, list) or not samples:
                    continue
                expanded = (_unpack_sample(item, samples[-1]) for item in samples[-20:])
                valid = [item for item in expanded if isinstance(item, dict)
                         and item.get("status") in ("success", "failed", "timeout")
                         and type(item.get("time")) in (int, float) and 0 <= item["time"] < 10**12
                         and math.isfinite(item["time"])
                         and (item["status"] != "success" or
                              (type(item.get("delay")) is int and 0 < item["delay"] <= 600000))]
                if valid:
                    # v3.1 samples stored endpoint coordinates. Migrate in memory,
                    # retain old scores and only serialize the opaque identifier.
                    samples = deque(maxlen=20)
                    for item in valid[-20:]:
                        if not isinstance(item.get("fingerprint"), str):
                            item["fingerprint"] = _identity(item.get("fingerprint"))
                            self.dirty = True
                        samples.append(item)
                    self.data[key] = samples
        except FileNotFoundError:
            pass
        except OSError:
            self.save_blocked = True
            self.load_warning = "质量历史暂时无法读取，已保留原文件。本次评分只在内存中保留。"
        except (ValueError, TypeError, OverflowError, RecursionError):
            self.data = {}
            if self._preserve_corrupt():
                self.load_warning = "节点质量历史读取失败，已保留损坏副本并重置评分历史。"
            else:
                self.save_blocked = True
                self.load_warning = "质量历史异常，无法备份原文件。本次评分只在内存中保留。"
        return self

    def _preserve_corrupt(self):
        try:
            if not self.path.exists():
                return
            target = self.path.with_name(f"{self.path.name}.corrupt-{time.time_ns()}")
            self.path.replace(target)
            corrupts = sorted(
                self.path.parent.glob(f"{self.path.name}.corrupt-*"),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for old in corrupts[3:]:
                old.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @staticmethod
    def key(route, provider, node, url):
        return "\u001f".join((route, _history_label(provider or ""), _history_label(node), quality_url_hash(url)))

    def record(self, route, provider, node, url, result, signature, fingerprint, source="full"):
        if (result.status not in {"success", "failed", "timeout"}
                or (result.status == "success" and (type(result.delay) is not int or not 0 < result.delay <= 600000))
                or (result.url and quality_url_hash(result.url) != quality_url_hash(url))):
            return
        key = self.key(route, provider, node, url)
        self._display_cache.pop(key, None)
        if key not in self.data:
            self.data[key] = deque(maxlen=20)
        window = self.data[key]
        if len(window) == window.maxlen and window[0].get("source") == "full":
            # Frequent lightweight checks must not wipe the last five full scans.
            if sum(item.get("source") == "full" for item in window) <= 5:
                for index, item in enumerate(window):
                    if item.get("source") != "full":
                        del window[index]
                        break
        window.append({
            "status": result.status, "delay": result.delay, "time": time.time(),
            "source": source, "signature": signature, "fingerprint": _identity(fingerprint),
        })
        self.dirty = True

    def samples(self, route, provider, node, url, signature, fingerprint, source="full"):
        key = self.key(route, provider, node, url)
        entries = self.data.get(key)
        if not entries:
            return []
        identity = _identity(fingerprint)
        return [item for item in entries
                if item.get("source") == source and item.get("signature") == signature
                and item.get("fingerprint") == identity]

    def score(self, route, provider, node, url, threshold, signature, fingerprint, now=None):
        samples = self.samples(route, provider, node, url, signature, fingerprint)
        return quality_score(samples, threshold, now=now)

    def display_score(self, route, provider, node, url, threshold, signature, fingerprint, now):
        # UI only. Reuse computed statistics until a sample ages in/out, a new
        # result arrives or the policy, subscription, node or clock changes.
        key = self.key(route, provider, node, url)
        if key not in self.data:
            return quality_score((), threshold)
        cached = self._display_cache.get(key)
        if cached:
            start, end, limit, sig, identity, result = cached
            if (start <= now <= end and threshold == limit and signature == sig
                    and identity == fingerprint):
                return _copy_score(result)
        samples = self.samples(route, provider, node, url, signature, fingerprint)
        result = quality_score(samples, threshold, now)
        end = now + 30
        for item in samples:
            stamp = item["time"]
            if stamp > now + CLOCK_SKEW:
                end = min(end, math.nextafter(stamp - CLOCK_SKEW, -math.inf))
            elif stamp + STALE_AFTER >= now:
                end = min(end, stamp + STALE_AFTER)
            elif stamp + HISTORY_WINDOW >= now:
                end = min(end, stamp + HISTORY_WINDOW)
        self._display_cache[key] = (now, end, threshold, signature, dict(fingerprint), _copy_score(result))
        return result

    def prune(self, valid_keys, *, pending_routes=()):
        valid = set(valid_keys)
        for key in tuple(self.data):
            if key not in valid and key.partition("\u001f")[0] not in pending_routes:
                self.data.pop(key, None)
                self._display_cache.pop(key, None)
                self.dirty = True

    def save(self):
        if self.save_blocked or not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # First reserve a scorable window for each retained key, then distribute
        # spare bytes across the newest keys. Count UTF-8 bytes including framing.
        def encode(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        rows = sorted(((key, samples) for key, samples in self.data.items() if samples),
                      key=lambda row: row[1][-1]["time"], reverse=True)
        parts = {}
        pending = []
        remaining = self.max_bytes - 2
        for key, samples in rows:
            if remaining < 10:
                break
            anchor = samples[-1]
            full = [i for i in range(len(samples) - 1, -1, -1)
                    if samples[i].get("source") == "full"
                    and samples[i].get("signature") == anchor.get("signature")
                    and samples[i].get("fingerprint") == anchor.get("fingerprint")]
            selected = {len(samples) - 1, *full[:3]}
            first = {i: encode(_pack_sample(samples[i], anchor)) for i in selected}
            key_bytes = encode(key)
            cost = len(key_bytes) + 3 + bool(parts) + sum(map(len, first.values())) + len(first) - 1
            if cost > remaining:
                continue
            parts[key_bytes] = first
            remaining -= cost
            extra = [*full[3:5], *(i for i in range(len(samples) - 2, -1, -1)
                                    if i not in selected and i not in full[3:5])]
            pending.append((samples, first, extra))
        for offset in range(19):
            if remaining < 5:
                break
            more = False
            for samples, first, extra in pending:
                if offset >= len(extra):
                    continue
                more = True
                i = extra[offset]
                value = encode(_pack_sample(samples[i], samples[-1]))
                if len(value) + 1 <= remaining:
                    first[i] = value
                    remaining -= len(value) + 1
            if not more:
                break
        encoded = b"{" + b",".join(k + b":[" + b",".join(v[i] for i in sorted(v)) + b"]"
                                   for k, v in parts.items()) + b"}"
        if len(encoded) > self.max_bytes:
            return
        atomic_write(self.path, encoded, durable=False)
        # Disk trimming must not erase the live confidence window for large pools.
        self.dirty = False


BACKGROUND_RECHECK = 90 * 60


def background_deferred_nodes(store, settings, groups, proxies, signature, *, now):
    """Plan one automatic shard with wall time on the history owner's thread.

    A shared node needs agreement from every route. Explicit checks omit this plan.
    """
    from monitor import (RELIABILITY_ROUTES, candidate_pool, group_policy, measurement_members,
                         nested_node, prefer_same_region)

    if not signature or not store.data:
        return frozenset()
    deferred, required = set(), set()
    for route, group in groups:
        names = measurement_members(proxies, group, settings)
        policy = group_policy(settings, group)
        if route in RELIABILITY_ROUTES or policy.get(pair_policy.FIELD) or nested_node(proxies, group, settings):
            required.update(names)
            continue
        pool = candidate_pool(proxies, group, policy)
        required.update((pool.current, policy['pinned_node']))
        healthy, failed = set(), {}
        for name in names:
            meta = proxies.get(name, {})
            rows = store.samples(route, meta.get('provider-name', ''), name, policy['probe_url'],
                                 signature, node_fingerprint(meta))
            values, stale = _evidence(rows, now)
            if stale or not values:
                continue
            last = values[-1]
            if last['status'] == 'success':
                healthy.add(name)
            elif (len(values) >= 5 and last['time'] - values[0]['time'] >= 2 * 3600
                  and 0 <= now - last['time'] < BACKGROUND_RECHECK
                  and all(v['status'] != 'success' for v in values)):
                failed[name] = last['time']

        if healthy.isdisjoint(pool.nodes if pool.regions else names):
            required.update(names)
            continue
        # Keep a configured local alternative in rotation even if all of them failed.
        alternatives = prefer_same_region([n for n in pool.nodes if n != pool.current],
                                          pool.current, pool.regions, proxies)
        if alternatives and all(n in failed for n in alternatives):
            required.add(min(alternatives, key=failed.get))
        required.update(n for n in names if n not in failed)
        deferred.update(failed)
    return frozenset(deferred - required)


class ShardResults(dict):
    """Only measured rows enter the scan. Count saved single requests once across routes."""
    deferred_count = 0


def probe_shard(settings, groups, proxies, valid, controller_cls, *, expected_signature=None, skip_nodes=(),
                only_nodes=None, report=None, snapshot_guard=None, review_timeout_ms=None, deferred_nodes=()):
    """Share a request only within a single target and timeout policy.

    Only scheduled full scans pass deferred_nodes. On completion read
    getattr(results, 'deferred_count', 0) before copying the measured rows.
    """
    from monitor import (ControllerHTTPError, ProbeUnavailable, RELIABILITY_ROUTES,
                         bind_probe_snapshot, candidate_pool, group_policy, measurement_members,
                         nested_node, settings_for_group)

    groups = tuple(groups)
    if not groups:
        return {}
    if review_timeout_ms is not None:
        if (len(groups) != 1 or expected_signature is None or only_nodes is None
                or not 1 <= len(only_nodes) <= 3 or type(review_timeout_ms) is not int
                or not 1 <= review_timeout_ms <= 8000):
            raise ValueError("复核仅允许在已核验的分组内小范围抽样。")
    if len({probe_policy(group_policy(settings, group)) for _, group in groups}) != 1:
        raise ValueError("不同测速目标或阈值须分批评估。")
    protected = {settings.route_bindings.get(slot) for slot in RELIABILITY_ROUTES}
    for slot, group in groups:
        if slot in RELIABILITY_ROUTES or group in protected:
            if (review_timeout_ms is not None or len(groups) != 1 or only_nodes is None
                    or snapshot_guard is None or expected_signature is None
                    or set(only_nodes) != {proxies.get(group, {}).get("now")}):
                raise ValueError("该组仅允许核对当前节点。")
    skip_nodes = set(skip_nodes)
    by_group = {group: set(measurement_members(proxies, group, settings)).difference(skip_nodes)
                for _route, group in groups}
    if only_nodes is not None:
        for names in by_group.values():
            names.intersection_update(only_nodes)
    union = set().union(*by_group.values()) if by_group else set()
    if not union:
        return {}
    if not valid():
        return {}
    # Never turn a cheap group read into N requests. Delay only individual
    # fallbacks; any positive result in the group response wins immediately.
    deferred = union.intersection(deferred_nodes) if only_nodes is None and expected_signature else set()
    for _, group in groups:
        if not deferred:
            break
        policy = group_policy(settings, group)
        if policy.get(pair_policy.FIELD) or nested_node(proxies, group, settings):
            deferred.difference_update(by_group[group])
        deferred.discard(proxies[group].get('now'))
        deferred.discard(policy['pinned_node'])
    # A mixed group request would also test DIRECT and nested selectors.
    safe_groups = [pair for pair in groups if by_group[pair[1]] and
                   by_group[pair[1]] == set(proxies[pair[1]].get("all") or ())]
    best = max(safe_groups or groups, key=lambda item: len(by_group[item[1]] & union))
    best_group = best[1]
    api = controller_cls(settings_for_group(settings, best_group))
    bind_probe_snapshot(api, proxies)
    url = api.s.url
    identities = {n: runtime_source_key(proxies.get(n, {})) for n in union | skip_nodes}
    paths = {g: (proxies[g].get("now"), node) for _,g in groups if (node := nested_node(proxies, g, settings))}

    def checkpoint():
        # Extra boundaries are local checks, never an extra controller GET per node.
        guard = getattr(snapshot_guard, "checkpoint", None)
        if guard is not None and valid():
            guard()

    def check_snapshot():
        if expected_signature is not None and valid():
            checkpoint()
            fresh = api.proxies()
            if (subscription_signature(fresh, settings.route_bindings) != expected_signature
                    or (deferred and any(fresh.get(g, {}).get('now') in deferred for _, g in groups))
                    or any((fresh.get(g, {}).get("now"), nested_node(fresh, g, settings)) != tracked
                           for g, tracked in paths.items())
                    or any(runtime_source_key(fresh.get(n, {})) != ident for n, ident in identities.items())
                    or (snapshot_guard is not None and not snapshot_guard(fresh))):
                raise QualitySnapshotChanged(fresh)

    check_snapshot()
    if not valid():
        return {}
    copies = probe_copies.runtime_keys(api, proxies)
    if review_timeout_ms is not None:
        # Serial checks preserve the representative order. A refused or limited
        # request aborts immediately, including any remaining snapshot reads.
        route = groups[0][0]
        reviewed = {}
        ordered = (n for n in dict.fromkeys(only_nodes) if n in union)
        for name, peers in probe_copies.batches(ordered, copies).items():
            if not valid():
                return {}
            checkpoint()
            sample = api.delay_result(name, url=url, timeout_ms=review_timeout_ms)
            checkpoint()
            if isinstance(sample, ProbeResult) and sample.url == url:
                for peer in peers:
                    reviewed[route, peer] = sample
        check_snapshot()
        return reviewed if valid() else {}
    found = {}
    try:
        checkpoint()
        response = api.group_delay(
            best_group, url=url, timeout_ms=min(45000, max(15000, api.s.threshold * 2 + 10000))
        ) if safe_groups and only_nodes is None and union.isdisjoint(copies) else {}
        checkpoint()
        if not isinstance(response, dict):
            raise ValueError("invalid group delay response")
        for node, delay in response.items():
            if node in by_group[best_group] and type(delay) is int and delay > 0:
                found[node] = ProbeResult("success", delay, "group", url)
    except (ProbeUnavailable, ControllerHTTPError):
        raise
    except (OSError, ValueError, TypeError, KeyError):
        found = {}

    missing = sorted(union - found.keys())
    results = ShardResults()
    for route, group in groups:
        for node in by_group[group]:
            if node in found:
                results[(route, node)] = found[node]
    if not missing or not valid():
        check_snapshot()
        return results if valid() else {}

    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    stop = threading.Event()

    def fallback(node):
        if stop.is_set() or not valid():
            return node, ProbeResult("cancelled", None, "node", url)
        try:
            checkpoint()
            # Browsing a large inventory should remain cancellable even with
            # a two-minute policy threshold. Do not change scheduled checks.
            if only_nodes is not None and api.s.threshold > 8000:
                sample = api.delay_result(node, url=url, timeout_ms=8000)
            else:
                sample = api.delay_result(node, url=url)
            checkpoint()
            if not isinstance(sample, ProbeResult) or sample.url != url:
                sample = ProbeResult("skipped", None, "node", url)
            return node, sample
        except (ProbeUnavailable, ControllerHTTPError) as exc:
            stop.set()
            return node, exc

    preferred = [group_policy(settings, group).get('pinned_node') for _,group in groups]
    preferred.extend(proxies.get(group, {}).get('now') for _,group in groups)
    requests_by_name = probe_copies.batches(missing, copies, preferred)
    limit = min(5 if getattr(api,'independent_controller',False) is True else 8, len(requests_by_name))
    later = {n for n, peers in requests_by_name.items() if deferred.issuperset(peers)} if deferred else set()
    remaining = (n for n in requests_by_name if n not in later)
    fallback_results, pending = {}, set()
    with ThreadPoolExecutor(max_workers=limit) as executor:
        while True:
            while len(pending) < limit and not stop.is_set() and valid():
                node = next(remaining, None)
                if node is None:
                    break
                pending.add(executor.submit(fallback, node))
            if not pending:
                if not later or stop.is_set() or not valid():
                    break
                # A good result on another route or outside the selected regions
                # cannot hide an outage. Finish those routes in the same batch.
                good = set(found)
                good.update(n for n, sample in fallback_results.items() if sample.status == 'success')
                required = set()
                for _, group in groups:
                    pool = candidate_pool(proxies, group, group_policy(settings, group))
                    if good.isdisjoint(pool.nodes if pool.regions else by_group[group]):
                        required.update(by_group[group])
                retry = [n for n in later if not required.isdisjoint(requests_by_name[n])]
                results.deferred_count = len(later) - len(retry)
                later.clear()
                remaining = iter(sorted(retry))
                continue
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for task in done:
                if task.cancelled():
                    continue
                name, value = task.result()
                fallback_results.update(dict.fromkeys(requests_by_name[name], value))
                if report is not None and not stop.is_set() and valid():
                    report(len(fallback_results), len(missing))
            if stop.is_set() or not valid():
                stop.set()
                for task in pending:
                    task.cancel()
    errors = {n: value for n, value in fallback_results.items()
              if isinstance(value, (ProbeUnavailable, ControllerHTTPError))}
    error = max(errors.values(), key=lambda exc: exc.retry_after or 0, default=None)
    if error is not None:
        error.blocked_nodes = tuple(errors)
    try:
        check_snapshot()
    except Exception as exc:
        if error is None:
            raise
        # A final snapshot failure invalidates all samples, not the server's
        # Retry-After. Preserve the larger backoff if that read also failed.
        if isinstance(exc, (ProbeUnavailable, ControllerHTTPError)) and (exc.retry_after or 0) > (error.retry_after or 0):
            error = exc
        error.partial_results = {}
        error.unverified = True
        raise error from None
    if not valid():
        if error is not None:
            error.partial_results = {}
            raise error
        return {}
    for route, group in groups:
        for node in by_group[group]:
            sample = fallback_results.get(node)
            if isinstance(sample, ProbeResult) and sample.status != "cancelled":
                results[(route, node)] = sample
    if error is not None:
        error.partial_results = results
        raise error
    return results
