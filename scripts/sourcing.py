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
        # 未登錄來源視同未經查核（C 級）：不計入交叉佐證，也不得進入十大／各產業要聞。
        # 名稱含港陸特徵者歸陸港，其餘依查詢語言地區。
        if re.search(r"香港|港聞|大陸|中國(?!時報|信託|鋼鐵|石油|人壽|評論)|HK\b", name or ""):
            return "china", "C"
        return default_region, "C"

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
        # 佐證家數只計 A／B 級的不同來源；C 級（聚合轉載、未登錄來源）另計，不算獨立報導
        ab = {articles[k]["source"] for k in members if articles[k].get("tier") in ("A", "B")}
        agg = sum(1 for k in members if articles[k].get("tier") not in ("A", "B"))
        for k in members:
            articles[k]["storyId"] = sid
            articles[k]["storySize"] = len(members)
            articles[k]["storyAB"] = len(ab)
            articles[k]["storyAgg"] = agg
    return len(groups)


# ----------------------------------------------------------------------------
# 標題清理：移除網站名稱與欄目尾綴（如「- 日報」「| 國際焦點 | 國際」「- 股市爆料同學會」）
# ----------------------------------------------------------------------------
_SUFFIX_RE = re.compile(r"(?:\s*[|｜]\s*|\s*[-–—]\s+|\s*[-–—](?=[^\s\-–—]{1,16}$)|\s+_\s+)([^|｜\-–—]{1,18})\s*$")
SECTION_WORDS = {
    "新聞", "日報", "國際", "財經", "產業", "科技", "兩岸", "產經", "全球", "上市櫃", "etf", "要聞", "焦點", "即時", "政治",
    "生活", "社會", "證券", "股市", "國際焦點", "全球財經", "財經焦點", "產業熱點", "期貨", "基金", "理財", "房市", "能源",
    "專題", "觀點", "評論", "社論", "論壇", "影音", "頭條", "台股", "美股", "陸股", "港股", "外匯", "總經", "商情", "趨勢",
    "news", "business", "markets", "technology", "tech", "world", "asia", "finance", "economy",
}


def title_suffix(title: str):
    m = _SUFFIX_RE.search(title or "")
    return (m.group(1).strip(), m.start()) if m else (None, None)


def suffix_counts(titles):
    c = defaultdict(int)
    for t in titles:
        for _ in range(3):
            seg, pos = title_suffix(t)
            if not seg:
                break
            c[seg.lower()] += 1
            t = t[:pos]
    return c


def clean_title(title: str, source: str, counts: dict, min_freq: int = 8) -> str:
    """依「來源名稱相符、常見欄目詞、語料中重複出現 ≥ min_freq 次」判定為尾綴並移除（最多 3 層）。"""
    t = (title or "").strip()
    src = (source or "").lower()
    src_core = re.sub(r"[（(].*?[)）]", "", src).strip()
    for _ in range(3):
        seg, pos = title_suffix(t)
        if not seg:
            break
        s = seg.lower()
        head = t[:pos].strip()
        if len(head) < 8:
            break
        is_pipe = t[pos:].lstrip()[:1] in ("|", "｜")
        boiler = (s in SECTION_WORDS or (src_core and (s in src or src_core in s))
                  or counts.get(s, 0) >= min_freq
                  or (is_pipe and len(seg) <= 10))  # 「| 欄目」「| 作者」等短的直線分隔段，多為版位標示
        if not boiler:
            break
        t = head
    # 結尾括號標示來源或欄目，如「[經濟日報]」「【財經】」
    m = re.search(r"\s*[\[【〔]([^\]】〕]{1,12})[\]】〕]\s*$", t)
    if m and len(t[:m.start()].strip()) >= 8:
        seg = m.group(1).strip().lower()
        if seg in SECTION_WORDS or (src_core and (seg in src or src_core in seg)) or counts.get(seg, 0) >= min_freq or "日報" in seg or "新聞" in seg:
            t = t[:m.start()]
    return t.rstrip(" -–—|｜_")
