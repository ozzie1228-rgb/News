#!/usr/bin/env python3
"""
產業輿情情資抓取與研析管線
- 讀取 config/sources.json 的 RSS / Atom / API 來源，以及 data/keywords.json 的追蹤關鍵字
- 依關鍵字自動向 Google News RSS 查詢（中文 / 英文）
- 正規化、去重、依 config/taxonomy.json 分類產業、初判風險與立場
- 累積 14 日歷史於 data/archive.json，計算每個追蹤議題的熱度、增速、72H 預估與內外立場落差
- 產出 data/intel_latest.json 供前端頁面讀取

用法：python scripts/fetch_intel.py [--root .] [--sources config/sources.json]
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import math
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit, parse_qsl, urlencode

import feedparser
import requests

TPE = timezone(timedelta(hours=8))
UA = "IndustryIntelBot/1.0 (+https://github.com; RSS reader for internal industry monitoring)"
ARCHIVE_DAYS = 14
TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ocid", "guccounter"}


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
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2 if pretty else None), encoding="utf-8")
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


def to_tpe_date(struct_or_ts) -> str | None:
    if struct_or_ts is None:
        return None
    if isinstance(struct_or_ts, (int, float)):
        dt = datetime.fromtimestamp(struct_or_ts, tz=timezone.utc)
    else:
        dt = datetime.fromtimestamp(calendar.timegm(struct_or_ts), tz=timezone.utc)
    return dt.astimezone(TPE).strftime("%Y-%m-%d")


def make_matcher(terms):
    """中文：字串包含；英文：完整單字比對（容許複數 s/es）。"""
    tests = []
    for t in terms:
        t = str(t).strip()
        if not t:
            continue
        low = t.lower()
        if re.fullmatch(r"[\x20-\x7e]+", t):
            rx = re.compile(r"(^|[^a-z0-9])" + re.escape(low) + r"(e?s)?(?=$|[^a-z0-9])")
            tests.append(lambda s, rx=rx: rx.search(s) is not None)
        else:
            tests.append(lambda s, low=low: low in s)
    return lambda s: any(f(s) for f in tests)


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
                time.sleep(2 * (i + 1))
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            if i < retries:
                time.sleep(2 * (i + 1))
    raise last


def parse_feed(src: dict, content: bytes, since: str):
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"無法解析 feed：{feed.bozo_exception}")
    items = []
    for e in feed.entries[: src.get("maxItems", 40)]:
        date = to_tpe_date(e.get("published_parsed") or e.get("updated_parsed"))
        if not date or date < since:
            continue
        title = clean_text(e.get("title", ""))
        source_name = src["name"]
        # Google News 標題格式為「標題 - 媒體」，並附 <source> 標籤
        if src.get("type") == "google_news":
            src_tag = e.get("source") or {}
            if src_tag.get("title"):
                source_name = src_tag["title"]
                suffix = f" - {source_name}"
                if title.endswith(suffix):
                    title = title[: -len(suffix)]
        link = e.get("link", "")
        if not title or not link:
            continue
        summary = clean_text(e.get("summary", ""), 180)
        if src.get("type") == "google_news":
            summary = ""  # Google News 摘要僅重複標題
        items.append({"title": title, "url": link, "source": source_name, "date": date, "summary": summary,
                      "region": src.get("region", "domestic"), "sectorHint": src.get("sectorHint")})
    return items


def parse_cnyes(src: dict, content: bytes, since: str):
    data = json.loads(content)
    lst = (data.get("items") or {}).get("data") or data.get("data") or []
    items = []
    for n in lst[: src.get("maxItems", 40)]:
        ts = n.get("publishAt")
        date = to_tpe_date(ts) if ts else None
        if not date or date < since or not n.get("newsId"):
            continue
        items.append({"title": clean_text(n.get("title", "")), "url": f"https://news.cnyes.com/news/id/{n['newsId']}",
                      "source": src["name"], "date": date, "summary": clean_text(n.get("summary", ""), 180),
                      "region": src.get("region", "domestic"), "sectorHint": src.get("sectorHint")})
    return items


def google_news_sources(keywords, cfg):
    """依啟用中的追蹤關鍵字，自動產生 Google News 中英文查詢。"""
    out = []
    for kw in keywords:
        if not kw.get("active", True):
            continue
        terms = [kw["name"], *kw.get("aliases", [])]
        zh = [t for t in terms if not re.fullmatch(r"[\x20-\x7e]+", t)]
        en = [t for t in terms if re.fullmatch(r"[\x20-\x7e]+", t)]
        q_zh = " OR ".join(f'"{t}"' for t in (zh or terms)[:6])
        q_en = " OR ".join(f'"{t}"' for t in (en or terms)[:6])
        days = cfg.get("days", 3)
        out.append({"name": f"Google News（{kw['name']}・中文）", "type": "google_news", "region": "domestic",
                    "sectorHint": kw.get("sector"), "maxItems": cfg.get("maxItems", 30),
                    "url": f"https://news.google.com/rss/search?q={quote_plus(q_zh + f' when:{days}d')}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"})
        if en:
            out.append({"name": f"Google News（{kw['name']}・英文）", "type": "google_news", "region": "intl",
                        "sectorHint": kw.get("sector"), "maxItems": cfg.get("maxItems", 30),
                        "url": f"https://news.google.com/rss/search?q={quote_plus(q_en + f' when:{days}d')}&hl=en-US&gl=US&ceid=US:en"})
    return out


def collect(sources, since):
    items, status = [], []
    for src in sources:
        t0 = time.time()
        try:
            r = http_get(src["url"])
            parsed = parse_cnyes(src, r.content, since) if src.get("type") == "cnyes" else parse_feed(src, r.content, since)
            items.extend(parsed)
            status.append({"name": src["name"], "ok": True, "items": len(parsed), "ms": int((time.time() - t0) * 1000)})
            print(f"  ✓ {src['name']}: {len(parsed)}")
        except Exception as e:
            status.append({"name": src["name"], "ok": False, "error": str(e)[:200]})
            print(f"  ✗ {src['name']}: {e}", file=sys.stderr)
        time.sleep(0.6)  # 對來源站保持禮貌
    return items, status


# ----------------------------------------------------------------------------
# 分類（規則式初判）
# ----------------------------------------------------------------------------
class Classifier:
    def __init__(self, taxonomy):
        self.sectors = [(s, make_matcher(terms)) for s, terms in taxonomy["sectors"].items()]
        self.sector_terms = taxonomy["sectors"]
        self.crit = make_matcher(taxonomy["risk"]["critical"])
        self.high = make_matcher(taxonomy["risk"]["high"])
        self.bear = [make_matcher([t]) for t in taxonomy["stance"]["bearish"]]
        self.bull = [make_matcher([t]) for t in taxonomy["stance"]["bullish"]]
        self.intl_sources = {s.lower() for s in taxonomy.get("intlSources", [])}
        self.social_sources = {s.lower() for s in taxonomy.get("socialSources", [])}

    def sector(self, text, hint=None):
        best, score = None, 0
        for name, m in self.sectors:
            n = sum(1 for t in self.sector_terms[name] if make_matcher([t])(text))
            if n > score:
                best, score = name, n
        return best or hint

    def stance(self, text):
        b = sum(1 for m in self.bear if m(text))
        u = sum(1 for m in self.bull if m(text))
        return "bearish" if b > u else "bullish" if u > b else "neutral"

    def risk(self, text, stance):
        if self.crit(text):
            return "critical"
        if self.high(text):
            return "high"
        return "medium" if stance == "bearish" else "low" if stance == "bullish" else "medium"

    def region(self, source, default):
        s = source.lower()
        if s in self.social_sources:
            return "social"
        if s in self.intl_sources:
            return "intl"
        return default


# ----------------------------------------------------------------------------
# 議題指標計算
# ----------------------------------------------------------------------------
def heat_of(count, scale):
    return round(100 * (1 - math.exp(-count / max(scale, 0.1))))


def forecast(hist):
    """以近 4 日線性趨勢 + 阻尼外推 72 小時，區間依殘差擴張。"""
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
        acc += 0.8 ** h
        f = max(0, min(100, last + slope * acc))
        band = 1.28 * sd * math.sqrt(h) + 4
        out.append(round(f)); up.append(round(min(100, f + band))); lo.append(round(max(0, f - band)))
    return out, up, lo


STANCE_SCORE = {"bearish": -1, "neutral": 0, "bullish": 1}
STANCE_LABEL = {"bearish": "偏空", "neutral": "中性", "bullish": "偏多"}


def region_view(arts, since3):
    recent = [a for a in arts if a["date"] >= since3] or arts[:5]
    if not recent:
        return None
    cnt = {k: sum(1 for a in recent if a["stance"] == k) for k in STANCE_SCORE}
    score = sum(STANCE_SCORE[a["stance"]] for a in recent) / len(recent)
    stance = "bearish" if score <= -0.2 else "bullish" if score >= 0.2 else "neutral"
    return {"stance": stance, "score": score, "n": len(recent), "cnt": cnt}


def build_topic(kw, idx, articles, ref, analysis, defaults):
    m = make_matcher([kw["name"], *kw.get("aliases", [])])
    arts = sorted([a for a in articles if m((a["title"] + " " + a["summary"]).lower())], key=lambda a: a["date"], reverse=True)
    days = [(datetime.strptime(ref, "%Y-%m-%d") - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    counts = [sum(1 for a in arts if a["date"] == d) for d in days]
    scale = kw.get("heatScale", defaults["heatScale"])
    hist = [heat_of(c, scale) for c in counts]
    recent3, prev3 = sum(counts[-3:]), sum(counts[-6:-3])
    velocity = max(-300, min(300, round((recent3 - prev3) / max(prev3, 1) * 100)))
    fc, up, lo = forecast(hist)
    th = kw.get("heatThreshold", defaults["heatThreshold"])
    since3 = days[-3]

    by_region = {r: [a for a in arts if a["region"] == r] for r in ("intl", "domestic", "social")}
    views = {r: region_view(by_region[r], since3) for r in by_region}
    gap = round(abs(views["intl"]["score"] - views["domestic"]["score"]) * 50) if views["intl"] and views["domestic"] else 0

    recent_arts = [a for a in arts if a["date"] >= since3]
    crit_share = (sum(1 for a in recent_arts if a["riskLevel"] == "critical") / len(recent_arts)) if recent_arts else 0
    surging = recent3 >= 3 and velocity >= 50          # 樣本太少時不以增速判定，避免雜訊
    peak = max(fc)
    if hist[-1] >= th and (surging or crit_share >= 0.5):
        risk = "critical"
    elif hist[-1] >= th or peak >= th or (surging and crit_share >= 0.3):
        risk = "high"
    elif hist[-1] >= th * 0.5 or surging or crit_share >= 0.3:
        risk = "medium"
    else:
        risk = "low"

    if hist[-1] >= th and abs(velocity) < 20:
        stage = "高檔盤整"
    elif surging:
        stage = "快速升溫"
    elif velocity >= 15 and recent3 >= 2:
        stage = "持續升溫"
    elif velocity <= -20:
        stage = "降溫"
    else:
        stage = "低度觀察" if hist[-1] < th * 0.6 else "持平"

    def summary(r, label):
        v = views[r]
        if not v:
            return f"近 7 日未蒐錄到{label}相關報導。"
        c = v["cnt"]
        return f"近 3 日 {v['n']} 則報導：偏空 {c['bearish']}、中性 {c['neutral']}、偏多 {c['bullish']}（規則式立場初判）。最新：{by_region[r][0]['title']}"

    def links(r):
        return [{k: a[k] for k in ("title", "source", "date", "url")} for a in by_region[r][:3]]

    an = analysis.get(kw["id"], {})
    if views["intl"] and views["domestic"]:
        auto_diag = (f"外媒整體{STANCE_LABEL[views['intl']['stance']]}、國內媒體整體{STANCE_LABEL[views['domestic']['stance']]}；"
                     + ("兩者立場明顯分歧，建議比對原文確認落差來源。" if gap >= 65 else "兩者立場大致一致。"))
    else:
        auto_diag = "外媒或國內報導量不足，尚無法比較立場落差。"

    sv = views["social"]
    social_temp = f"{STANCE_LABEL[sv['stance']]}（{sv['n']} 則）" if sv else "無資料"

    return {
        "id": f"TOP-{idx:02d}",
        "keywordId": kw["id"],
        "title": an.get("title") or f"{kw['name']}：{arts[0]['title']}" if arts else (an.get("title") or kw["name"]),
        "sector": kw.get("sector", "未分類"),
        "riskLevel": an.get("riskOverride") or risk,
        "stageLabel": stage,
        "velocity": velocity,
        "impactScore": kw.get("impact", defaults["impact"]),
        "narrativeGapScore": gap,
        "history7d": hist,
        "dailyCounts": counts,
        "forecast72h": fc, "forecastUpper": up, "forecastLower": lo,
        "threshold": th,
        "perspectives": {
            "intl": {"stance": views["intl"]["stance"] if views["intl"] else "neutral", "summary": summary("intl", "外媒"), "articles": links("intl")},
            "domestic": {"stance": views["domestic"]["stance"] if views["domestic"] else "neutral", "summary": summary("domestic", "國內"), "articles": links("domestic")},
            "social": {"sentimentTemp": social_temp, "riskNote": summary("social", "社群"), "articles": links("social")},
        },
        "narrativeGap": {
            "diagnosis": an.get("diagnosis") or auto_diag,
            "blindSpot": an.get("blindSpot", ""),
            "strategicImplication": an.get("strategicImplication", ""),
        },
        "playbook": {"triggers": an.get("triggers", []), "actions": an.get("actions", [])},
    }


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--sources", default="config/sources.json")
    args = ap.parse_args()
    root = Path(args.root)

    cfg = load_json(root / args.sources, {})
    taxonomy = load_json(root / "config/taxonomy.json", None)
    analysis = load_json(root / "config/analysis.json", {})
    keywords = load_json(root / "data/keywords.json", [])
    archive = load_json(root / "data/archive.json", {"articles": []})
    if taxonomy is None:
        sys.exit("缺少 config/taxonomy.json")

    now = datetime.now(TPE)
    ref = now.strftime("%Y-%m-%d")
    since = (now - timedelta(days=cfg.get("lookbackDays", 3))).strftime("%Y-%m-%d")
    keep_since = (now - timedelta(days=ARCHIVE_DAYS)).strftime("%Y-%m-%d")

    sources = [s for s in cfg.get("feeds", []) if s.get("enabled", True)]
    if cfg.get("googleNews", {}).get("enabled", True):
        sources += google_news_sources(keywords, cfg.get("googleNews", {}))
    print(f"抓取 {len(sources)} 個來源…")
    raw, status = collect(sources, since)

    clf = Classifier(taxonomy)
    kw_matchers = [(kw, make_matcher([kw["name"], *kw.get("aliases", [])])) for kw in keywords if kw.get("active", True)]

    by_url = {a["urlKey"]: a for a in archive.get("articles", []) if a.get("date", "") >= keep_since}
    by_title = {norm_title(a["title"]): k for k, a in by_url.items()}
    added = 0
    for it in raw:
        key = canonical_url(it["url"])
        tkey = norm_title(it["title"])
        if key in by_url or (tkey and tkey in by_title):
            continue
        text = f"{it['title']} {it['summary']}".lower()
        matched_kw = [kw for kw, m in kw_matchers if m(text)]
        sector = clf.sector(text) or (matched_kw[0]["sector"] if matched_kw else None) or it.get("sectorHint")
        if not sector and cfg.get("dropUnclassified", True):
            continue  # 一般新聞來源中與 15 大產業無關者略過，降低雜訊
        stance = clf.stance(text)
        art = {
            "id": "ART-" + hashlib.sha1(key.encode()).hexdigest()[:10],
            "urlKey": key, "title": it["title"], "url": it["url"], "source": it["source"],
            "region": clf.region(it["source"], it["region"]), "sector": sector or "未分類",
            "date": it["date"], "riskLevel": clf.risk(text, stance), "stance": stance,
            "summary": it["summary"] or it["title"], "firstSeen": now.isoformat(timespec="seconds"),
        }
        by_url[key] = art
        if tkey:
            by_title[tkey] = key
        added += 1

    articles = sorted(by_url.values(), key=lambda a: (a["date"], a["firstSeen"]), reverse=True)
    save_json(root / "data/archive.json", {"updatedAt": now.isoformat(timespec="seconds"), "articles": articles}, pretty=False)

    defaults = {"heatScale": cfg.get("heatScale", 6), "heatThreshold": cfg.get("heatThreshold", 70), "impact": 60}
    topics = [build_topic(kw, i + 1, articles, ref, analysis, defaults) for i, (kw, _) in enumerate(kw_matchers)]

    window = (now - timedelta(days=cfg.get("publishDays", 7))).strftime("%Y-%m-%d")
    published = [{k: v for k, v in a.items() if k not in ("urlKey", "firstSeen")} for a in articles if a["date"] >= window]
    ok = sum(1 for s in status if s["ok"])
    out = {
        "meta": {
            "lastSync": now.isoformat(timespec="seconds"),
            "sourceNote": f"自動抓取 {ok}/{len(status)} 個來源成功；本次新增 {added} 則。立場與風險為規則式初判，請以原文為準。",
            "sourceStatus": status,
        },
        "events": topics,
        "articles": published,
    }
    save_json(root / "data/intel_latest.json", out)
    print(f"完成：新增 {added} 則，發布 {len(published)} 則、{len(topics)} 個議題；來源成功 {ok}/{len(status)}")
    if ok == 0 and status:
        sys.exit("所有來源皆抓取失敗")


if __name__ == "__main__":
    main()
