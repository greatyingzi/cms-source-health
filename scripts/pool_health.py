#!/usr/bin/env python3
"""把视频站(浮光影院)的**源健康体检**从 Cloudflare Worker cron 搬到 GitHub Actions。

为什么搬: Workers 免费版单次调用只有 50 次子请求, 一轮体检只够 6~7 个源(全池 21 个要 ~9 小时一圈);
GitHub Actions(本公开仓库)分钟无限, 一次能把全池探完。而且执行体搬走 = CF 上不再有周期性算力依赖。

分工(判定不搬):
  · 本脚本只产出**原始证据** {key,name,fetchOk,sampled,playable,blocked}
  · "什么算不健康 / 何时停用 / 何时恢复"的阈值只在 Worker 里(backend/src/watchdog.ts: applyProbeResult),
    脚本 POST /admin/health/apply 回传, 由它算结论 —— 保证两条路径(Worker cron 与 GHA)判定完全一致。

用法:
  VIDEOAPP_BASE=https://app.depthsnap.com VIDEOAPP_ADMIN_KEY=xxx python3 scripts/pool_health.py
  ... --dry          # 只探测并打印, 不回传
  ... --samples 5    # 每源抽几条(默认 5, 与 Worker 内一致)
  ... --limit 3      # 只探前 N 个源(调试)

输出: 全部在 stdout(JSON 摘要), GHA 日志里可直接看。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("VIDEOAPP_BASE", "https://app.depthsnap.com").rstrip("/")
KEY = os.environ.get("VIDEOAPP_ADMIN_KEY", "")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
TIMEOUT = 15
WORKERS = 8


def http(url: str, data: bytes | None = None, timeout: int = TIMEOUT) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA, "Accept": "*/*",
        **({"content-type": "application/json"} if data else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(64 * 1024)
        except Exception:
            return e.code, b""
    except Exception:
        return 0, b""


def admin(path: str, payload: dict | None = None) -> dict:
    """调私有站的 /admin/*(ADMIN_KEY 鉴权, 不加密不签名)"""
    url = f"{BASE}{path}{'&' if '?' in path else '?'}key={urllib.parse.quote(KEY)}"
    body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    code, raw = http(url, body, timeout=120)
    if code != 200:
        raise RuntimeError(f"{path} http {code}: {raw[:200]!r}")
    return json.loads(raw.decode("utf-8", "ignore"))


def play_urls(item: dict) -> list[str]:
    """vod_play_url: 集名$地址#集名$地址 (多组用 $$$ 分隔)"""
    out: list[str] = []
    for group in str(item.get("vod_play_url") or "").split("$$$"):
        for seg in group.split("#"):
            parts = seg.split("$")
            if len(parts) >= 2 and parts[1].startswith(("http://", "https://")):
                out.append(parts[1].strip())
    return out


def verdict(url: str) -> tuple[str, str]:
    """三态 + 原因, 与 backend/src/probe.ts:probeVerdict 同语义:
       200 + #EXTM3U = ok; 401/403/451 = blocked(机房出口被墙); 其余 = dead
       返回 (状态, 原因); 原因 "net" = 连不上/超时(**没有结论**, 不能算死链)"""
    if not url.startswith(("http://", "https://")):
        return "dead", "bad url"
    code, body = http(url, timeout=12)
    if code == 0:
        return "dead", "net"          # 超时/连接失败: 无结论
    if code in (401, 403, 451):
        return "blocked", f"http {code}"
    if code != 200:
        return "dead", f"http {code}"
    text = body.decode("utf-8", "ignore").lstrip()
    return ("ok", "extm3u") if text.startswith("#EXTM3U") else ("dead", "not m3u8")


def probe(src: dict, samples: int) -> dict:
    api = src["api"]
    sep = "&" if "?" in api else "?"
    r = {"key": src["key"], "name": src.get("name") or src["key"],
         "fetchOk": False, "sampled": 0, "playable": 0, "blocked": 0, "ms": 0}
    t0 = time.time()
    code, body = http(f"{api}{sep}ac=detail&pg=1")
    if code != 200:
        r["ms"] = int((time.time() - t0) * 1000)
        if code == 0:
            r["netFail"] = True          # 连不上 ≠ 源不健康: 无结论
        return r
    try:
        data = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        r["ms"] = int((time.time() - t0) * 1000)
        return r
    r["fetchOk"] = True                      # 与 Worker 一致: API 可达即 fetchOk(空列表不算故障)
    items = (data.get("list") or [])[:samples]
    reasons: list[str] = []
    for it in items:
        urls = play_urls(it)
        if not urls:
            continue
        r["sampled"] += 1
        v, why = verdict(urls[0])
        if v == "ok":
            r["playable"] += 1
        elif v == "blocked":
            r["blocked"] += 1
        reasons.append(why)
    # 没有任何"确定性的死链证据" → netFail(只更新探针时间, 不推进 failStreak)。
    # 判据: 既没播成、也没被 403 拦、也没有明确的 4xx/5xx(非 401/403/451) —— 剩下的都是
    #   超时/连不上/"200 但不是 m3u8"(可能是被替换成错误页)这类**没有结论**的观察。
    #   为什么这么保守: 执行体在海外出口, 与 CF/用户家宽都不同; 误停一个好源的代价远大于漏停一个坏源。
    definitive_dead = sum(1 for x in reasons if x.startswith("http ") and not x.startswith(("http 401", "http 403", "http 451")))
    if reasons and r["playable"] == 0 and r["blocked"] == 0 and definitive_dead == 0:
        r["netFail"] = True
    r["ms"] = int((time.time() - t0) * 1000)
    return r


def main() -> int:
    args = sys.argv[1:]
    dry = "--dry" in args
    samples = 5
    limit = 0
    for i, a in enumerate(args):
        if a == "--samples" and i + 1 < len(args):
            samples = max(1, int(args[i + 1]))
        if a == "--limit" and i + 1 < len(args):
            limit = max(0, int(args[i + 1]))
    if not KEY and not dry:
        sys.exit("缺少 VIDEOAPP_ADMIN_KEY(仓库 secret), 或用 --dry 只探测")

    srcs = admin("/admin/sources")["data"]["sources"]
    active = [s for s in srcs if s.get("status") == "active" and s.get("can_crawl")]
    if limit:
        active = active[:limit]
    print(f"active sources: {len(active)}  samples/source: {samples}  dry={dry}", flush=True)

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        results = list(ex.map(lambda s: probe(s, samples), active))
    for r in results:
        rate = (r["playable"] / r["sampled"]) if r["sampled"] else -1
        print(f"  {r['key']:<28} fetchOk={str(r['fetchOk']):<5} sampled={r['sampled']} "
              f"playable={r['playable']} blocked={r['blocked']} rate={rate:+.2f} {r['ms']}ms", flush=True)

    if dry:
        print("\n[dry] 不回传", flush=True)
        print(json.dumps(results, ensure_ascii=False))
        return 0

    fields = ("key", "name", "fetchOk", "sampled", "playable", "blocked", "netFail")
    d = admin("/admin/health/apply", {"results": [{k: r[k] for k in fields if k in r} for r in results]})["data"]
    print(f"\n回传完成: applied={d['applied']} summary={json.dumps(d['summary'], ensure_ascii=False)}", flush=True)
    for h in d.get("results", []):
        flag = "停用" if h.get("disabled") else "在用"
        print(f"  {h['key']:<28} {flag} ok={h['ok']} rate={h['rate']:+.2f} failStreak={h['failStreak']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
