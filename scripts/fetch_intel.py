#!/usr/bin/env python3
"""
產業輿情情資抓取與研析管線

流程
1. 讀取 config/sources.json（RSS／API／官方公報）與 data/keywords.json（追蹤議題）
2. 依追蹤議題自動向 Google News 查詢中英文報導（輪詢分批，降低被限流風險）
3. 正規化、去重；依 config/taxonomy.json 分類產業、初判風險與立場；
   依 config/playbooks.json 判定議題類型（出口管制、關稅、供應鏈…）
4. 累積 14 日歷史（data/archive.json），為每個追蹤議題計算：
   相對熱度（依議題自身基準）、聲量增速、72H 預估、內外立場落差、風險等級
5. 為每個議題產生早期預警指標與因應對策（分析師研判 config/analysis.json 優先）
6. 偵測「未納入追蹤詞、但近 3 日集中出現的高風險報導」，自動建立新興議題
7. 產出 data/intel_latest.json

用法：python scripts/fetch_intel.py [--root .] [--sources config/sources.json] [--all-queries]
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import math
import random
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import feedparser
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from enrich import canonical_gn_safe, enrich_articles, finalize_summary, is_gn, lead_from_html  # noqa: E402
from sourcing import SourceRegistry, clean_title, cluster_stories, domain_of, keyword_matcher, suffix_counts  # noqa: E402
from priority import enrich_candidates, score_articles, select_by_sector, select_top  # noqa: E402
from localize import CJK_RE, Translator, implication  # noqa: E402
from analytics import Analyzer, build_calendar, diff_snapshots, evaluate_forecasts, market_note, snapshot  # noqa: E402

TPE = timezone(timedelta(hours=8))
UA = "IndustryIntelBot/2.0 (+https://github.com; RSS reader for industry monitoring)"
ARCHIVE_DAYS = 14
TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ocid", "guccounter"}
ASCII_RE = re.compile(r"[\x20-\x7e]+")


# ----------------------------------------------------------------------------
# 基本工具
# ----------------------------------------------------------------------------
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path: Path, data, pretty=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if pretty:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def clean_text(s: str, limit: int | None = None) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s


def canonical_url(url: str) -> str:
    try:
        p = urlsplit(url.strip())
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in TRACKING_PARAMS]
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", urlencode(q), ""))
    except Exception:
        return url.strip()


def norm_title(t: str) -> str:
    return re.sub(r"[\W_]+", "", t.lower())[:80]


def to_tpe_date(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value[:10] if re.match(r"\d{4}-\d{2}-\d{2}", value) else None
    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        dt = datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
    return dt.astimezone(TPE).strftime("%Y-%m-%d")


def make_tests(terms):
    """中文：字串包含；英文：完整單字比對（容許複數 s/es）。"""
    tests = []
    for t in terms:
        t = str(t).strip()
        if not t:
            continue
        low = t.lower()
        if ASCII_RE.fullmatch(t):
            rx = re.compile(r"(^|[^a-z0-9])" + re.escape(low) + r"(e?s)?(?=$|[^a-z0-9])")
            tests.append(lambda s, rx=rx: rx.search(s) is not None)
        else:
            tests.append(lambda s, low=low: low in s)
    return tests


def make_matcher(terms):
    tests = make_tests(terms)
    return lambda s: any(f(s) for f in tests)


def count_hits(tests, s):
    return sum(1 for f in tests if f(s))


def day_list(ref: str, n: int):
    d0 = datetime.strptime(ref, "%Y-%m-%d")
    return [(d0 - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n - 1, -1, -1)]


def dedupe(seq, key=lambda x: x):
    seen, out = set(), []
    for x in seq:
        k = key(x)
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


# ----------------------------------------------------------------------------
# 抓取
# ----------------------------------------------------------------------------
session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json;q=0.9, */*;q=0.5"})


def http_get(url: str, timeout=20, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504) and i < retries:
                time.sleep(3 * (i + 1) + random.random())
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            if i < retries:
                time.sleep(3 * (i + 1))
    raise last


def to_tpe_iso(value) -> str | None:
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value, tz=timezone.utc)
        elif value:
            dt = datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
        else:
            return None
        return dt.astimezone(TPE).isoformat(timespec="minutes")
    except Exception:
        return None


def base_item(src, title, url, date, summary="", ts=None):
    return {"title": title, "url": url, "source": src["name"], "date": date, "summary": summary, "sumOk": False,
            "region": src.get("region", "domestic"), "sectorHint": src.get("sectorHint"),
            "official": bool(src.get("official")), "domain": domain_of(url), "ts": ts}


def parse_feed(src: dict, content: bytes, since: str):
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"無法解析 feed：{feed.bozo_exception}")
    items = []
    for e in feed.entries[: src.get("maxItems", 40)]:
        pp = e.get("published_parsed") or e.get("updated_parsed")
        date = to_tpe_date(pp)
        if not date or date < since:
            continue
        title = clean_text(e.get("title", ""))
        it = base_item(src, title, e.get("link", ""), date, ts=to_tpe_iso(pp))
        # 摘要：先用 RSS 描述；若來源已截斷，改用 RSS 全文（content:encoded）的導言段落
        text, ok = finalize_summary(e.get("summary", ""), title)
        if not ok and e.get("content"):
            lead, lead_ok = finalize_summary(lead_from_html(e["content"][0].get("value", ""), title), title)
            if lead and (lead_ok or len(lead) > len(text)):
                text, ok = lead, lead_ok
        it["summary"], it["sumOk"] = text, ok
        if src.get("type") == "google_news":
            src_tag = e.get("source") or {}
            if src_tag.get("href"):
                it["domain"] = domain_of(src_tag["href"])
            if src_tag.get("title"):
                it["source"] = src_tag["title"]
                suffix = f" - {it['source']}"
                if title.endswith(suffix):
                    it["title"] = title[: -len(suffix)]
            it["summary"], it["sumOk"] = "", False  # Google News 不提供摘要，之後解碼原文補抓
        if src.get("excludeTitle") and (re.search(src["excludeTitle"], it["title"], re.I)
                                        or len(it["title"]) < 8 or it["title"].strip(" -") == it["source"]):
            continue  # 官方網站的徵才、招標、國家簡介、首頁等非政策內容
        if it["title"] and it["url"]:
            items.append(it)
    return items


def parse_cnyes(src: dict, content: bytes, since: str):
    data = json.loads(content)
    lst = (data.get("items") or {}).get("data") or data.get("data") or []
    items = []
    for n in lst[: src.get("maxItems", 50)]:
        ts = n.get("publishAt")
        date = to_tpe_date(ts) if ts else None
        if not date or date < since or not n.get("newsId"):
            continue
        title = clean_text(n.get("title", ""))
        it = base_item(src, title, f"https://news.cnyes.com/news/id/{n['newsId']}", date, ts=to_tpe_iso(ts))
        it["summary"], it["sumOk"] = finalize_summary(n.get("summary", ""), title)
        items.append(it)
    return items


def parse_federal_register(src: dict, content: bytes, since: str):
    data = json.loads(content)
    kinds = {"Rule": "規則", "Proposed Rule": "規則草案", "Notice": "公告", "Presidential Document": "總統文件"}
    items = []
    for d in data.get("results", [])[: src.get("maxItems", 20)]:
        date = to_tpe_date(d.get("publication_date"))
        if not date or date < since:
            continue
        kind = kinds.get(d.get("type"), d.get("type") or "")
        title = clean_text(d.get("title", ""))
        it = base_item(src, f"[{kind}] {title}" if kind else title, d.get("html_url", ""), date)
        it["summary"], it["sumOk"] = finalize_summary(d.get("abstract") or "", title)
        if d.get("effective_on"):
            it["effectiveOn"] = d["effective_on"]
        if d.get("comments_close_on"):
            it["commentsClose"] = d["comments_close_on"]
        items.append(it)
    return items


PARSERS = {"cnyes": parse_cnyes, "federal_register": parse_federal_register}


def google_news_sources(keywords, cfg, known_kw_ids, all_queries=False):
    """依追蹤議題產生 Google News 查詢；分批輪詢，高影響與新議題每次都查。"""
    out = []
    rotation = max(1, int(cfg.get("rotation", 1)))
    bucket = int(time.time() // 1800) % rotation
    always = cfg.get("alwaysImpactAtLeast", 101)
    days = cfg.get("days", 3)
    for i, kw in enumerate(keywords):
        due = all_queries or rotation == 1 or i % rotation == bucket or kw.get("impact", 0) >= always or kw["id"] not in known_kw_ids
        if not due:
            continue
        terms = [kw["name"], *kw.get("aliases", [])]
        zh = [t for t in terms if not ASCII_RE.fullmatch(t)]
        en = [t for t in terms if ASCII_RE.fullmatch(t)]
        common = {"type": "google_news", "sectorHint": kw.get("sector"), "maxItems": cfg.get("maxItems", 25)}
        if zh:
            q = " OR ".join(f'"{t}"' for t in zh[:6]) + f" when:{days}d"
            out.append({**common, "name": f"Google News（{kw['name']}・中文）", "region": "domestic",
                        "url": f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"})
        if en:
            q = " OR ".join(f'"{t}"' for t in en[:6]) + f" when:{days}d"
            out.append({**common, "name": f"Google News（{kw['name']}・英文）", "region": "intl",
                        "url": f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"})
    return out


def fetch_one(src, since_default):
    t0 = time.time()
    since = src.get("_since") or since_default
    try:
        time.sleep(random.uniform(0.2, 0.8))
        r = http_get(src["url"])
        parsed = PARSERS.get(src.get("type"), parse_feed)(src, r.content, since)
        return parsed, {"name": src["name"], "ok": True, "items": len(parsed), "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return [], {"name": src["name"], "ok": False, "error": str(e)[:200]}


def collect(sources, since, workers=4):
    items, status = [], []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for parsed, st in ex.map(lambda s: fetch_one(s, since), sources):
            items.extend(parsed)
            status.append(st)
            if st["ok"]:
                print(f"  ✓ {st['name']}: {st['items']}")
            else:
                print(f"  ✗ {st['name']}: {st['error']}", file=sys.stderr)
    return items, status


# ----------------------------------------------------------------------------
# 分類（規則式初判）
# ----------------------------------------------------------------------------
class Classifier:
    def __init__(self, taxonomy, playbooks):
        self.sector_tests = {s: make_tests(terms) for s, terms in taxonomy["sectors"].items()}
        self.crit = make_matcher(taxonomy["risk"]["critical"])
        self.high = make_matcher(taxonomy["risk"]["high"])
        self.bear = make_tests(taxonomy["stance"]["bearish"])
        self.bull = make_tests(taxonomy["stance"]["bullish"])
        self.intl_sources = {s.lower() for s in taxonomy.get("intlSources", [])}
        self.social_sources = {s.lower() for s in taxonomy.get("socialSources", [])}
        self.issue_tests = {k: make_tests(v["terms"]) for k, v in playbooks["types"].items()}

    def sector(self, text, with_score=False):
        best, score = None, 0
        for name, tests in self.sector_tests.items():
            n = count_hits(tests, text)
            if n > score:
                best, score = name, n
        return (best, score) if with_score else best

    def stance(self, text):
        b, u = count_hits(self.bear, text), count_hits(self.bull, text)
        return "bearish" if b > u else "bullish" if u > b else "neutral"

    def risk(self, text, stance):
        if self.crit(text):
            return "critical"
        if self.high(text):
            return "high"
        return "low" if stance == "bullish" else "medium"

    def article_risk(self, title, summary, stance, official=False, issues=()):
        """單則風險：標題出現衝擊用詞才列高風險／警戒；僅摘要提及者降一級，避免市場綜述因順帶提到「出口管制」而列高風險"""
        t, full = title.lower(), f"{title} {summary}".lower()
        rt, rf = self.risk(t, stance), self.risk(full, stance)
        rank = {"low": 1, "medium": 2, "high": 3, "critical": 4}
        if rank[rf] > rank[rt]:
            rf = {"critical": "high", "high": "medium"}.get(rf, rf)
            rf = rf if rank[rf] >= rank[rt] else rt
        if official and rank[rf] < 3 and set(issues) & {"export_control", "tariff", "regulation"}:
            rf = "high"
        return rf

    def issues(self, text):
        scored = sorted(((k, count_hits(t, text)) for k, t in self.issue_tests.items()), key=lambda x: -x[1])
        return [k for k, n in scored if n > 0][:2]

    def region(self, source, default):
        s = source.lower()
        if s in self.social_sources:
            return "social"
        if s in self.intl_sources:
            return "intl"
        return default


# ----------------------------------------------------------------------------
# 議題指標
# ----------------------------------------------------------------------------
STANCE_SCORE = {"bearish": -1, "neutral": 0, "bullish": 1}
STANCE_LABEL = {"bearish": "偏空", "neutral": "中性", "bullish": "偏多"}
RISK_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def heat_of(count, scale):
    return round(100 * (1 - math.exp(-count / max(scale, 0.1))))


def forecast(hist):
    """近 4 日線性趨勢 + 阻尼外推 72 小時，區間依殘差擴張。"""
    y = hist[-4:]
    n = len(y)
    xs = list(range(n))
    mx, my = sum(xs) / n, sum(y) / n
    den = sum((x - mx) ** 2 for x in xs) or 1
    slope = sum((x - mx) * (v - my) for x, v in zip(xs, y)) / den
    resid = [v - (my + slope * (x - mx)) for x, v in zip(xs, y)]
    sd = math.sqrt(sum(r * r for r in resid) / max(n - 2, 1))
    last, out, up, lo, acc = hist[-1], [], [], [], 0.0
    for h in range(1, 4):
        acc += 0.75 ** h
        f = max(0, min(100, last + slope * acc))
        band = 1.28 * sd * math.sqrt(h) + 4
        out.append(round(f)); up.append(round(min(100, f + band))); lo.append(round(max(0, f - band)))
    return out, up, lo


def region_view(arts, since3, weight=lambda t: 1.0):
    recent = [a for a in arts if a["date"] >= since3] or arts[:5]
    if not recent:
        return None
    cnt = {k: sum(1 for a in recent if a["stance"] == k) for k in STANCE_SCORE}
    wsum = sum(weight(a.get("tier", "B")) for a in recent) or 1
    score = sum(STANCE_SCORE[a["stance"]] * weight(a.get("tier", "B")) for a in recent) / wsum  # 依可信度加權
    stance = "bearish" if score <= -0.2 else "bullish" if score >= 0.2 else "neutral"
    return {"stance": stance, "score": score, "n": len(recent), "cnt": cnt}


def build_event(spec, arts, ctx):
    ref, playbooks, types = ctx["ref"], ctx["playbooks"], ctx["playbooks"]["types"]
    arts = sorted(arts, key=lambda a: (a.get("ts") or a["date"]), reverse=True)
    days = day_list(ref, 7)
    tw = ctx["registry"].weight
    # 以「滾動 24 小時」分桶（非日曆日），避免清晨資料尚少時熱度與預警全面下滑
    now = ctx["now"]
    def age_bucket(a):
        t = a.get("_t")
        if t is None:
            try:
                t = datetime.fromisoformat(a["ts"]) if a.get("ts") else datetime.fromisoformat(a["date"] + "T12:00:00+08:00")
            except ValueError:
                t = now
            a["_t"] = t
        h = (now - t).total_seconds() / 3600
        return 6 - int(max(h, 0) // 24)  # 6 = 近 24 小時
    buckets = [age_bucket(a) for a in arts]
    counts = [sum(1 for b in buckets if b == i) for i in range(7)]
    wcounts = [round(sum(tw(a.get("tier", "B")) for a, b in zip(arts, buckets) if b == i), 2) for i in range(7)]

    # 相對熱度：議題有 ≥4 日基準資料時，依自身常態量放大換算尺度，避免大議題永遠滿格
    scale = spec.get("heatScale") or ctx["defaults"]["heatScale"]
    base_days = [d for d in day_list(ref, 14)[:7] if d >= ctx["collect_start"]]
    if len(base_days) >= 4:
        baseline = sum(sum(tw(a.get("tier", "B")) for a in arts if a["date"] == d) for d in base_days) / len(base_days)
        scale = max(scale, baseline * 1.4)
    hist = [heat_of(c, scale) for c in wcounts]  # 熱度依可信度加權（C 級聚合／自媒體權重較低）

    recent3, prev3 = sum(counts[-3:]), sum(counts[-6:-3])
    velocity = max(-300, min(300, round((recent3 - prev3) / max(prev3, 5) * 100)))
    fc, up, lo = forecast(hist)
    th = spec.get("threshold") or ctx["defaults"]["heatThreshold"]
    since3 = days[-3]
    recent_arts = [a for a in arts if a["date"] >= since3]

    by_region = {r: [a for a in arts if a["region"] == r] for r in ("intl", "domestic", "china", "social")}
    views = {r: region_view(by_region[r], since3, tw) for r in by_region}
    gap = round(abs(views["intl"]["score"] - views["domestic"]["score"]) * 50) if views["intl"] and views["domestic"] else 0
    gap_cn = round(abs(views["china"]["score"] - views["domestic"]["score"]) * 50) if views["china"] and views["domestic"] else 0

    # 交叉佐證：近 3 日不同 A/B 級來源數
    recent_ab = {a["source"] for a in arts if a["date"] >= since3 and a.get("tier") in ("A", "B")}
    recent_a = {a["source"] for a in arts if a["date"] >= since3 and a.get("tier") == "A"}
    recent_c = sum(1 for a in arts if a["date"] >= since3 and a.get("tier") == "C")
    if len(recent_a) >= 1 and len(recent_ab) >= 3:
        cred = "高"
    elif recent_a or len(recent_ab) >= 2:
        cred = "中"
    else:
        cred = "低"

    # 風險判定：需「熱度高」且「有實質訊號」才列高風險，避免全面告警
    crit_share = sum(1 for a in recent_arts if a["riskLevel"] == "critical") / len(recent_arts) if recent_arts else 0
    official_recent = [a for a in recent_arts if a.get("official")]
    surging = recent3 >= 6 and velocity >= 60
    above, peak = hist[-1] >= th, max(fc)
    # 高風險須有實質風險訊號（高風險報導占比或官方公告），單純聲量放大僅列警戒
    if above and (crit_share >= 0.4 or official_recent or (surging and crit_share >= 0.2)):
        risk = "critical"
    elif above or peak >= th or official_recent or (surging and crit_share >= 0.2):
        risk = "high"
    elif hist[-1] >= th * 0.5 or surging or crit_share >= 0.3:
        risk = "medium"
    else:
        risk = "low"
    verify = False
    if risk in ("critical", "high") and cred == "低":
        # 僅有低可信或單一來源：降一級並標示待查證，避免以轉載、自媒體內容觸發高風險
        risk, verify = ("high" if risk == "critical" else "medium"), True
    an = spec.get("analysis") or {}
    risk = an.get("riskOverride") or risk

    if above and abs(velocity) < 25:
        stage = "高檔盤整"
    elif surging:
        stage = "快速升溫"
    elif velocity >= 20 and recent3 >= 3:
        stage = "持續升溫"
    elif velocity <= -30 and prev3 >= 5:
        stage = "降溫"
    else:
        stage = "低度觀察" if hist[-1] < th * 0.5 else "持平"

    # 議題類型（近 3 日加權）
    issue_count, total_w = Counter(), 0
    for a in arts:
        w = 2 if a["date"] >= since3 else 1
        total_w += w
        for k in a.get("issues", []):
            if k in types:
                issue_count[k] += w
    issues = [k for k, c in issue_count.most_common(3) if c >= 2 and c / max(total_w, 1) >= 0.12][:2]

    # 早期預警指標：分析師 → 議題類型範本 → 資料驅動
    data_triggers = [f"熱度指數升破警戒門檻 {th}（目前 {hist[-1]}，72H 預估峰值 {peak}）"]
    if views["intl"] and views["intl"]["n"] >= 2:
        pct = round(views["intl"]["cnt"]["bearish"] / views["intl"]["n"] * 100)
        data_triggers.append(f"外媒偏空比例升破 60%（近 3 日 {pct}%，{views['intl']['n']} 則）")
    data_triggers.append(f"單日報導量超過 {math.ceil(scale * 1.2)} 則（近 3 日日均 {recent3 / 3:.1f} 則）")
    if official_recent:
        data_triggers.insert(0, f"官方公告已發布：{official_recent[0]['title'][:70]}")
    tmpl_triggers = [t for k in issues for t in types[k]["triggers"]] or playbooks["default"]["triggers"]
    triggers = dedupe([*an.get("triggers", []), *tmpl_triggers[:4], *data_triggers])[:8]

    if an.get("actions"):
        actions, pb_source = an["actions"], "analyst"
    else:
        primary = types[issues[0]]["actions"] if issues else playbooks["default"]["actions"]
        secondary = types[issues[1]]["actions"][:1] if len(issues) > 1 else []
        actions = dedupe([*primary, *secondary], key=lambda x: x["task"])
        pb_source = "mixed" if an.get("triggers") else "auto"

    def summary(r, label):
        v = views[r]
        if not v:
            return f"近 7 日未蒐錄到{label}相關報導。"
        c = v["cnt"]
        return f"近 3 日 {v['n']} 則：偏空 {c['bearish']}、中性 {c['neutral']}、偏多 {c['bullish']}（規則式初判）。最新：{by_region[r][0]['title']}"

    def links(r):
        # 代表報導：近 3 日 A 級 → B 級 → 其餘，同級取最新；同一事件只列一則
        rank = {"A": 0, "B": 1, "C": 2}
        pool = sorted(by_region[r], key=lambda a: (a["date"] < since3, rank.get(a.get("tier"), 1), -(datetime.fromisoformat(a["ts"]).timestamp() if a.get("ts") else 0)))
        out, seen_t = [], set()
        for a in pool:
            k = norm_title(a["title"])[:24]
            if k in seen_t:
                continue
            seen_t.add(k)
            out.append({**{k2: a[k2] for k2 in ("title", "source", "date", "url")}, "tier": a.get("tier", "B")})
            if len(out) == 4:
                break
        return out

    if views["intl"] and views["domestic"]:
        auto_diag = (f"外媒整體{STANCE_LABEL[views['intl']['stance']]}、國內媒體整體{STANCE_LABEL[views['domestic']['stance']]}；"
                     + ("兩者立場明顯分歧，建議比對原文確認落差來源。" if gap >= 65 else "兩者立場大致一致。"))
    else:
        auto_diag = "外媒或國內報導量不足，尚無法比較立場落差。"
    if views["china"] and views["domestic"]:
        auto_diag += (f"陸港媒體整體{STANCE_LABEL[views['china']['stance']]}"
                      + ("，與國內敘事明顯不同，宜留意對岸政策訊號與輿論操作。" if gap_cn >= 65 else "。"))
    if verify:
        auto_diag += "（注意：近 3 日僅有低可信或單一來源報導，風險等級已暫降，待權威來源證實。）"
    issue_labels = "、".join(types[k]["label"] for k in issues) or "一般監測"
    auto_impl = (f"本議題近期以「{issue_labels}」面向為主"
                 + ("，熱度已高於門檻，建議 24–72 小時內完成影響盤點。" if above else
                    "，預估 72 小時內可能升破門檻，建議提前準備因應。" if peak >= th else
                    "，建議持續觀察並留意早期預警指標。"))
    sv = views["social"]
    # 議題標題取近期 A/B 級來源報導（非投資專欄或轉載）
    recent_pool = [a for a in arts[:60] if a.get("region") != "social"]
    headline = next((a for a in recent_pool if a.get("tier") == "A"), None) or \
        next((a for a in recent_pool if a.get("tier") == "B"), None) or (arts[0] if arts else None)

    return {
        "id": spec["id"],
        "keywordId": spec.get("keywordId"),
        "group": spec.get("group", ""),
        "emerging": bool(spec.get("emerging")),
        "title": an.get("title") or spec.get("title") or (f"{spec['name']}：{headline['title']}" if headline else spec["name"]),
        "sector": spec.get("sector", "未分類"),
        "riskLevel": risk,
        "stageLabel": stage,
        "velocity": velocity,
        "impactScore": spec.get("impact", 60),
        "narrativeGapScore": gap,
        "crossStraitGapScore": gap_cn,
        "credibility": {"level": cred, "abSources": len(recent_ab), "aSources": len(recent_a), "lowTierItems": recent_c, "needsVerification": verify},
        "weightedCounts": wcounts,
        "history7d": hist,
        "dailyCounts": counts,
        "forecast72h": fc, "forecastUpper": up, "forecastLower": lo,
        "threshold": th,
        "perspectives": {
            "intl": {"stance": views["intl"]["stance"] if views["intl"] else "neutral", "summary": summary("intl", "外媒"), "articles": links("intl")},
            "domestic": {"stance": views["domestic"]["stance"] if views["domestic"] else "neutral", "summary": summary("domestic", "國內"), "articles": links("domestic")},
            "china": {"stance": views["china"]["stance"] if views["china"] else "neutral", "summary": summary("china", "陸港媒體"), "articles": links("china")},
            "social": {"sentimentTemp": f"{STANCE_LABEL[sv['stance']]}（{sv['n']} 則）" if sv else "無資料", "riskNote": summary("social", "社群／自媒體"), "articles": links("social")},
        },
        "narrativeGap": {
            "diagnosis": an.get("diagnosis") or auto_diag,
            "blindSpot": an.get("blindSpot", ""),
            "strategicImplication": an.get("strategicImplication") or auto_impl,
        },
        "playbook": {
            "source": pb_source,
            "issues": [{"key": k, "label": types[k]["label"]} for k in issues],
            "triggers": triggers,
            "actions": actions,
        },
    }


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--sources", default="config/sources.json")
    ap.add_argument("--all-queries", action="store_true", help="本次查詢所有議題（不輪詢）")
    ap.add_argument("--no-enrich", action="store_true", help="略過摘要補全（本機測試用）")
    args = ap.parse_args()
    root = Path(args.root)

    cfg = load_json(root / args.sources, {})
    taxonomy = load_json(root / "config/taxonomy.json", None)
    playbooks = load_json(root / "config/playbooks.json", None)
    analysis = load_json(root / "config/analysis.json", {})
    keywords = [k for k in load_json(root / "data/keywords.json", []) if k.get("active", True)]
    archive = load_json(root / "data/archive.json", {"articles": []})
    if taxonomy is None or playbooks is None:
        sys.exit("缺少 config/taxonomy.json 或 config/playbooks.json")

    now = datetime.now(TPE)
    ref = now.strftime("%Y-%m-%d")
    since = (now - timedelta(days=cfg.get("lookbackDays", 3))).strftime("%Y-%m-%d")
    keep_since = (now - timedelta(days=ARCHIVE_DAYS)).strftime("%Y-%m-%d")

    old = [a for a in archive.get("articles", []) if a.get("date", "") >= keep_since and a.get("urlKey")]
    known_kw = {k for a in old for k in a.get("kw", [])}

    sources = [dict(s) for s in cfg.get("feeds", []) if s.get("enabled", True)]
    for s in sources:
        if s.get("type") == "federal_register" or s.get("lookbackDays"):
            s["_since"] = (now - timedelta(days=s.get("lookbackDays", 7))).strftime("%Y-%m-%d")
    gn_cfg = cfg.get("googleNews", {})
    gn = google_news_sources(keywords, gn_cfg, known_kw, args.all_queries) if gn_cfg.get("enabled", True) else []
    print(f"抓取 {len(sources)} 個固定來源＋{len(gn)} 組 Google News 查詢…")
    raw, status = collect(sources, since, workers=4)
    raw2, status2 = collect(gn, since, workers=int(gn_cfg.get("workers", 3)))
    raw += raw2
    status += status2

    clf = Classifier(taxonomy, playbooks)
    registry = SourceRegistry(load_json(root / "config/source_registry.json", {}))
    kw_matchers = [(kw, keyword_matcher(kw, make_tests)) for kw in keywords]

    # 標題尾綴（網站名、欄目）以語料頻率判定；先清理再去重，同一報導較易比對
    tcounts = suffix_counts([a["title"] for a in old] + [it["title"] for it in raw])
    for it in raw:
        it["title"] = clean_title(it["title"], it["source"], tcounts)
    by_url = {a["urlKey"]: a for a in old}
    by_title = {norm_title(a["title"]): k for k, a in by_url.items()}
    added = 0
    for it in raw:
        key = canonical_url(it["url"])
        tkey = norm_title(it["title"])
        if key in by_url or (tkey and tkey in by_title):
            old_a = by_url.get(key) or by_url.get(by_title.get(tkey, ""))
            for f in ("effectiveOn", "commentsClose"):  # 聯邦公報生效日／意見截止日可能後補
                if old_a is not None and it.get(f):
                    old_a[f] = it[f]
            continue
        text = f"{it['title']} {it['summary']}".lower()
        matched = [kw for kw, m in kw_matchers if m(text)]
        sector = clf.sector(text) or (matched[0]["sector"] if matched else None) or it.get("sectorHint")
        if not sector and not it.get("official") and cfg.get("dropUnclassified", True):
            continue
        stance = clf.stance(text)
        issues = clf.issues(text)
        risk = clf.article_risk(it["title"], it["summary"], stance, it.get("official"), issues)
        if not issues and risk in ("critical", "high"):
            issues = ["general"]  # 高風險但無法歸類者，套用一般監測範本，確保每則重點新聞都有因應建議
        by_url[key] = {
            "id": "ART-" + hashlib.sha1(key.encode()).hexdigest()[:10],
            "urlKey": key, "title": it["title"], "url": it["url"], "source": it["source"],
            "region": it["region"], "qRegion": it["region"], "domain": it.get("domain", ""), "ts": it.get("ts"),
            "sector": sector or "產經政策",
            "date": it["date"], "riskLevel": risk, "stance": stance, "issues": issues,
            "official": it.get("official", False),
            "summary": it["summary"], "sumOk": it["sumOk"],
            "firstSeen": now.isoformat(timespec="seconds"),
            **{f: it[f] for f in ("effectiveOn", "commentsClose") if it.get(f)},
        }
        if tkey:
            by_title[tkey] = key
        added += 1

    articles = sorted(by_url.values(), key=lambda a: (a["date"], a["firstSeen"]), reverse=True)
    # 先前已收錄的官方網站非政策內容（徵才、招標、國家簡介）一併移除
    excl = next((f.get("excludeTitle") for f in cfg.get("feeds", []) if f.get("excludeTitle")), None)
    if excl:
        articles = [a for a in articles if not (a.get("official") and (re.search(excl, a["title"], re.I) or len(a["title"]) < 8
                                                                      or a["title"].strip(" -") == a["source"] or a["title"].strip(" -") == "經濟部"))]

    # 舊資料轉換：移除先前版本加上的「…」截斷，標記待補全
    for a in articles:
        if "sumOk" not in a:
            was_cut = a.get("summary", "").rstrip().endswith("…")
            a["summary"], ok = finalize_summary(a.get("summary", ""), a["title"])
            a["sumOk"] = ok and not was_cut

    window = (now - timedelta(days=cfg.get("publishDays", 7))).strftime("%Y-%m-%d")
    enrich_cfg = cfg.get("enrich", {})
    top_cfg = cfg.get("top", {})
    sec_cfg = cfg.get("sectorTop", {})
    sec_on = sec_cfg.get("enabled", True)
    kw_info = {kw["id"]: (kw["name"], kw.get("impact", 60)) for kw in keywords}
    kw_by_id = {kw["id"]: kw for kw in keywords}
    issue_labels = {k: v["label"] for k, v in playbooks["types"].items()}

    def prepare():
        """來源判讀 → 議題比對 → 同一事件歸併 → 重要性評分（解碼網址後需重跑）"""
        for a in articles:
            a["title"] = clean_title(a["title"], a["source"], tcounts)
            if not is_gn(a["url"]):
                a["domain"] = domain_of(a["url"])
            base = a.get("qRegion") or a.get("region", "domestic")
            a.setdefault("qRegion", base if base in ("domestic", "intl") else "domestic")
            a["region"], a["tier"] = registry.classify(a["source"], a.get("domain", ""), a["qRegion"])
            if a.get("official"):
                a["tier"] = "A"
            text = f"{a['title']} {a.get('summary', '')}".lower()
            if "issues" not in a:
                a["issues"] = clf.issues(text) or (["general"] if a.get("riskLevel") in ("critical", "high") else [])
            a.setdefault("official", False)
            a["riskLevel"] = clf.article_risk(a["title"], a.get("summary", ""), a.get("stance", "neutral"), a["official"], a.get("issues", []))
            a["kw"] = [kw["id"] for kw, m in kw_matchers if m(text)]
            # 產業歸屬：詞典證據薄弱（僅 1 個詞命中）時，改依影響最高之追蹤議題的產業
            if a["kw"] and not a.get("sectorFixed"):
                lex, hits = clf.sector(text, with_score=True)
                top_kw = max((kw_by_id[k] for k in a["kw"] if k in kw_by_id), key=lambda k: k.get("impact", 60), default=None)
                cross = {"產經政策", "總體經濟", "兩岸產經"}  # 跨產業議題：有產業詞時優先歸產業
                ks = top_kw.get("sector") if top_kw else None
                if ks and (hits == 0 or (hits <= 1 and ks not in cross)):
                    a["sector"] = ks
                elif lex:
                    a["sector"] = lex
        live = [a for a in articles if a["date"] >= window and not a.get("dupOf")]
        n = cluster_stories(live)
        score_articles(live, now, kw_info, issue_labels)
        return live, n

    pub_arts, n_stories = prepare()

    # 摘要補全：只針對「重要且緊急」排名前段的事件（非全部新聞），確保十大要聞皆有摘要
    if enrich_cfg.get("enabled", True) and not args.no_enrich:
        cands = enrich_candidates(pub_arts, now, n_stories=int(enrich_cfg.get("topStories", 40)),
                                  window_h=float(top_cfg.get("windowHours", 48)),
                                  sector_per=int(sec_cfg.get("perSector", 5)) if sec_on else 0,
                                  sector_window_h=float(sec_cfg.get("windowHours", 24)),
                                  sector_min=float(sec_cfg.get("minScore", 50)))
        est = enrich_articles(articles, window, enrich_cfg, candidates=cands)
        print(f"摘要補全（十大要聞候選）：候選 {est['candidates']}、Google News 解碼 {est['gnDecoded']}（失敗 {est['gnFailed']}）、"
              f"補上摘要 {est['filled']}、未成功 {est['failed']}")
        status.append({"name": "摘要補全", "ok": True, "items": est["filled"], "detail": est})

    # 解碼後與直接來源重複者標記 dupOf（保留於歷史以免重複抓取，但不發布、不計入議題）
    seen_url = {}
    for a in sorted(articles, key=lambda x: (is_gn(x.get("gnUrl") or x["url"]) or bool(x.get("gnUrl")), x["firstSeen"])):
        k = canonical_gn_safe(a["url"])
        if k in seen_url and seen_url[k] is not a:
            a["dupOf"] = seen_url[k]["id"]
            keep = seen_url[k]
            if not keep.get("sumOk") and a.get("sumOk"):
                keep["summary"], keep["sumOk"] = a["summary"], True
        else:
            seen_url[k] = a
            a.pop("dupOf", None)

    pub_arts, n_stories = prepare()
    # 外文候選標題先譯成中文，供跨語言辨識同一事件（例：英文與中文報導同一則 MyData 外洩）
    tr = Translator(archive.get("tcache") or {}, max_calls=int(cfg.get("translateMaxCalls", 300)))
    cand = sorted((a for a in pub_arts if a.get("tier") in ("A", "B") and a.get("_age", 999) <= 72), key=lambda a: -a.get("priority", 0))[:60]
    for a in cand:
        zh = tr.zh(a["title"])
        if zh:
            a["_zh"] = zh
    top10 = select_top(pub_arts, now, n=int(top_cfg.get("count", 10)), window_h=float(top_cfg.get("windowHours", 48)),
                       kw_info=kw_info, max_per_topic=int(top_cfg.get("maxPerTopic", 2)))
    print(f"十大要聞：選出 {len(top10)} 則（皆附摘要）")
    sector_top = select_by_sector(pub_arts, now, per=int(sec_cfg.get("perSector", 5)), window_h=float(sec_cfg.get("windowHours", 24)),
                                  min_score=float(sec_cfg.get("minScore", 50)), kw_info=kw_info,
                                  max_per_topic=int(sec_cfg.get("maxPerTopic", 2))) if sec_on else {}
    print("各產業重點新聞：" + "、".join(f"{k} {len(v)}" for k, v in sector_top.items()) if sector_top else "各產業重點新聞：無達標")

    # 要聞在地化：外文標題與摘要譯為繁中，並附對台意涵（規則研判）
    by_id = {a["id"]: a for a in pub_arts}
    stories = defaultdict(list)
    for a in pub_arts:
        stories[a.get("storyId") or a["id"]].append(a)
    for item in [*top10, *(t for v in sector_top.values() for t in v)]:
        r = by_id.get(item["id"])
        if not r:
            continue
        members = stories.get(r.get("storyId") or r["id"], [r])
        item["implication"] = implication(item, r, members)
        zt, zs = tr.zh(r["title"]), tr.zh(item["summary"])
        if zt:
            item["titleZh"] = zt
        if zs:
            item["summaryZh"] = zs
    print(f"要聞翻譯：呼叫 {tr.calls} 次、失敗 {tr.fails} 次、快取 {len(tr.cache)} 筆")
    status.append({"name": "要聞翻譯", "ok": not tr.disabled, "items": tr.calls - tr.fails})


    all_articles = articles
    articles = [a for a in articles if not a.get("dupOf")]

    collect_start = min((a["firstSeen"][:10] for a in articles), default=ref)
    ctx = {"ref": ref, "now": now, "playbooks": playbooks, "collect_start": collect_start, "registry": registry,
           "defaults": {"heatScale": cfg.get("heatScale", 10), "heatThreshold": cfg.get("heatThreshold", 70)}}

    events, ev_arts = [], {}
    for i, kw in enumerate(keywords):
        spec = {"id": f"TOP-{i + 1:02d}", "keywordId": kw["id"], "name": kw["name"], "group": kw.get("group", ""),
                "sector": kw.get("sector", "未分類"), "impact": kw.get("impact", 60), "threshold": kw.get("heatThreshold"),
                "heatScale": kw.get("heatScale"), "analysis": analysis.get(kw["id"], {})}
        ev_arts[spec["id"]] = [a for a in articles if kw["id"] in a["kw"]]
        events.append(build_event(spec, ev_arts[spec["id"]], ctx))

    # 新興議題：近 3 日高風險、但未命中任何追蹤詞的報導，依（產業 × 議題類型）聚集
    since3 = day_list(ref, 3)[0]
    primary_issue = lambda a: (a.get("issues") or ["default"])[0]
    groups = defaultdict(list)
    for a in articles:
        if a["date"] >= since3 and not a["kw"] and a["riskLevel"] in ("critical", "high") and a["region"] != "social":
            groups[(a["sector"], primary_issue(a))].append(a)
    # 新興議題須至少 2 家 A/B 級來源，避免單一轉載或自媒體觸發
    groups = {k: v for k, v in groups.items() if len({a["source"] for a in v if a.get("tier") in ("A", "B")}) >= 2}
    min_n = cfg.get("emergingMinArticles", 3)
    emerging = sorted(((k, v) for k, v in groups.items() if len(v) >= (min_n if k[1] != "default" else min_n * 2)),
                      key=lambda kv: -len(kv[1]))
    for (sector, issue), hot in emerging[: cfg.get("emergingMax", 6)]:
        label = playbooks["types"].get(issue, playbooks["default"])["label"]
        # 以代表性報導命名（A／B 級、重要性最高者），讓讀者一眼看出是什麼事
        lead = max((a for a in hot if a.get("tier") in ("A", "B")), key=lambda a: (a.get("priority", 0), a.get("tier") == "A"), default=hot[0])
        head = tr.zh(lead["title"]) or lead["title"]
        head = re.sub(r"\s+", " ", head).strip()
        lim = 30 if CJK_RE.search(head) else 70
        short = head if len(head) <= lim else re.split(r"[，,：:；;｜|—–]\s*", head)[0][:lim]
        spec = {"id": "EMG-" + hashlib.md5(f"{sector}|{issue}".encode()).hexdigest()[:6].upper(),
                "name": short, "title": f"新興風險：{head}",
                "group": f"新興議題・{sector}・{label}（近 3 日 {len(hot)} 則，未納入追蹤詞）", "sector": sector, "impact": 70, "emerging": True}
        pool = [x for x in articles if not x["kw"] and x["sector"] == sector and primary_issue(x) == issue]
        ev_arts[spec["id"]] = pool
        ev = build_event(spec, pool, ctx)
        ev["riskLevel"] = max(ev["riskLevel"], "medium", key=lambda r: RISK_RANK[r])
        ev["narrativeGap"]["blindSpot"] = "此議題尚未納入追蹤關鍵字，建議評估是否新增。代表性報導：" + "；".join(a["title"][:40] for a in hot[:3])
        events.append(ev)

    # 議題深化：台廠曝險、事件要素、動態產業影響、市場驗證
    companies = load_json(root / "config/tw_companies.json", {}).get("companies", [])
    ana = Analyzer(companies, now)
    market_ok = ana.load_market() if cfg.get("marketData", True) else []
    print(f"市場資料：{('、'.join(market_ok)) or '無'}（{len(ana.market)} 檔）")
    for ev in events:
        arts_e = ev_arts.get(ev["id"], [])
        recent = [a for a in arts_e if a["date"] >= since3] or arts_e[:10]
        exp = ana.exposure(recent)
        el = ana.elements(recent)
        base = ev["impactScore"]
        dyn, why = ana.dynamic_impact(base, recent, exp, ev["credibility"]["level"])
        ev.update({"exposure": exp, "elements": el, "impactBase": base, "impactScore": dyn, "impactWhy": why})
        mn = market_note(exp, ev["riskLevel"])
        if mn:
            ev["market"] = mn
        # 依事件要素產生具體的第一步因應（取代純範本）
        parts = []
        if el["countries"]:
            parts.append("涉及" + "、".join(el["countries"][:3]))
        if exp:
            parts.append("提及台廠" + "、".join(e["name"] for e in exp[:4]))
        if el["dates"]:
            parts.append("時程：" + "；".join(d["text"] for d in el["dates"][:2]))
        if el["official"]:
            parts.append("官方文件：" + el["official"][0]["title"][:40])
        if parts and ev["playbook"]["source"] != "analyst":
            ev["playbook"]["actions"].insert(0, {"phase": "24 小時內", "owner": "研析幕僚", "task": "確認本案要素並評估對台影響（" + "；".join(parts) + "）"})

    # 議題標題中的外文代表報導譯為中文（原文保留於 titleOrig）
    for ev in events:
        name, sep, head = ev["title"].partition("：")
        if sep and not ev.get("emerging"):
            zh = tr.zh(head)
            if zh:
                ev["titleOrig"], ev["title"] = ev["title"], f"{name}：{zh}"
    print(f"翻譯合計：呼叫 {tr.calls} 次、失敗 {tr.fails} 次")

    # 與上次更新相比、預測驗證、行事曆
    by_id_all = {a["id"]: a for a in pub_arts}
    cur_snap = snapshot(events, top10, by_id_all, now.isoformat(timespec="seconds"))
    changes = diff_snapshots(archive.get("snapshot"), cur_snap)
    fc_log, fc_skill = evaluate_forecasts(archive.get("fcLog") or {}, events, now)
    calendar = build_calendar(load_json(root / "config/calendar.json", {}).get("events", []), pub_arts, now, events=events)
    chg_txt = "首次執行" if not changes else "新進十大 %d、風險升級 %d" % (len(changes["newTop"]), len(changes["riskUp"]))
    print(f"變化摘要：{chg_txt}；預測驗證：{fc_skill or '累積中'}；行事曆 {len(calendar)} 項")

    save_json(root / "data/archive.json", {"updatedAt": now.isoformat(timespec="seconds"),
               "tcache": tr.prune(keep_since), "snapshot": cur_snap, "fcLog": fc_log,
               "articles": [{k: v for k, v in a.items() if k not in ("_t", "_age", "_reasons", "_zh")} for a in all_articles]}, pretty=False)

    pub_arts = [a for a in pub_arts if not a.get("dupOf")]
    hidden = ("urlKey", "firstSeen", "kw", "gnUrl", "enrich", "dupOf", "qRegion", "sectorHint", "_t", "_age", "_reasons", "_zh", "storyAB", "storyAgg")

    GN_PREFIX = "https://news.google.com/rss/articles/"

    def pub(a):
        """精簡發布欄位：省略預設值與前端不需要的欄位，Google News 轉址以短碼表示（前端還原）。"""
        o = {k: v for k, v in a.items() if k not in hidden and k not in ("domain", "sumOk")}
        st = "ok" if a.get("sumOk") else "partial" if a.get("summary") else None
        if st:
            o["sumState"] = st
        if not o.get("summary"):
            o.pop("summary", None)
        for k in ("issues",):
            if not o.get(k):
                o.pop(k, None)
        if not o.get("official"):
            o.pop("official", None)
        if (o.get("storySize") or 1) <= 1:
            o.pop("storySize", None)
            o.pop("storyId", None)
        if o["url"].startswith(GN_PREFIX):
            o["url"] = "gn:" + o["url"][len(GN_PREFIX):].split("?")[0]
        return o

    # 分段發布：核心檔（近 coreHours 小時情資＋議題＋十大／各產業要聞）先載入，完整 7 日情資另檔背景載入
    core_h = float(cfg.get("coreHours", 48))
    core_ids = {a["id"] for a in pub_arts if a.get("_age", 999) <= core_h}
    top_ids = {t["id"] for t in top10} | {t["id"] for v in sector_top.values() for t in v}
    published_core = [pub(a) for a in pub_arts if a["id"] in core_ids or a["id"] in top_ids]
    published_rest = [pub(a) for a in pub_arts if not (a["id"] in core_ids or a["id"] in top_ids)]
    published = published_core
    ok = sum(1 for s in status if s["ok"])
    n_emg = len(events) - len(keywords)
    out = {
        "meta": {
            "lastSync": now.isoformat(timespec="seconds"),
            "sourceNote": f"本次 {ok}/{len(status)} 個來源成功、新增 {added} 則；追蹤議題 {len(keywords)} 個、新興議題 {n_emg} 個。立場與風險為規則式初判，請以原文為準。",
            "sourceStatus": status,
            "stories": n_stories,
            "top10": top10,
            "sectorTop": sector_top,
            "changes": changes,
            "forecastSkill": fc_skill,
            "calendar": calendar,
            "marketSources": market_ok,
            "sectorTopRule": {"perSector": int(sec_cfg.get("perSector", 5)), "windowHours": float(sec_cfg.get("windowHours", 24)),
                              "minScore": float(sec_cfg.get("minScore", 50))},
            "tierCounts": dict(Counter(a.get("tier", "B") for a in pub_arts)),
            "regionCounts": dict(Counter(a["region"] for a in pub_arts)),
        },
        "issueTypes": {**{k: {"label": v["label"], "triggers": v["triggers"], "actions": v["actions"]} for k, v in playbooks["types"].items()},
                       "general": {k: playbooks["default"][k] for k in ("label", "triggers", "actions")}},
        "events": events,
        "articles": published,
    }
    out["meta"]["articlesFull"] = {"url": "intel_articles.json", "count": len(published_core) + len(published_rest),
                                   "coreHours": core_h, "coreCount": len(published_core)}
    save_json(root / "data/intel_latest.json", out, pretty=False)
    save_json(root / "data/intel_articles.json", {"lastSync": out["meta"]["lastSync"], "articles": published_rest}, pretty=False)
    dist = Counter(e["riskLevel"] for e in events)
    print(f"完成：新增 {added} 則，發布 {len(published)} 則；議題 {len(events)} 個（風險分布 {dict(dist)}）；來源成功 {ok}/{len(status)}")
    if ok == 0 and status:
        sys.exit("所有來源皆抓取失敗")


if __name__ == "__main__":
    main()
