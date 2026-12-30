"""
重要性與急迫性評分、十大要聞選取

分數（約 0–100）＝風險等級 ＋ 來源可信度 ＋ 官方公告 ＋ 時效 ＋ 報導廣度 ＋ 相關議題影響
- 只取近 48 小時（不足 10 則時放寬至 72 小時）、非社群自媒體、同一事件只取一則
- 十大要聞必附摘要：以同一事件中最完整的摘要為準（A 級來源優先）
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime

RISK_PTS = {"critical": 40, "high": 28, "medium": 12, "low": 4}
RISK_TXT = {"critical": "高風險", "high": "警戒"}
TIER_PTS = {"A": 15, "B": 8, "C": 0}
TIER_RANK = {"A": 0, "B": 1, "C": 2}
KEY_ISSUES = {"export_control", "tariff", "geopolitics", "supply_chain", "cyber", "regulation"}

# 台灣關聯：提及台灣、兩岸或主要台廠／台灣重點出口產業之企業
TW_RE = re.compile(
    r"台灣|臺灣|台廠|台股|台商|兩岸|台海|台積|聯發科|鴻海|日月光|廣達|緯創|台達電|聯電|力積電|南亞科|華邦|旺宏|環球晶|和碩|仁寶|英業達|"
    r"華碩|宏碁|大立光|台塑|中鋼|長榮|陽明|萬海|華航|中華電|台灣大|遠傳|國泰金|富邦|鴻華|欣興|南電|景碩|世芯|創意電子|信驊|智邦|奇鋐|雙鴻|"
    r"行政院|立法院|經濟部|國貿署|國發會|金管會|國科會|數發部|數位發展部|主計總處|央行|中央銀行|財政部|勞動部|環境部|農業部|陸委會|經貿辦|"
    r"中經院|台經院|工研院|資策會|賴清德|卓榮泰|新台幣|"
    r"\b(Taiwan(?:ese)?|TSMC|MediaTek|Foxconn|Hon Hai|UMC|ASE Technology|Quanta|Wistron|Delta Electronics|Pegatron|Compal|Inventec|ASUS|Acer|"
    r"Nanya|Powerchip|PSMC|Winbond|Macronix|GlobalWafers|Largan|Formosa Plastics|China Steel|Evergreen|Yang Ming|Wan Hai|Unimicron|Alchip|Accton|Wiwynn)\b",
    re.I)


def tw_related(members) -> bool:
    """事件是否與台灣相關：官方公告，或內容提及台灣、台廠、我國政府機關或研究機構
    （僅「台灣媒體有報導」不算，避免國外社會新聞因國內轉述而入選）"""
    for m in members:
        if m.get("official"):
            return True
        if TW_RE.search(f"{m.get('title', '')} {m.get('summary', '')}"):
            return True
    return False


_SIG_STOP = {"the", "and", "for", "with", "from", "that", "this", "into", "over", "after", "amid", "says", "said", "new",
             "will", "its", "has", "have", "are", "was", "not", "but", "how", "why", "what", "more", "than", "news",
             "ai", "us", "u.s.", "2026", "2027", "2025"}
_SIG_RE = re.compile(r"[A-Za-z][A-Za-z0-9.\-]{2,}|\d+(?:\.\d+)?(?:萬|億|%|兆)")


def signature(a) -> set:
    """事件特徵詞：英文專有名詞與帶單位數字（如 MyData、45萬），用於辨識標題寫法不同的同一事件"""
    text = f"{a.get('title', '')} {a.get('_zh', '')}"
    return {t.lower().rstrip(".") for t in _SIG_RE.findall(text)} - _SIG_STOP


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _bigrams(title: str) -> set:
    cjk = re.sub(r"[^\u4e00-\u9fff]", "", title or "")
    return {cjk[i:i + 2] for i in range(len(cjk) - 1)}


class SameEvent:
    """判斷是否與已選事件相同（標題寫法不同的同一事件）：
    共用 2 個以上罕見特徵詞（候選中出現少於 25 次），或共用 1 個且中文標題雙字詞重疊 ≥ 20%"""
    def __init__(self, reps):
        from collections import Counter
        self.df = Counter(t for r in reps for t in signature(r))
        self.picked = []

    def _sig(self, rep):
        return {t for t in signature(rep) if self.df[t] < 25}, _bigrams(rep.get("title", "") + rep.get("_zh", ""))

    def match(self, rep):
        sig, bg = self._sig(rep)
        for i, (p, pbg) in enumerate(self.picked):
            shared = len(sig & p)
            if shared >= 2:
                return i
            if shared == 1 and bg and pbg and len(bg & pbg) / min(len(bg), len(pbg)) >= 0.2:
                return i
        return None

    def add(self, rep):
        self.picked.append(self._sig(rep))


def credible(members):
    """A／B 級成員（未登錄來源與聚合轉載為 C 級，不可單獨支撐要聞）"""
    return [m for m in members if m.get("tier") in ("A", "B")]


def _age_hours(a, now):
    t = a.get("_t")
    if t is None:
        try:
            t = datetime.fromisoformat(a["ts"]) if a.get("ts") else datetime.fromisoformat(a["date"] + "T12:00:00+08:00")
        except (ValueError, KeyError):
            return 999
    return max(0.0, (now - t).total_seconds() / 3600)


def score_articles(articles, now, kw_info, issue_labels):
    """就地寫入 priority（分數）與 _reasons。kw_info：{kw_id: (name, impact)}"""
    for a in articles:
        reasons = []
        s = RISK_PTS.get(a.get("riskLevel"), 8)
        if a.get("riskLevel") in RISK_TXT:
            reasons.append(RISK_TXT[a["riskLevel"]])
        tier = a.get("tier", "B")
        s += TIER_PTS.get(tier, 8)
        if a.get("official"):
            s += 12
            reasons.append("官方公告")
        elif tier == "A":
            reasons.append("權威來源")
        age = _age_hours(a, now)
        a["_age"] = age
        s += 20 * math.exp(-age / 18)
        if age <= 6:
            reasons.append(f"{max(1, round(age))} 小時內")
        elif age <= 24:
            reasons.append("24 小時內")
        n = a.get("storyAB", 0) or 0  # 只計 A／B 級不同來源，轉載不計
        if n > 1:
            s += min(12, 4 * math.log2(n))
            reasons.append(f"{n} 家媒體報導")
        kws = [kw_info[k] for k in a.get("kw", []) if k in kw_info]
        if kws:
            name, impact = max(kws, key=lambda x: x[1])
            s += min(12, impact * 0.12)
            reasons.append(f"議題：{name}")
        elif set(a.get("issues", [])) & KEY_ISSUES:
            s += 5
        iss = [issue_labels[i] for i in a.get("issues", []) if i in issue_labels][:1]
        reasons.extend(iss)
        if a.get("region") == "social":
            s -= 15
        a["priority"] = round(s, 1)
        a["_reasons"] = reasons


def _stories(articles, now, window_h):
    groups = defaultdict(list)
    for a in articles:
        if a.get("dupOf") or a.get("region") == "social" or a.get("_age", 999) > window_h:
            continue
        groups[a.get("storyId") or a["id"]].append(a)
    ranked = []
    for members in groups.values():
        pool = credible(members) or members  # 代表報導優先取 A／B 級來源
        rep = max(pool, key=lambda x: (x.get("priority", 0), -TIER_RANK.get(x.get("tier"), 1)))
        ranked.append((rep, members))
    ranked.sort(key=lambda rm: -rm[0].get("priority", 0))
    return ranked


def best_summary(members):
    """同一事件中最完整的摘要：限 A／B 級來源，完整優先，其次 A 級、較長者。"""
    pool = [m for m in credible(members) if m.get("summary")]
    if not pool:
        return None
    return max(pool, key=lambda m: (bool(m.get("sumOk")), -TIER_RANK.get(m.get("tier"), 1), len(m["summary"])))


def enrich_candidates(articles, now, n_stories=40, window_h=48, sector_per=0, sector_window_h=24, sector_min=50):
    """要補抓摘要的報導（優先非轉址、A/B 級）：
    1) 綜合排名前 n_stories 個事件；2) 各產業當日達門檻的前 sector_per×2 個事件。已有完整摘要者略過。"""
    pool = list(_stories(articles, now, window_h)[:n_stories])
    if sector_per:
        per = defaultdict(int)
        for rep, members in _stories(articles, now, sector_window_h):
            sec = rep.get("sector", "")
            if rep.get("priority", 0) < sector_min or per[sec] >= sector_per * 2:
                continue
            if all(m.get("tier") == "C" for m in members):
                continue
            if not (rep.get("kw") or rep.get("official") or (rep.get("tier") == "A" and rep.get("riskLevel") in ("critical", "high"))):
                continue
            per[sec] += 1
            pool.append((rep, members))
    out, seen = [], set()
    for rep, members in pool:
        if rep["id"] in seen:
            continue
        seen.add(rep["id"])
        best = best_summary(members)
        if best and best.get("sumOk"):
            continue
        cand = sorted(members, key=lambda m: ("news.google.com/" in m["url"], TIER_RANK.get(m.get("tier"), 1), -m.get("priority", 0)))
        out.extend(cand[:2])  # 每個事件最多試 2 篇
    return out


def _topic_key(a, kw_info):
    """以影響最高的追蹤議題（或議題類型＋產業）作為主題，用於控制十大要聞的多樣性。"""
    kws = [k for k in a.get("kw", []) if k in kw_info]
    if kws:
        return "kw:" + max(kws, key=lambda k: kw_info[k][1])
    return "is:" + ((a.get("issues") or ["general"])[0]) + "|" + a.get("sector", "")


def _item(rep, members, best):
    ab = sorted({m["source"] for m in credible(members) if m["id"] != rep["id"]})
    agg = sum(1 for m in members if m.get("tier") not in ("A", "B"))
    return {
        "id": rep["id"], "score": rep["priority"], "reasons": rep.get("_reasons", []),
        "summary": best["summary"], "summaryComplete": bool(best.get("sumOk")),
        "summarySource": best["source"] if best["id"] != rep["id"] else "",
        "storySize": len(credible(members)) or 1, "otherSources": ab[:8], "aggCount": agg,
        "issue": (rep.get("issues") or ["general"])[0], "sector": rep.get("sector", ""),
    }


def eligible(rep, members, require_tw=True):
    """要聞資格：代表報導須為 A／B 級；十大要聞另須與台灣相關（A 級來源命中追蹤議題者例外）"""
    if rep.get("tier") not in ("A", "B"):
        return False
    if not require_tw:
        return True
    return tw_related(members) or (rep.get("tier") == "A" and bool(rep.get("kw")))  # A 級來源之追蹤議題報導例外


def select_by_sector(articles, now, per=5, window_h=24, min_score=50, kw_info=None, max_per_topic=2):
    """各產業當日（近 window_h 小時）重要新聞：評分達 min_score 者依序取前 per 則，不足不補。
    同一事件只取一則、同一主題最多 max_per_topic 則、僅有轉載來源者不列入，且必附摘要。"""
    kw_info = kw_info or {}
    out = defaultdict(list)
    per_topic = defaultdict(int)
    stories = _stories(articles, now, window_h)
    same = SameEvent([r for r, _ in stories])
    for rep, members in stories:
        sec = rep.get("sector") or "未分類"
        if rep.get("priority", 0) < min_score:
            break  # 已依分數排序，之後皆未達門檻
        if len(out[sec]) >= per or not eligible(rep, members, require_tw=False):
            continue
        # 產業相關性：須命中追蹤議題、為官方公告，或屬 A 級來源之高風險報導（排除地方或社會新聞）
        if not (rep.get("kw") or rep.get("official") or (rep.get("tier") == "A" and rep.get("riskLevel") in ("critical", "high"))):
            continue
        best = best_summary(members)
        if not best:
            continue
        key = (sec, _topic_key(rep, kw_info))
        if per_topic[key] >= max_per_topic or same.match(rep) is not None:
            continue
        per_topic[key] += 1
        same.add(rep)
        out[sec].append(_item(rep, members, best))
    return {k: v for k, v in out.items() if v}


def select_top(articles, now, n=10, window_h=48, kw_info=None, max_per_topic=2):
    kw_info = kw_info or {}
    picks = []
    for wh in (window_h, window_h * 1.5):
        picks, per_topic, by_topic = [], defaultdict(int), {}
        stories = _stories(articles, now, wh)
        same = SameEvent([r for r, _ in stories])
        for rep, members in stories:
            best = best_summary(members)
            if not best:
                continue  # 十大要聞必附摘要
            if not eligible(rep, members):
                continue  # 須為 A／B 級來源且與台灣相關
            dup = same.match(rep)
            if dup is not None:
                # 標題寫法不同但為同一事件：併入已選要聞的「同一事件其他報導」
                head = picks[dup]
                if _CJK.search(rep["title"]) and not _CJK.search(head.get("_title", "")) and best:
                    # 同一事件已選的是外文報導、此則為中文報導：改以中文報導呈現，避免機器翻譯失真
                    keep = {k: head[k] for k in ("score", "related")}
                    others = [x for x in head["otherSources"] if x != rep["source"]] + [head.get("_src")]
                    head.update(_item(rep, members, best), **keep, _src=rep["source"], _title=rep["title"])
                    head["otherSources"] = sorted({x for x in others + head["otherSources"] if x and x != rep["source"]})[:8]
                    head["storySize"] = len(head["otherSources"]) + 1
                elif rep["source"] != head.get("_src") and rep["source"] not in head["otherSources"] and len(head["otherSources"]) < 8:
                    head["otherSources"].append(rep["source"])
                    head["storySize"] += 1
                continue
            key = _topic_key(rep, kw_info)
            if per_topic[key] >= max_per_topic:
                # 同主題已達上限：列為該主題首則的「相關報導」，讓十大要聞涵蓋不同議題
                head = by_topic.get(key)
                if head is not None and len(head["related"]) < 5:
                    head["related"].append({"id": rep["id"], "title": rep["title"], "source": rep["source"], "url": rep["url"]})
                continue
            item = {**_item(rep, members, best), "related": [], "_src": rep["source"], "_title": rep["title"]}
            per_topic[key] += 1
            by_topic.setdefault(key, item)
            picks.append(item)
            same.add(rep)
            if len(picks) == n:
                break
        if len(picks) == n:
            break
    for p in picks:
        p.pop("_src", None)
        p.pop("_title", None)
    return picks
