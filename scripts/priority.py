"""
重要性與急迫性評分、十大要聞選取

分數（約 0–100）＝風險等級 ＋ 來源可信度 ＋ 官方公告 ＋ 時效 ＋ 報導廣度 ＋ 相關議題影響
- 只取近 48 小時（不足 10 則時放寬至 72 小時）、非社群自媒體、同一事件只取一則
- 十大要聞必附摘要：以同一事件中最完整的摘要為準（A 級來源優先）
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime

RISK_PTS = {"critical": 40, "high": 28, "medium": 12, "low": 4}
RISK_TXT = {"critical": "高風險", "high": "警戒"}
TIER_PTS = {"A": 15, "B": 8, "C": 0}
TIER_RANK = {"A": 0, "B": 1, "C": 2}
KEY_ISSUES = {"export_control", "tariff", "geopolitics", "supply_chain", "cyber", "regulation"}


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
        n = a.get("storySize", 1) or 1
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
        rep = max(members, key=lambda x: (x.get("priority", 0), -TIER_RANK.get(x.get("tier"), 1)))
        ranked.append((rep, members))
    ranked.sort(key=lambda rm: -rm[0].get("priority", 0))
    return ranked


def best_summary(members):
    """同一事件中最完整的摘要：完整優先，其次 A/B 級、較長者。"""
    pool = [m for m in members if m.get("summary")]
    if not pool:
        return None
    return max(pool, key=lambda m: (bool(m.get("sumOk")), -TIER_RANK.get(m.get("tier"), 1), len(m["summary"])))


def enrich_candidates(articles, now, n_stories=40, window_h=48):
    """排名前 n 個事件中、尚無完整摘要者：回傳要補抓摘要的報導（優先非轉址、A/B 級）。"""
    out = []
    for rep, members in _stories(articles, now, window_h)[:n_stories]:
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


def select_top(articles, now, n=10, window_h=48, kw_info=None, max_per_topic=2):
    kw_info = kw_info or {}
    picks = []
    for wh in (window_h, window_h * 1.5):
        picks, per_topic, by_topic = [], defaultdict(int), {}
        for rep, members in _stories(articles, now, wh):
            best = best_summary(members)
            if not best:
                continue  # 十大要聞必附摘要
            if all(m.get("tier") == "C" for m in members):
                continue  # 僅有轉載／聚合來源的事件不列入十大要聞
            key = _topic_key(rep, kw_info)
            if per_topic[key] >= max_per_topic:
                # 同主題已達上限：列為該主題首則的「相關報導」，讓十大要聞涵蓋不同議題
                head = by_topic.get(key)
                if head is not None and len(head["related"]) < 5:
                    head["related"].append({"id": rep["id"], "title": rep["title"], "source": rep["source"], "url": rep["url"]})
                continue
            others = sorted({m["source"] for m in members if m["id"] != rep["id"]})
            item = {
                "id": rep["id"], "score": rep["priority"], "reasons": rep.get("_reasons", []),
                "summary": best["summary"], "summaryComplete": bool(best.get("sumOk")),
                "summarySource": best["source"] if best["id"] != rep["id"] else "",
                "storySize": len(members), "otherSources": others[:8], "related": [],
            }
            per_topic[key] += 1
            by_topic.setdefault(key, item)
            picks.append(item)
            if len(picks) == n:
                break
        if len(picks) == n:
            break
    return picks
