"""
來源判讀與報導歸併

- SourceRegistry：依 config/source_registry.json 判定來源地區（台灣／陸港／國際／社群自媒體）
  與可信度分級（A 官方・通訊社・權威財經／B 主流媒體／C 聚合轉載・投資部落格・新聞稿）
- keyword_matcher：關鍵字比對，支援排除詞（exclude）
- cluster_stories：將多家媒體轉載或報導的同一事件歸併為一個 story
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import urlsplit

ASCII_RE = re.compile(r"[\x20-\x7e]+")
TIER_ORDER = {"A": 0, "B": 1, "C": 2}


def _name_test(term: str):
    t = term.strip().lower()
    if ASCII_RE.fullmatch(term):
        rx = re.compile(r"(^|[^a-z0-9])" + re.escape(t) + r"(?=$|[^a-z0-9])")
        return lambda s: rx.search(s) is not None
    return lambda s: t in s


def domain_of(url: str) -> str:
    try:
        host = urlsplit(url or "").netloc.lower().split("@")[-1].split(":")[0]
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


class SourceRegistry:
    def __init__(self, reg: dict):
        self.weights = reg.get("tierWeights", {"A": 1.0, "B": 0.8, "C": 0.35})
        self.names = [([_name_test(m) for m in r["match"]], r["region"], r["tier"]) for r in reg.get("byName", [])]
        self.domains = [(r["match"], r["region"], r["tier"]) for r in reg.get("byDomain", [])]
        self.suffixes = [(r["match"], r["region"], r["tier"]) for r in reg.get("bySuffix", [])]

    def classify(self, name: str, domain: str, default_region: str) -> tuple[str, str]:
        n = (name or "").lower()
        d = (domain or "").lower()
        for tests, region, tier in self.names:
            if any(t(n) for t in tests):
                return (default_region if region == "keep" else region), tier
        for matches, region, tier in self.domains:
            if any(d == m or d.endswith("." + m) for m in matches):
                return region, tier
        for matches, region, tier in self.suffixes:
            if any(d.endswith(m) for m in matches):
                return region, tier
        # 未登錄：名稱含港陸特徵者歸陸港；其餘依查詢語言地區、B 級
        if re.search(r"香港|港聞|大陸|中國(?!時報|信託|鋼鐵|石油|人壽|評論)|HK\b", name or ""):
            return "china", "B"
        return default_region, "B"

    def weight(self, tier: str) -> float:
        return float(self.weights.get(tier, 0.8))


def keyword_matcher(kw: dict, make_tests):
    inc = make_tests([kw["name"], *kw.get("aliases", [])])
    exc = make_tests(kw.get("exclude", []))
    return lambda s: any(f(s) for f in inc) and not any(f(s) for f in exc)


# ----------------------------------------------------------------------------
# 同一事件歸併（標題字元三元組 Jaccard，限同日或相鄰日）
# ----------------------------------------------------------------------------
_STRIP = re.compile(r"[\W_]+", re.U)
_NOISE = re.compile(r"[【\[［(（〔].{0,12}?[】\]］)）〕]|\s[-|｜]\s[^-|｜]{1,30}$")


def _grams(title: str) -> set:
    t = _NOISE.sub(" ", title or "")
    t = _STRIP.sub("", t.lower())
    if len(t) < 6:
        return set()
    return {t[i:i + 3] for i in range(len(t) - 2)}


def cluster_stories(articles, threshold=0.5, max_df=150):
    """就地寫入 storyId（代表報導 id）與 storySize。代表報導：可信度最高、最早出現者。"""
    grams = [_grams(a["title"]) for a in articles]
    dates = [a.get("date", "") for a in articles]
    index = defaultdict(list)
    for i, g in enumerate(grams):
        for x in g:
            index[x].append(i)
    parent = list(range(len(articles)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def near(d1, d2):
        if d1 == d2:
            return True
        try:
            return abs((datetime.strptime(d1, "%Y-%m-%d") - datetime.strptime(d2, "%Y-%m-%d")).days) <= 1
        except ValueError:
            return False

    for i, g in enumerate(grams):
        if not g:
            continue
        shared = defaultdict(int)
        for x in g:
            post = index[x]
            if len(post) > max_df:
                continue
            for j in post:
                if j > i:
                    shared[j] += 1
        for j, n in shared.items():
            if n < 4:
                continue
            union = len(g) + len(grams[j]) - n
            if union and n / union >= threshold and near(dates[i], dates[j]):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    groups = defaultdict(list)
    for i in range(len(articles)):
        groups[find(i)].append(i)
    for members in groups.values():
        rep = min(members, key=lambda k: (TIER_ORDER.get(articles[k].get("tier"), 1),
                                          articles[k].get("firstSeen", ""), articles[k].get("ts") or "9"))
        sid = articles[rep]["id"]
        for k in members:
            articles[k]["storyId"] = sid
            articles[k]["storySize"] = len(members)
    return len(groups)
