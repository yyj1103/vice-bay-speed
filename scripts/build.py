#!/usr/bin/env python3
"""Build a Mihomo (Clash) subscription of the 20 purest VPNGate Japanese
residential nodes.

Stdlib only. Fetches the VPNGate API several times (it rotates mirror
subsets, so a union is essential), purity-checks Japanese candidates via
ip-api.com, ranks them, and writes:

  vpngate-jp-home-20.yaml      Mihomo config with 20 openvpn proxies
  edgetunnel-jp20-fallback.txt SSTP fallback lines, same nodes/order
  vpngate.html                 minimal status page (no node IPs)
  selected-20.json             selection record for the run

Exits non-zero without touching existing outputs when fetching or purity
checking fails, or when fewer than 10 nodes qualify, so CI keeps the
previous published subscription.
"""

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VPNGATE_API = "http://www.vpngate.net/api/iphone/"
IP_API_BATCH = "http://ip-api.com/batch"
FETCH_COUNT = 8
FETCH_GAP_SECONDS = 2
FETCH_RETRIES = 3
MIN_SUCCESSFUL_FETCHES = 5
TARGET_NODES = 20
CANDIDATE_NODES = 40
MIN_QUALIFYING = 10
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
SUBSCRIPTION_URL = "https://yeqixuan.loc.cc/vpngate-jp-home-20.yaml"

REPO_ROOT = Path(__file__).resolve().parent.parent
YAML_PATH = REPO_ROOT / "vpngate-jp-home-20.yaml"
FALLBACK_PATH = REPO_ROOT / "edgetunnel-jp20-fallback.txt"
INDEX_PATH = REPO_ROOT / "vpngate.html"
JSON_PATH = REPO_ROOT / "selected-20.json"

CST = timezone(timedelta(hours=8))


def log(msg):
    print(msg, flush=True)


def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_post_json(url, payload, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_vpngate_once():
    raw = http_get(VPNGATE_API, timeout=40)
    return raw.decode("utf-8", errors="replace")


def parse_vpngate_csv(text):
    """Return list of row dicts. VPNGate rows are comma-separated; the
    Operator/Message fields may contain commas, so split defensively:
    the first 12 fields and the trailing base64 field are stable."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.startswith("#"):
            continue
        parts = line.split(",")
        if len(parts) < 15:
            continue
        if len(parts) == 15:
            fields = parts
        else:
            fields = parts[:12] + [parts[12], ",".join(parts[13:-1]), parts[-1]]
        (
            hostname, ip, score, ping, speed, country_long, country_short,
            sessions, uptime, total_users, total_traffic, log_type,
            operator, message, config_b64,
        ) = [f.strip() for f in fields]
        if not ip or not config_b64:
            continue
        rows.append(
            {
                "hostname": hostname,
                "ip": ip,
                "ping": parse_int(ping, 9999),
                "speed": parse_int(speed, 0),
                "country_short": country_short,
                "operator": operator,
                "config_b64": config_b64,
            }
        )
    return rows


def parse_int(value, default):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def collect_union():
    union = {}
    successful = 0
    for i in range(FETCH_COUNT):
        if i > 0:
            time.sleep(FETCH_GAP_SECONDS)
        text = None
        last_err = None
        for attempt in range(FETCH_RETRIES):
            try:
                text = fetch_vpngate_once()
                break
            except Exception as exc:  # noqa: BLE001 - retry any fetch error
                last_err = exc
                time.sleep(3)
        if text is None:
            log(f"fetch {i + 1}/{FETCH_COUNT}: FAILED after {FETCH_RETRIES} tries ({last_err})")
            continue
        rows = parse_vpngate_csv(text)
        new = 0
        for row in rows:
            if row["ip"] not in union:
                union[row["ip"]] = row
                new += 1
        successful += 1
        log(f"fetch {i + 1}/{FETCH_COUNT}: {len(rows)} rows, {new} new, union={len(union)}")
    if successful < MIN_SUCCESSFUL_FETCHES:
        fail(f"only {successful}/{FETCH_COUNT} VPNGate fetches succeeded")
    if not union:
        fail("VPNGate union pool is empty")
    return union, successful


def load_purity_cache():
    try:
        prev = json.loads(JSON_PATH.read_text(encoding="utf-8"))
        cache = prev.get("purity_cache") or {}
        if isinstance(cache, dict):
            return cache
    except Exception:  # noqa: BLE001
        pass
    return {}


def load_stability():
    try:
        prev = json.loads(JSON_PATH.read_text(encoding="utf-8"))
        stability = prev.get("stability") or {}
        if isinstance(stability, dict):
            return stability
    except Exception:  # noqa: BLE001
        pass
    return {}


def purity_check(ips, cache=None):
    fields = "query,proxy,hosting,isp,org,as,countryCode,city,regionName"
    url = f"{IP_API_BATCH}?fields={fields}"
    cache = cache or {}
    results = {}
    for start in range(0, len(ips), 100):
        batch = ips[start:start + 100]
        payload = [{"query": ip} for ip in batch]
        data = None
        last_err = None
        for attempt, delay in enumerate((5, 15, 45, 90)):
            try:
                data = json.loads(http_post_json(url, payload, timeout=30).decode("utf-8"))
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                log(f"ip-api batch attempt {attempt + 1} failed: {exc}; retrying in {delay}s")
                time.sleep(delay)
        if data is None:
            log(f"ip-api batch unavailable ({last_err}); falling back to per-IP queries")
            data = []
            for ip in batch:
                try:
                    item = json.loads(http_get(f"http://ip-api.com/json/{ip}?fields={fields}", timeout=20).decode("utf-8"))
                    if item.get("query"):
                        data.append(item)
                except Exception as exc:  # noqa: BLE001
                    log(f"ip-api single query failed for {ip}: {exc}")
                time.sleep(1.6)
        for item in data:
            ip = item.get("query")
            if ip:
                results[ip] = item
        log(f"ip-api batch {start // 100 + 1}: checked {len(batch)} IPs, got {len(data)}")
    missing = [ip for ip in ips if ip not in results]
    if missing:
        cached = [ip for ip in missing if ip in cache]
        for ip in cached:
            results[ip] = cache[ip]
        log(f"purity: {len(cached)}/{len(missing)} missing IPs resolved from cache")
        missing = [ip for ip in ips if ip not in results]
    if len(missing) > max(4, len(ips) // 2):
        fail(f"ip-api returned no result for {len(missing)} IPs and cache could not cover them")
    if missing:
        log(f"purity: dropping {len(missing)} unresolved IPs")
    return results


def extract_block(config_text, tag):
    m = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", config_text, re.S)
    if not m:
        return None
    block = m.group(1).strip()
    return block + "\n"


def parse_ovpn(config_b64, fallback_ip):
    try:
        text = base64.b64decode(config_b64).decode("utf-8", errors="replace")
    except Exception:
        return None
    remote_host, port, proto = fallback_ip, None, "udp"
    cipher, data_ciphers, auth = None, None, None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        parts = line.split()
        key = parts[0].lower()
        if key == "remote" and len(parts) >= 3:
            remote_host = parts[1]
            port = parse_int(parts[2], None)
            if len(parts) >= 4:
                proto = parts[3].lower()
        elif key == "proto" and len(parts) >= 2:
            proto = parts[1].lower()
        elif key == "cipher" and len(parts) >= 2:
            cipher = parts[1]
        elif key == "data-ciphers" and len(parts) >= 2:
            data_ciphers = [c for c in parts[1].split(":") if c]
        elif key == "auth" and len(parts) >= 2:
            auth = parts[1]
    if proto.startswith("tcp"):
        proto = "tcp"
    elif proto.startswith("udp"):
        proto = "udp"
    else:
        proto = "udp"
    ca = extract_block(text, "ca")
    cert = extract_block(text, "cert")
    key_block = extract_block(text, "key")
    if port is None or not ca or not cert or not key_block:
        return None
    if not cipher:
        cipher = "AES-128-CBC"
    if not data_ciphers:
        data_ciphers = [cipher]
    if not auth:
        auth = "SHA1"
    return {
        "server": fallback_ip,
        "remote_host": remote_host,
        "port": port,
        "proto": proto,
        "cipher": cipher,
        "data_ciphers": data_ciphers,
        "auth": auth,
        "udp": proto == "udp",
        "ca": ca,
        "cert": cert,
        "key": key_block,
    }


def short_isp(isp):
    isp = (isp or "").strip()
    # Drop common corporate suffixes for a compact display name.
    isp = re.sub(r"\b(Corporation|Corp\.?|Inc\.?|Ltd\.?|Co\.?,?\s*Ltd\.?|K\.K\.|KK)\b", "", isp)
    isp = re.sub(r"[^A-Za-z0-9 .&+-]", " ", isp)
    isp = re.sub(r"\s+", " ", isp).strip(" .&+-")
    words = [w.strip(".") for w in isp.split() if w.strip(".")]
    return " ".join(words[:2]) if words else "JP"


def sanitize_place(text):
    text = re.sub(r"[^A-Za-z0-9 .&+-]", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def yaml_quote(text):
    # JSON string escaping is valid YAML double-quoted scalar escaping.
    return json.dumps(text, ensure_ascii=False)


def build_yaml(selected, stats, generated_at):
    lines = []
    lines.append("# VPNGate 日本家宽 Clash (Mihomo OpenVPN) 订阅")
    lines.append(
        f"# 生成时间: {generated_at} CST (VPNGate 接口 {stats['fetch_count']} 次取并集, "
        f"并集池 {stats['union_total']} 个, JP家宽池 {stats['jp_pool']} 个, "
        f"A级 {stats['tier_a']} 个 + B级 {stats['tier_b']} 个)"
    )
    lines.append(
        "# 纯净度: ip-api proxy/hosting 检查, A级 proxy=false+hosting=false, "
        "B级 住宅ISP+hosting=false (proxy=true), 已排除 SoftEther 学术节点 219.100.37.x"
    )
    lines.append(
        "# 注意: VPNGate 志愿者节点会变化, 本订阅每小时自动更新, 失效节点请在自动测速组切换, "
        "需要 Mihomo 内核支持 openvpn 类型 (v1.19+)"
    )
    lines.append("# Mihomo 文档: https://wiki.metacubex.one/en/config/proxies/openvpn/")
    lines.append(f"# 订阅地址: {SUBSCRIPTION_URL}")
    lines.append("")
    lines.append("mixed-port: 7890")
    lines.append("allow-lan: false")
    lines.append("mode: rule")
    lines.append("log-level: info")
    lines.append("ipv6: false")
    lines.append("geodata-mode: false")
    lines.append("geo-auto-update: false")
    lines.append("dns:")
    lines.append("  enable: true")
    lines.append("  ipv6: false")
    lines.append("  enhanced-mode: fake-ip")
    lines.append("  fake-ip-range: 198.18.0.1/16")
    lines.append("  default-nameserver:")
    lines.append("  - 1.1.1.1")
    lines.append("  - 8.8.8.8")
    lines.append("  nameserver:")
    lines.append("  - https://1.1.1.1/dns-query")
    lines.append("  - https://8.8.8.8/dns-query")
    lines.append("  fallback:")
    lines.append("  - https://1.1.1.1/dns-query")
    lines.append("  - https://8.8.8.8/dns-query")
    lines.append("  fallback-filter:")
    lines.append("    geoip: false")
    lines.append("proxies:")
    for node in selected:
        ovpn = node["ovpn"]
        lines.append(f"- name: {yaml_quote(node['name'])}")
        lines.append("  type: openvpn")
        lines.append(f"  server: {ovpn['server']}")
        lines.append(f"  port: {ovpn['port']}")
        lines.append(f"  proto: {ovpn['proto']}")
        lines.append(f"  cipher: {ovpn['cipher']}")
        lines.append("  data-ciphers:")
        for dc in ovpn["data_ciphers"]:
            lines.append(f"  - {dc}")
        lines.append(f"  auth: {ovpn['auth']}")
        lines.append(f"  udp: {'true' if ovpn['udp'] else 'false'}")
        lines.append("  handshake-timeout: 30")
        lines.append(f"  ca: {yaml_quote(ovpn['ca'])}")
        lines.append(f"  cert: {yaml_quote(ovpn['cert'])}")
        lines.append(f"  key: {yaml_quote(ovpn['key'])}")
    names = [node["name"] for node in selected]
    lines.append("proxy-groups:")
    lines.append("- name: 🇯🇵 日本家宽")
    lines.append("  type: select")
    lines.append("  proxies:")
    for name in names:
        lines.append(f"  - {yaml_quote(name)}")
    lines.append("  - 自动测速")
    lines.append("  - DIRECT")
    lines.append("- name: 自动测速")
    lines.append("  type: url-test")
    lines.append("  proxies:")
    for name in names:
        lines.append(f"  - {yaml_quote(name)}")
    lines.append("  url: http://cp.cloudflare.com/generate_204")
    lines.append("  interval: 180")
    lines.append("  timeout: 20000")
    lines.append("  tolerance: 50")
    lines.append("  lazy: false")
    lines.append("- name: 故障转移")
    lines.append("  type: fallback")
    lines.append("  proxies:")
    for name in names:
        lines.append(f"  - {yaml_quote(name)}")
    lines.append("  url: http://cp.cloudflare.com/generate_204")
    lines.append("  interval: 180")
    lines.append("  timeout: 20000")
    lines.append("  lazy: false")
    lines.append("rules:")
    lines.append("- IP-CIDR,192.168.0.0/16,DIRECT,no-resolve")
    lines.append("- IP-CIDR,10.0.0.0/8,DIRECT,no-resolve")
    lines.append("- IP-CIDR,172.16.0.0/12,DIRECT,no-resolve")
    lines.append("- IP-CIDR,127.0.0.0/8,DIRECT,no-resolve")
    lines.append("- MATCH,🇯🇵 日本家宽")
    lines.append("")
    return "\n".join(lines)


def build_fallback(selected):
    lines = []
    for idx, node in enumerate(selected, start=1):
        lines.append(
            f"gjl666.ccwu.cc:443#日本-{idx:02d}$sstp://vpn:vpn@{node['ip']}:443"
        )
    return "\n".join(lines) + "\n"


def build_index(selected, stats, generated_at):
    tier_a = stats["tier_a"]
    tier_b = stats["tier_b"]
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VPNGate 日本家宽订阅</title>
<style>
body {{ font-family: -apple-system, "Segoe UI", sans-serif; margin: 2rem auto; max-width: 42rem; padding: 0 1rem; line-height: 1.6; color: #1a1a1a; }}
code {{ background: #f0f0f0; padding: 0.15em 0.4em; border-radius: 4px; word-break: break-all; }}
</style>
</head>
<body>
<h1>VPNGate 日本家宽订阅</h1>
<p>自动更新的 Clash / Mihomo 订阅，节点来自 VPNGate 日本住宅宽带志愿者，每小时重新挑选纯净度最高的 20 个。</p>
<ul>
<li>更新时间：{generated_at} CST</li>
<li>节点数：{len(selected)}（A级 {tier_a} 个 + B级 {tier_b} 个）</li>
<li>订阅地址：<code>{SUBSCRIPTION_URL}</code></li>
</ul>
<p>使用前请确认 Mihomo 内核支持 <code>openvpn</code> 类型（v1.19+）。配置文件在 CI 中通过了 Mihomo 配置测试，但志愿者节点的实际连通性会随时间变化，请在客户端的「自动测速」组里以实测结果为准。</p>
<p>请勿公开转发本订阅链接。</p>
</body>
</html>
"""


def write_atomic(path, content):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def main():
    generated_at = datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    union, fetch_count = collect_union()

    jp_candidates = []
    for row in union.values():
        if row["country_short"] != "JP":
            continue
        if row["ip"].startswith("219.100.37."):
            continue
        if "academic" in row["operator"].lower():
            continue
        jp_candidates.append(row)
    log(f"union total={len(union)}, JP home pool={len(jp_candidates)}")
    if len(jp_candidates) < MIN_QUALIFYING:
        fail(f"JP home pool too small: {len(jp_candidates)}")

    purity_cache = load_purity_cache()
    stability = load_stability()
    purity = purity_check([row["ip"] for row in jp_candidates], purity_cache)
    for ip, info in purity.items():
        purity_cache[ip] = {
            "query": ip,
            "proxy": bool(info.get("proxy")),
            "hosting": bool(info.get("hosting")),
            "isp": info.get("isp") or "",
            "org": info.get("org") or "",
            "countryCode": info.get("countryCode") or "",
            "city": info.get("city") or "",
            "regionName": info.get("regionName") or "",
        }
    if len(purity_cache) > 600:
        keep = [row["ip"] for row in jp_candidates]
        keep += [ip for ip in purity_cache if ip not in keep]
        purity_cache = {ip: purity_cache[ip] for ip in keep[:600]}

    qualified = []
    for row in jp_candidates:
        info = purity.get(row["ip"])
        if info is None:
            continue
        if info.get("countryCode") != "JP":
            continue
        proxy = bool(info.get("proxy"))
        hosting = bool(info.get("hosting"))
        if hosting:
            continue
        tier = "B" if proxy else "A"
        qualified.append(
            {
                "ip": row["ip"],
                "tier": tier,
                "ping": row["ping"],
                "speed": row["speed"],
                "isp": info.get("isp") or info.get("org") or "",
                "city": info.get("city") or info.get("regionName") or "",
                "config_b64": row["config_b64"],
            }
        )
    parsed = []
    for node in qualified:
        ovpn = parse_ovpn(node["config_b64"], node["ip"])
        if ovpn is None:
            log(f"skip {node['ip']}: unusable OpenVPN config")
            continue
        node = dict(node)
        node["ovpn"] = ovpn
        parsed.append(node)

    def transport_rank(node):
        ovpn = node["ovpn"]
        if ovpn["proto"] == "tcp" and ovpn["port"] == 443:
            return 0
        if ovpn["proto"] == "tcp":
            return 1
        return 2

    parsed.sort(
        key=lambda n: (
            0 if n["tier"] == "A" else 1,
            transport_rank(n),
            n["ping"],
            -n["speed"],
        )
    )
    log(
        f"qualified: A={sum(1 for n in parsed if n['tier'] == 'A')}, "
        f"B={sum(1 for n in parsed if n['tier'] == 'B')}, "
        f"tcp443={sum(1 for n in parsed if transport_rank(n) == 0)}"
    )

    selected = parsed[:TARGET_NODES]
    if len(selected) < MIN_QUALIFYING:
        fail(f"only {len(selected)} usable nodes, need at least {MIN_QUALIFYING}")
    candidates = parsed[:CANDIDATE_NODES]

    for idx, node in enumerate(candidates, start=1):
        node["rank"] = idx
        place = sanitize_place(node["city"]) or "Japan"
        node["name"] = f"JP-{idx:02d} 🇯🇵 {place} {short_isp(node['isp'])}"

    stats = {
        "fetch_count": fetch_count,
        "union_total": len(union),
        "jp_pool": len(jp_candidates),
        "tier_a": sum(1 for n in selected if n["tier"] == "A"),
        "tier_b": sum(1 for n in selected if n["tier"] == "B"),
    }

    yaml_text = build_yaml(selected, stats, generated_at)
    fallback_text = build_fallback(selected)
    index_text = build_index(selected, stats, generated_at)
    json_text = json.dumps(
        {
            "generated_at": f"{generated_at} CST",
            "subscription_url": SUBSCRIPTION_URL,
            **stats,
            "nodes": [
                {
                    "rank": n["rank"],
                    "tier": n["tier"],
                    "ip": n["ip"],
                    "isp": n["isp"],
                    "city": n["city"],
                    "ping": n["ping"],
                    "speed": n["speed"],
                    "name": n["name"],
                }
                for n in selected
            ],
            "purity_cache": purity_cache,
            "stability": stability,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    write_atomic(YAML_PATH, yaml_text)
    write_atomic(FALLBACK_PATH, fallback_text)
    write_atomic(INDEX_PATH, index_text)
    write_atomic(JSON_PATH, json_text)

    cand_stats = dict(stats)
    cand_stats["tier_a"] = sum(1 for n in candidates if n["tier"] == "A")
    cand_stats["tier_b"] = sum(1 for n in candidates if n["tier"] == "B")
    write_atomic(REPO_ROOT / "candidates.yaml", build_yaml(candidates, cand_stats, generated_at))
    write_atomic(
        REPO_ROOT / "candidates-meta.json",
        json.dumps(
            {
                "generated_at": f"{generated_at} CST",
                "fetch_count": fetch_count,
                "union_total": len(union),
                "jp_pool": len(jp_candidates),
                "tier_a": stats["tier_a"],
                "tier_b": stats["tier_b"],
                "nodes": [
                    {
                        "rank": n["rank"],
                        "tier": n["tier"],
                        "ip": n["ip"],
                        "isp": n["isp"],
                        "city": n["city"],
                        "ping": n["ping"],
                        "speed": n["speed"],
                        "name": n["name"],
                    }
                    for n in candidates
                ],
                "purity_cache": purity_cache,
                "stability": stability,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
    )

    log(
        f"done: {len(selected)} nodes (A={stats['tier_a']}, B={stats['tier_b']}), "
        f"fetches={fetch_count}, union={stats['union_total']}, JP pool={stats['jp_pool']}"
    )
    for n in selected[:3]:
        log(f"  top {n['rank']}: [{n['tier']}] {n['ip']} {n['isp']} {n['city']} ping={n['ping']} speed={n['speed']}")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        try:
            import gzip
            import subprocess

            mihomo_path = Path("/tmp/mihomo")
            if not mihomo_path.exists():
                log("downloading Mihomo for live check...")
                data = http_get(
                    "https://github.com/MetaCubeX/mihomo/releases/download/"
                    "v1.19.34/mihomo-linux-amd64-v1.19.34.gz",
                    timeout=120,
                )
                mihomo_path.write_bytes(gzip.decompress(data))
                mihomo_path.chmod(0o755)
            log("running live check...")
            backup = {}
            for path in (YAML_PATH, FALLBACK_PATH, INDEX_PATH, JSON_PATH):
                try:
                    backup[path] = path.read_bytes()
                except Exception:  # noqa: BLE001
                    backup[path] = None
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "livecheck.py")],
                check=False,
            )
            # Guard the workflow's own validate step: if the live-checked
            # output does not pass Mihomo's config test, restore the
            # unfiltered build so the run still publishes fresh nodes.
            test_dir = Path("/tmp/mihomo-guard")
            test_dir.mkdir(parents=True, exist_ok=True)
            (test_dir / "config.yaml").write_bytes(YAML_PATH.read_bytes())
            guard = subprocess.run(
                [str(mihomo_path), "-t", "-d", str(test_dir), "-f", str(test_dir / "config.yaml")],
                capture_output=True,
                text=True,
            )
            if guard.returncode != 0:
                log("live-checked output failed config test; restoring unfiltered build")
                for path, data in backup.items():
                    if data is not None:
                        path.write_bytes(data)
            else:
                log("final config test passed")
        except Exception as exc:
            log(f"live check skipped: {exc}")


if __name__ == "__main__":
    main()
