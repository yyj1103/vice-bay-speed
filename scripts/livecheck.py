#!/usr/bin/env python3
"""Live-check VPNGate candidates with Mihomo and keep only working nodes.

Reads candidates.yaml (built by build.py with up to 40 candidate
proxies), delay-tests each proxy at 20s via the Mihomo REST API,
then writes the final subscription files with the first 20 proxies
that pass (rank order preserved). If Mihomo is unavailable or the
API cannot start, leaves the existing files untouched and exits 0
so CI still publishes the unfiltered build.
"""
import json
import pathlib
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
CANDIDATES = ROOT / "candidates.yaml"
FINAL_YAML = ROOT / "vpngate-jp-home-20.yaml"
FALLBACK_TXT = ROOT / "edgetunnel-jp20-fallback.txt"
SELECTED_JSON = ROOT / "selected-20.json"
STATUS_HTML = ROOT / "vpngate.html"
API = "http://127.0.0.1:19091"
TEST_URL = "http://cp.cloudflare.com/generate_204"
TARGET = 20
MIN_KEEP = 8


def log(msg):
    print(msg, flush=True)


def api(path, timeout=30):
    with urllib.request.urlopen(API + path, timeout=timeout) as resp:
        body = resp.read().decode()
        return json.loads(body) if body else {}


def main():
    try:
        import yaml
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "pyyaml"], check=False)
        import yaml

    if not CANDIDATES.exists():
        log("candidates.yaml missing; skipping live check")
        return 0
    mihomo = pathlib.Path("/tmp/mihomo")
    if not mihomo.exists():
        log("mihomo binary missing; skipping live check")
        return 0

    cand = yaml.safe_load(CANDIDATES.read_text(encoding="utf-8"))
    proxies = cand["proxies"]
    names = [p["name"] for p in proxies]
    meta_path = ROOT / "candidates-meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    log(f"candidates: {len(names)}")

    test_cfg = {
        "mixed-port": 17891,
        "external-controller": "127.0.0.1:19091",
        "log-level": "warning",
        "geodata-mode": False,
        "geo-auto-update": False,
        "dns": {"enable": True, "ipv6": False, "enhanced-mode": "fake-ip",
                "default-nameserver": ["1.1.1.1", "8.8.8.8"],
                "nameserver": ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"],
                "fallback-filter": {"geoip": False}},
        "proxies": proxies,
        "proxy-groups": [{"name": "TEST", "type": "select", "proxies": names}],
        "rules": ["MATCH,TEST"],
    }
    work = pathlib.Path("/tmp/vpngate-livecheck")
    work.mkdir(parents=True, exist_ok=True)
    cfg = work / "config.yaml"
    cfg.write_text(yaml.safe_dump(test_cfg, allow_unicode=True), encoding="utf-8")
    r = subprocess.run([str(mihomo), "-t", "-d", str(work), "-f", str(cfg)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        log("candidate config test failed; skipping live check")
        return 0

    logf = open(work / "mihomo.log", "w")
    proc = subprocess.Popen([str(mihomo), "-d", str(work), "-f", str(cfg)],
                            stdout=logf, stderr=subprocess.STDOUT)
    passed = []
    try:
        ready = False
        for _ in range(30):
            try:
                api("/version", timeout=3)
                ready = True
                break
            except Exception:
                time.sleep(1)
        if not ready:
            log("mihomo API not ready; skipping live check")
            return 0
        from concurrent.futures import ThreadPoolExecutor

        def test_one(name):
            enc = urllib.parse.quote(name, safe="")
            try:
                res = api(f"/proxies/{enc}/delay?timeout=20000&url="
                          + urllib.parse.quote(TEST_URL, safe=""), timeout=35)
                return name, ("delay" in res), res.get("delay"), None
            except Exception as e:  # noqa: BLE001
                return name, False, None, str(e)[:120]

        with ThreadPoolExecutor(max_workers=8) as pool:
            for name, ok, delay, err in pool.map(test_one, names):
                if ok:
                    passed.append(name)
                    log(f"  {name}: OK {delay}ms")
                else:
                    log(f"  {name}: FAIL {err}")
    finally:
        proc.terminate()
        logf.close()

    log(f"passed {len(passed)}/{len(names)}")
    if len(passed) < MIN_KEEP:
        log("too few live nodes; keeping unfiltered build")
        return 0

    # Tor-guard-style stability: nodes that keep passing across runs are
    # preferred, so the published set leans on proven survivors.
    by_name = {n["name"]: n for n in meta.get("nodes", [])}
    stability = dict(meta.get("stability") or {})
    passed_set = set(passed)
    for proxy in proxies:
        node = by_name.get(proxy["name"], {})
        ip = node.get("ip") or proxy.get("server", "")
        entry = dict(stability.get(ip) or {})
        if proxy["name"] in passed_set:
            entry["passes"] = int(entry.get("passes") or 0) + 1
        else:
            entry["passes"] = 0
        entry["last_gen"] = meta.get("generated_at", "")
        stability[ip] = entry
    if len(stability) > 600:
        stability = dict(sorted(stability.items(),
                                key=lambda kv: -int(kv[1].get("passes") or 0))[:600])

    def stable_rank(proxy):
        node = by_name.get(proxy["name"], {})
        ip = node.get("ip") or proxy.get("server", "")
        passes = int((stability.get(ip) or {}).get("passes") or 0)
        return (-min(passes, 3), int(node.get("rank") or 999))

    keep = sorted((p for p in proxies if p["name"] in passed_set), key=stable_rank)[:TARGET]
    rename = {}
    kept_meta = []
    for idx, proxy in enumerate(keep, start=1):
        old = proxy["name"]
        suffix = old.split(" ", 1)[1] if " " in old else old
        new = f"JP-{idx:02d} {suffix}"
        rename[old] = new
        proxy["name"] = new
        node = dict(by_name.get(old, {}))
        node["rank"] = idx
        node["name"] = new
        kept_meta.append(node)
    keep_names = [p["name"] for p in keep]

    final = dict(cand)
    final.pop("x-meta", None)
    final["proxies"] = keep
    for group in final["proxy-groups"]:
        group["proxies"] = [rename[p] if p in rename else p
                             for p in group["proxies"]
                             if p in rename or p in ("自动测速", "DIRECT")]
    header = (
        "# VPNGate 日本家宽 Clash (Mihomo OpenVPN) 订阅\n"
        f"# 生成时间: {meta.get('generated_at', '')} (VPNGate 接口 {meta.get('fetch_count', '')} 次取并集, "
        f"并集池 {meta.get('union_total', '')} 个, JP家宽池 {meta.get('jp_pool', '')} 个, "
        f"A级 {meta.get('tier_a', '')} 个 + B级 {meta.get('tier_b', '')} 个)\n"
        f"# 实测: CI 中 Mihomo 延迟测试通过 {len(keep)} 个节点 (20 秒超时), 其余候选已剔除\n"
        "# 纯净度: ip-api proxy/hosting 检查, A级 proxy=false+hosting=false, "
        "B级 住宅ISP+hosting=false (proxy=true), 已排除 SoftEther 学术节点 219.100.37.x\n"
        "# 注意: VPNGate 志愿者节点会变化, 本订阅每小时自动更新, 失效节点请在自动测速组切换, "
        "需要 Mihomo 内核支持 openvpn 类型 (v1.19+)\n"
        "# Mihomo 文档: https://wiki.metacubex.one/en/config/proxies/openvpn/\n"
        "# 订阅地址: https://yeqixuan.loc.cc/vpngate-jp-home-20.yaml\n\n"
    )
    FINAL_YAML.write_text(header + yaml.safe_dump(final, allow_unicode=True, sort_keys=False),
                          encoding="utf-8")

    lines = []
    for idx, node in enumerate(kept_meta, start=1):
        lines.append(f"gjl666.ccwu.cc:443#日本-{idx:02d}$sstp://vpn:vpn@{node['ip']}:443")
    FALLBACK_TXT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    selected = {
        "generated_at": meta.get("generated_at", ""),
        "subscription_url": "https://yeqixuan.loc.cc/vpngate-jp-home-20.yaml",
        "fetch_count": meta.get("fetch_count"),
        "union_total": meta.get("union_total"),
        "jp_pool": meta.get("jp_pool"),
        "tier_a": sum(1 for n in kept_meta if n.get("tier") == "A"),
        "tier_b": sum(1 for n in kept_meta if n.get("tier") == "B"),
        "live_checked": True,
        "nodes": kept_meta,
        "purity_cache": meta.get("purity_cache") or {},
        "stability": stability,
    }
    SELECTED_JSON.write_text(json.dumps(selected, ensure_ascii=False, indent=1), encoding="utf-8")

    html = STATUS_HTML.read_text(encoding="utf-8") if STATUS_HTML.exists() else ""
    if html:
        html = html.replace("请在客户端的「自动测速」组里以实测结果为准。",
                            f"本批节点已在 CI 中经 Mihomo 延迟实测, {len(keep)} 个通过; 客户端实测仍以本地网络为准。")
        STATUS_HTML.write_text(html, encoding="utf-8")
    log(f"final: {len(keep)} live nodes written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
