"""
摘要補全模組

- finalize_summary：清除來源附加的截斷符號（…、[…]、Continue reading 等），
  只保留完整句子，永不在結尾補「…」。
- lead_from_html：從 RSS 全文（content:encoded）或原文頁面擷取導言段落。
- enrich_articles：對缺摘要或摘要不完整的報導：
    1) 將 Google News 轉址連結解碼為原始報導網址
    2) 讀取原文頁面的 og:description／description，若不完整則改用導言段落
  依「高風險優先、最新優先」排序，每次執行設數量與時間上限，未完成者下次續補。
"""
from __future__ import annotations

import html as htmllib
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from selectolax.lexbor import LexborHTMLParser

try:
    from googlenewsdecoder.decoder import GoogleDecoder
except Exception:  # 套件缺失時仍可運作（僅略過 Google News 解碼）
    GoogleDecoder = None

PAGE_UA = "Mozilla/5.0 (compatible; IndustryIntelBot/2.0; +https://github.com) AppleWebKit/537.36 (KHTML, like Gecko)"
MAX_LEN = 320          # 摘要建議長度（以完整句子為界）
HARD_MAX = 600         # 單一句子過長時的上限
SENT_END = "。！？!?.」』”）)"
# 句末：中文句號／問號／驚嘆號；英文句點須後接空白或結尾，且非 U.S.、No. 等縮寫或小數點
_SENT_RE = re.compile(r"(?:[。！？!?]|(?<![A-Z])(?<!\b[A-Za-z]{2})(?<!\d)\.(?=\s|$))[」』”’\"）)]*")

TRAIL_PATTERNS = [
    r"\s*\[(?:…|\.\.\.|&#8230;|&hellip;)\]\s*$",
    r"\s*(?:…|\.\.\.|⋯)+\s*$",
    r"\s*(?:Continue reading|Read more|Read the full story|More)\s*(?:»|›|→|\.\.\.)?\s*$",
    r"\s*(?:閱讀全文|閱讀更多|繼續閱讀|看更多|更多內容|全文)\s*(?:»|›|→|>)?\s*$",
    r"\s*The post .{0,200} appeared first on .{0,120}\.?\s*$",
    r"\s*The post .{0,200}?\s+first appeared on\s+.{0,120}\.?\s*$",
    r"\s*This article (?:was )?originally appeared on .{0,200}$",
]
BOILERPLATE = re.compile(
    r"^(?:延伸閱讀|相關新聞|更多新聞|責任編輯|編輯|記者|圖片來源|圖／|圖:|圖：|資料來源|首圖來源|文章來源|"
    r"©|Copyright|All rights reserved|Sign up|Subscribe|Advertisement|Photo|Image|Getty|Reuters/|"
    r"本文由|加入|追蹤|點我|按讚|分享|訂閱|免責聲明)", re.I)
TRUNC_HINT = re.compile(r"(?:…|\.\.\.|\[…\]|\[\.\.\.\]|&#8230;|&hellip;|⋯)\s*$")


def clean(s: str) -> str:
    s = htmllib.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def _cut_to_sentence(text: str, limit: int) -> str:
    """在 limit 以內最後一個完整句子結尾處截斷；找不到時回傳空字串。"""
    window = text[:limit]
    ends = [m.end() for m in _SENT_RE.finditer(window)]
    return window[: ends[-1]].strip() if ends else ""


def _is_complete(text: str) -> bool:
    return bool(text) and any(m.end() == len(text.rstrip()) for m in _SENT_RE.finditer(text.rstrip()))


def finalize_summary(raw: str, title: str = "") -> tuple[str, bool]:
    """回傳 (摘要, 是否完整)。摘要一律以完整句子結尾，不含截斷符號。"""
    text = clean(raw)
    if not text:
        return "", False
    truncated = bool(TRUNC_HINT.search(text))
    for _ in range(3):
        before = text
        for pat in TRAIL_PATTERNS:
            text = re.sub(pat, "", text, flags=re.I | re.S)
        if text == before:
            break
    text = text.strip(" -—–|｜")
    if not text or text.lower() == clean(title).lower() or len(text) < 12:
        return "", False

    if len(text) > MAX_LEN:
        cut = _cut_to_sentence(text, MAX_LEN) or _cut_to_sentence(text, HARD_MAX)
        if cut and len(cut) >= 20:
            return cut, True
        # 無句末標點：保留到最後一個子句標點，視為不完整（下次嘗試補全）
        window = text[:HARD_MAX]
        idx = max(window.rfind(c) for c in "，；,;")
        return (window[:idx].rstrip() if idx > 40 else window), False

    if truncated or not _is_complete(text):
        # 來源已截斷：保留到最後一個完整句子，標記為不完整（之後讀原文補全）
        cut = _cut_to_sentence(text, len(text))
        if cut and len(cut) >= max(20, len(text) * 0.35):
            return cut, not truncated
        if truncated:
            # 無完整句子：退到最後一個子句標點，避免以「202」這類半截字詞結尾
            idx = max(text.rfind(c) for c in "，、；：,;:")
            if idx >= 15:
                return text[:idx].rstrip(), False
        return text, not truncated and len(text) >= 40
    return text, True


def lead_from_html(html_or_tree, title: str = "") -> str:
    """擷取導言段落（略過頁首、頁尾、側欄與版權說明），以段落為單位累積。"""
    tree = html_or_tree if isinstance(html_or_tree, LexborHTMLParser) else LexborHTMLParser(html_or_tree or "")
    for sel in ("script", "style", "noscript", "nav", "footer", "aside", "header", "form", "figcaption"):
        for n in tree.css(sel):
            n.decompose()
    scope = tree.css_first("article") or tree.css_first("[itemprop=articleBody]") or tree.css_first("main") or tree.body or tree.root
    if scope is None:
        return ""
    paras, total = [], 0
    for p in scope.css("p"):
        t = clean(p.text(separator=" "))
        if len(t) < 25 or BOILERPLATE.match(t) or t == clean(title):
            continue
        paras.append(t)
        total += len(t)
        if total >= 140 or len(paras) >= 3:
            break
    if not paras and scope is not None:  # 無 <p> 時（部分 RSS 全文以 <br> 分段）
        txt = clean(scope.text(separator="\n"))
        return txt
    return " ".join(paras)


# ----------------------------------------------------------------------------
# 原文頁面
# ----------------------------------------------------------------------------
_page = requests.Session()
_page.headers.update({"User-Agent": PAGE_UA, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                      "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})


def _decode(resp: requests.Response) -> str:
    raw = resp.content[:600_000]
    enc = None
    ctype = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        enc = m.group(1)
    if not enc:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4000], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    if not enc:
        enc = resp.apparent_encoding or "utf-8"
    enc = {"big5": "cp950", "gb2312": "gb18030", "gbk": "gb18030"}.get(enc.lower(), enc)
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _related(desc: str, title: str) -> bool:
    """排除整站共用的制式描述：描述與標題至少共享 2 個中文雙字詞或英文單字。"""
    d, t = desc.lower(), title.lower()
    words = {w for w in re.findall(r"[a-z0-9]{3,}", t)}
    if sum(1 for w in words if w in d) >= 2:
        return True
    cjk = re.sub(r"[^\u4e00-\u9fff]", "", t)
    grams = {cjk[i:i + 2] for i in range(len(cjk) - 1)}
    return sum(1 for g in grams if g in d) >= 2


def summary_from_page(url: str, title: str, timeout=12) -> tuple[str, bool, str | None]:
    """回傳 (摘要, 是否完整, 最終網址)。"""
    r = _page.get(url, timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    if "html" not in r.headers.get("content-type", "html"):
        return "", False, r.url
    tree = LexborHTMLParser(_decode(r))
    meta = ""
    for sel in ('meta[property="og:description"]', 'meta[name="description"]', 'meta[name="twitter:description"]',
                'meta[property="twitter:description"]'):
        n = tree.css_first(sel)
        if n and n.attributes.get("content"):
            meta = clean(n.attributes["content"])
            if meta:
                break
    m_text, m_ok = finalize_summary(meta, title) if meta and _related(meta, title) else ("", False)
    if m_ok and len(m_text) >= 50:
        return m_text, True, r.url
    lead = lead_from_html(tree, title)
    l_text, l_ok = finalize_summary(lead, title)
    if l_text and (len(l_text) > len(m_text) or not m_ok):
        return l_text, l_ok, r.url
    return m_text, m_ok, r.url


# ----------------------------------------------------------------------------
# 批次補全
# ----------------------------------------------------------------------------
RISK_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def canonical_gn_safe(url: str) -> str:
    """去除追蹤參數、協定與 www，用於判斷不同來源是否為同一篇報導。"""
    from urllib.parse import parse_qsl, urlencode, urlsplit
    try:
        p = urlsplit((url or "").strip())
        q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(("utm_", "fbclid", "gclid", "ocid"))]
        host = p.netloc.lower().removeprefix("www.").removeprefix("m.")
        return f"{host}{p.path.rstrip('/')}?{urlencode(q)}" if q else f"{host}{p.path.rstrip('/')}"
    except Exception:
        return url or ""


def is_gn(url: str) -> bool:
    return "news.google.com/" in (url or "")


def _decode_gn_batch(urls, interval):
    if GoogleDecoder is None:
        return [{"status": False, "message": "googlenewsdecoder 未安裝"}] * len(urls)
    with GoogleDecoder(timeout=12, user_agent=PAGE_UA) as dec:
        return dec.decode_google_news_urls(urls, interval=interval)


def enrich_articles(articles, window_start: str, cfg: dict, log=print, candidates=None) -> dict:
    """就地更新 articles（summary、sumOk、url、gnUrl、enrich）。回傳統計。
    candidates：指定要補抓的報導（例如十大要聞候選）；未指定時依高風險、最新排序。"""
    max_n = int(cfg.get("maxPerRun", 300))
    max_tries = int(cfg.get("maxTries", 3))
    budget = float(cfg.get("timeBudgetSec", 480))
    workers = int(cfg.get("workers", 6))
    gn_batch = int(cfg.get("gnBatch", 20))
    gn_interval = float(cfg.get("gnInterval", 0.3))
    t_end = time.time() + budget
    stats = {"candidates": 0, "gnDecoded": 0, "gnFailed": 0, "filled": 0, "failed": 0, "stoppedGN": False}

    pool = articles if candidates is None else candidates
    cand = [a for a in pool
            if a.get("date", "") >= window_start and not a.get("sumOk")
            and (a.get("enrich") or {}).get("tries", 0) < max_tries]
    if candidates is None:
        cand.sort(key=lambda a: (RISK_RANK.get(a.get("riskLevel"), 0), a.get("date", "")), reverse=True)
    cand = cand[:max_n]
    stats["candidates"] = len(cand)
    if not cand:
        return stats

    # 1) Google News 轉址解碼（批次；連續失敗即停止，避免被封鎖）
    gn_items = [a for a in cand if is_gn(a["url"]) and not a.get("gnUrl")]
    attempted = []
    for i in range(0, len(gn_items), gn_batch):
        if time.time() > t_end - 60:
            break
        batch = gn_items[i:i + gn_batch]
        attempted.extend(batch)
        try:
            res = _decode_gn_batch([a["url"] for a in batch], gn_interval)
        except Exception as e:  # 網路錯誤
            res = [{"status": False, "message": str(e)}] * len(batch)
        ok_n = 0
        for a, r in zip(batch, res):
            if r.get("status") or r.get("success"):
                a["gnUrl"], a["url"] = a["url"], r["decoded_url"]
                ok_n += 1
            else:
                a.setdefault("enrich", {})["gnError"] = str(r.get("message", ""))[:120]
        stats["gnDecoded"] += ok_n
        stats["gnFailed"] += len(batch) - ok_n
        if ok_n == 0 and i >= gn_batch:  # 連續兩批全數失敗：判定被限流，本次停止
            stats["stoppedGN"] = True
            log("  ! Google News 解碼連續失敗，本次暫停，下次續補")
            break

    # 2) 讀取原文頁面
    targets = [a for a in cand if not is_gn(a["url"])]

    def work(a):
        if time.time() > t_end:
            return a, None
        try:
            return a, summary_from_page(a["url"], a["title"])
        except Exception as e:
            return a, e

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for a, res in ex.map(work, targets):
            if res is None:
                continue
            info = a.setdefault("enrich", {})
            info["tries"] = info.get("tries", 0) + 1
            if isinstance(res, Exception):
                info["error"] = str(res)[:120]
                stats["failed"] += 1
                continue
            text, ok, final_url = res
            if final_url and not is_gn(final_url):
                a["url"] = final_url
            if text and (ok or len(text) > len(a.get("summary", ""))):
                a["summary"], a["sumOk"] = text, ok
                stats["filled"] += 1
            else:
                stats["failed"] += 1
    # 已嘗試但未能解碼的 Google News 計一次嘗試（限流而未嘗試者不計）
    for a in attempted:
        if is_gn(a["url"]) and not stats["stoppedGN"]:
            info = a.setdefault("enrich", {})
            info["tries"] = info.get("tries", 0) + 1
    return stats
