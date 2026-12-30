"""
要聞在地化：外文要聞翻譯為繁體中文，並產生「對台意涵」

- 翻譯：Google 翻譯公開端點（GitHub Actions 可連線），結果快取於 archive.json 的 tcache，避免重複翻譯；
  失敗時保留原文，不影響其他流程。
- 對台意涵：依議題類型、產業與報導提及的台灣企業，以規則產生一句研判方向（標示為自動研判）。
"""
from __future__ import annotations

import hashlib
import re
import time

import requests

from priority import TW_RE

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
GT_URL = "https://translate.googleapis.com/translate_a/single"


def needs_translation(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    if len(t) < 6:
        return False
    return len(CJK_RE.findall(t)) / len(t) < 0.2


class Translator:
    def __init__(self, cache: dict | None = None, max_calls: int = 120, interval: float = 0.5):
        self.cache = cache if cache is not None else {}
        self.max_calls, self.interval = max_calls, interval
        self.calls = self.fails = 0
        self.disabled = False

    @staticmethod
    def key(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]

    def zh(self, text: str) -> str | None:
        """回傳繁中譯文；不需翻譯、失敗或超出額度時回傳 None"""
        text = (text or "").strip()
        if not needs_translation(text):
            return None
        k = self.key(text)
        if k in self.cache:
            return self.cache[k]["zh"]
        if self.disabled or self.calls >= self.max_calls:
            return None
        self.calls += 1
        out = None
        for wait in (0, 2, 6):  # 遇到流量限制時退避重試
            if wait:
                time.sleep(wait)
            try:
                r = requests.get(GT_URL, params={"client": "gtx", "sl": "auto", "tl": "zh-TW", "dt": "t", "q": text[:1800]},
                                 timeout=12, headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                data = r.json()
                out = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
                break
            except Exception:
                continue
        time.sleep(self.interval)
        if out is None:
            self.fails += 1
            if self.fails >= 8 and self.fails >= self.calls * 0.6:
                self.disabled = True  # 端點無法使用：本次停止嘗試
            return None
        if not out or not CJK_RE.search(out):
            return None
        self.cache[k] = {"zh": out, "used": time.strftime("%Y-%m-%d")}
        return out

    def prune(self, keep_since: str, limit: int = 4000):
        items = sorted(self.cache.items(), key=lambda kv: kv[1].get("used", ""), reverse=True)
        return {k: v for k, v in items[:limit] if v.get("used", "") >= keep_since}


# ---------------------------------------------------------------------------
# 對台意涵（規則研判）
# ---------------------------------------------------------------------------
IMPLICATION = {
    "export_control": "管制範圍若涵蓋台廠產品、設備或客戶，將影響出貨與客戶結構；應確認管制品項、實體清單與生效日，並檢視轉運與合規風險。",
    "tariff": "稅率與適用品項將改變台灣出口品的價格競爭力與訂單流向；應確認生效日與排除條款，評估對台廠出口及轉單效應。",
    "supply_chain": "可能牽動台廠上游料源、產能配置或交期；應盤點關鍵料件替代來源與庫存天數。",
    "energy_cost": "能源或碳成本變動將反映在台廠生產成本與出口碳費；應評估電價、燃料與碳邊境調整的成本傳導。",
    "cyber": "需確認台灣關鍵基礎設施或供應鏈企業是否受同一攻擊手法或漏洞影響，並提醒相關單位修補與通報。",
    "regulation": "新規可能成為台廠進入該市場的合規門檻；應確認適用範圍、過渡期與對台灣業者的申報義務。",
    "geopolitics": "可能升高台海或區域風險溢價，影響投資信心、航運與保險成本；應留意官方表態與市場反應。",
    "technology": "技術路線或標準變化將影響台廠產品規劃與既有優勢；應評估台灣供應鏈的切入位置與研發投入。",
    "market": "需求或價格變化將反映在台廠營收與庫存調整；應追蹤報價、訂單與庫存天數的後續變化。",
    "macro_finance": "利率、匯率與資金流向變化將影響台股、新台幣與出口報價；應留意央行動向與資金流出入。",
    "policy_opportunity": "可能為台廠帶來補助、採購或合作機會；應確認申請資格、時程與台灣業者可參與的項目。",
    "general": "應確認事件與台灣產業的連結程度，必要時納入追蹤議題持續觀察。",
}


ISSUE_LABEL = {
    "export_control": "出口管制", "tariff": "關稅與貿易救濟", "supply_chain": "供應鏈", "energy_cost": "能源與碳成本",
    "cyber": "資安", "regulation": "法規與監管", "geopolitics": "地緣政治", "technology": "技術與標準",
    "market": "市場需求與價格", "macro_finance": "總經與金融", "policy_opportunity": "政策機會", "general": "一般",
}
# 只列企業名稱；台灣、兩岸等泛稱與政府機關、研究機構不列
NOT_COMPANY = {"taiwan", "taiwanese", "台灣", "臺灣", "兩岸", "台海", "台股", "台廠", "台商", "新台幣", "行政院", "立法院", "經濟部",
               "國貿署", "國發會", "金管會", "國科會", "數發部", "數位發展部", "主計總處", "央行", "中央銀行", "財政部", "勞動部",
               "環境部", "農業部", "陸委會", "經貿辦", "中經院", "台經院", "工研院", "資策會", "賴清德", "卓榮泰"}


def implication(item: dict, rep: dict, members: list) -> str:
    """〔議題類型〕＋（提及之台灣企業）＋研判方向。議題類型標於句首，讓讀者知道這句研判依據哪一類規則。"""
    text = " ".join(f"{m.get('title', '')} {m.get('summary', '')}" for m in members[:6])
    names = []
    for m in TW_RE.finditer(text):
        w = m.group(0)
        if w.lower() not in NOT_COMPANY and w not in NOT_COMPANY and w not in names:
            names.append(w)
    issue = item.get("issue") or "general"
    base = IMPLICATION.get(issue, IMPLICATION["general"])
    head = f"〔{ISSUE_LABEL.get(issue, '一般')}〕"
    if names:
        return f"{head}報導提及台灣企業：{'、'.join(names[:4])}。{base}"
    return head + base
