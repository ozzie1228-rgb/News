"""
議題深化分析（每次更新後處理）

1. 台廠曝險：比對近 3 日報導提及的台灣重點企業（config/tw_companies.json）
2. 事件要素：涉及國家／地區、時程（生效、實施、截止等日期）、官方文件
3. 動態產業影響：以追蹤設定的基準影響值，依官方公告、台廠曝險、高風險占比與佐證可信度調整
4. 市場驗證：台股相關個股前一交易日漲跌（證交所、櫃買中心開放資料）
5. 與上次更新相比的變化
6. 預測驗證：比對 24 小時前的 24H 熱度預估與實際值
7. 已知未來事件行事曆：人工維護（config/calendar.json）＋美國聯邦公報之生效日與意見截止日
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta

import requests

ASCII = re.compile(r"^[\x20-\x7e]+$")

COUNTRIES = [
    ("美國", ["美國", "美方", "白宮", "川普政府", "United States", "U.S.", "US", "Washington", "American"]),
    ("中國大陸", ["中國", "大陸", "陸方", "北京", "中共", "China", "Chinese", "Beijing"]),
    ("日本", ["日本", "日方", "Japan", "Japanese", "Tokyo"]),
    ("韓國", ["韓國", "南韓", "Korea", "Korean", "Seoul"]),
    ("歐盟", ["歐盟", "歐洲執委會", "執委會", "EU", "European Union", "European Commission", "Brussels"]),
    ("德國", ["德國", "Germany", "German"]),
    ("荷蘭", ["荷蘭", "Netherlands", "Dutch"]),
    ("英國", ["英國", "Britain", "British", "UK"]),
    ("印度", ["印度", "India", "Indian"]),
    ("越南", ["越南", "Vietnam", "Vietnamese"]),
    ("泰國", ["泰國", "Thailand", "Thai"]),
    ("馬來西亞", ["馬來西亞", "Malaysia"]),
    ("新加坡", ["新加坡", "Singapore"]),
    ("印尼", ["印尼", "Indonesia"]),
    ("菲律賓", ["菲律賓", "Philippines"]),
    ("墨西哥", ["墨西哥", "Mexico", "Mexican"]),
    ("加拿大", ["加拿大", "Canada", "Canadian"]),
    ("俄羅斯", ["俄羅斯", "俄國", "Russia", "Russian"]),
    ("伊朗", ["伊朗", "Iran", "Iranian"]),
    ("以色列", ["以色列", "Israel"]),
    ("中東", ["中東", "Middle East", "沙烏地", "Saudi"]),
    ("澳洲", ["澳洲", "Australia"]),
]
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
DATE_CTX = re.compile(
    rf"((?:(?:\d{{4}}年)?\d{{1,2}}月\d{{1,2}}日|(?:{MONTHS})\.? \d{{1,2}}(?:, \d{{4}})?)[^。；;，,]{{0,16}}?"
    r"(?:起|生效|實施|上路|截止|到期|開始|effective|takes effect|deadline|expire))", re.I)
MONTH_NUM = {m: i for i, ms in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1) for m in [ms]}


def resolve_date(text: str, now: datetime):
    """把「1月1日」「Jan. 1」等解析為今天以後的日期；已過去者回傳 None"""
    m = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", text)
    if m:
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(rf"({MONTHS})\.? (\d{{1,2}})(?:, (\d{{4}}))?", text, re.I)
        if not m:
            return None
        mo, d, y = MONTH_NUM.get(m.group(1)[:3].lower()), int(m.group(2)), m.group(3)
    try:
        if y:
            dt = datetime(int(y), mo, d, tzinfo=now.tzinfo)
        else:
            dt = datetime(now.year, mo, d, tzinfo=now.tzinfo)
            if dt.date() < now.date():
                dt = datetime(now.year + 1, mo, d, tzinfo=now.tzinfo)
                if (dt - now).days > 200:
                    return None
    except (ValueError, TypeError):
        return None
    if dt.date() < now.date() or (dt - now).days > 400:
        return None
    return dt.strftime("%Y-%m-%d")


def _matcher(terms):
    tests = []
    for t in terms:
        if ASCII.match(t):
            rx = re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])")
            tests.append(rx.search)
        else:
            tests.append(lambda s, t=t: t in s)
    return lambda s: any(f(s) for f in tests)


class Analyzer:
    def __init__(self, companies: list, ref_now: datetime):
        self.companies = [{**c, "_m": _matcher(c.get("match") or [c["name"], *c.get("aliases", [])])} for c in companies]
        self.countries = [(n, _matcher(t)) for n, t in COUNTRIES]
        self.now = ref_now
        self.market = {}

    # ---------- 1. 台廠曝險 ----------
    def exposure(self, arts):
        cnt = Counter()
        for a in arts:
            text = f"{a['title']} {a.get('summary', '')}"
            for c in self.companies:
                if c["_m"](text):
                    cnt[c["code"]] += 1
        by_code = {c["code"]: c for c in self.companies}
        out = []
        for code, n in cnt.most_common(8):
            c = by_code[code]
            item = {"name": c["name"], "code": code, "n": n}
            m = self.market.get(code)
            if m and m["name"][:2] == c["name"][:2]:  # 代號與名稱一致才採用，避免對錯股票
                item["chg"] = m["chg"]
            out.append(item)
        return out

    # ---------- 2. 事件要素 ----------
    def elements(self, arts):
        texts = [f"{a['title']} {a.get('summary', '')}" for a in arts]
        cn = Counter()
        for t in texts:
            for name, m in self.countries:
                if m(t):
                    cn[name] += 1
        dates, seen = [], set()
        for a, t in zip(arts, texts):
            if a.get("tier") not in ("A", "B") and not a.get("official"):
                continue
            for m in DATE_CTX.finditer(t):
                s = m.group(1).strip()
                # 帶入日期前的子句，說明「什麼事」在該日生效或截止
                pre = t[max(0, m.start() - 40):m.start()]
                pre = re.split(r"[。；;！!？?\n]|\s{2,}", pre)[-1].lstrip("，,、：: ")
                ctx = re.sub(r"^[（(][^）)]{0,30}電[）)]", "", (pre + s).strip())
                if "電" in s[:8]:  # 新聞電頭（如「28日電」）不是時程
                    continue
                iso = resolve_date(s, self.now)
                k = iso or re.sub(r"\s+", "", s)[:14]
                if not iso or k in seen:
                    continue
                seen.add(k)
                dates.append({"text": ctx[-70:], "date": iso, "source": a["source"], "url": a["url"], "title": a["title"][:60]})
                if len(dates) >= 4:
                    break
            if len(dates) >= 4:
                break
        official = [{"title": a["title"], "source": a["source"], "url": a["url"], "date": a["date"]} for a in arts if a.get("official")][:3]
        return {"countries": [n for n, k in cn.most_common(5) if k >= 2 or len(arts) < 4], "dates": dates, "official": official}

    # ---------- 3. 動態產業影響 ----------
    @staticmethod
    def dynamic_impact(base, arts, exposure, cred_level):
        adj, why = 0, []
        if any(a.get("official") for a in arts):
            adj += 10; why.append("官方公告 +10")
        n = len(arts) or 1
        tw_share = sum(e["n"] for e in exposure) / n
        if exposure and tw_share >= 0.3:
            adj += 10; why.append("台廠曝險高 +10")
        elif exposure and tw_share >= 0.1:
            adj += 5; why.append("提及台廠 +5")
        crit = sum(1 for a in arts if a.get("riskLevel") == "critical") / n
        if crit >= 0.4:
            adj += 5; why.append("高風險報導占比高 +5")
        if cred_level == "低":
            adj -= 10; why.append("佐證不足 −10")
        return max(0, min(100, base + adj)), why

    # ---------- 4. 市場資料 ----------
    def load_market(self):
        """證交所與櫃買中心收盤行情（開放資料）；失敗不影響其他流程。"""
        ok = []
        try:
            r = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", timeout=20)
            r.raise_for_status()
            for x in r.json():
                self._put(x.get("Code"), x.get("Name"), x.get("ClosingPrice"), x.get("Change"))
            ok.append("TWSE")
        except Exception as e:
            print(f"證交所行情抓取失敗：{e}")
        try:
            r = None
            for _ in range(2):
                try:
                    r = requests.get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", timeout=45)
                    r.raise_for_status()
                    break
                except requests.RequestException:
                    r = None
            if r is None:
                raise RuntimeError("連線逾時")
            for x in r.json():
                self._put(x.get("SecuritiesCompanyCode"), x.get("CompanyName"), x.get("Close"), x.get("Change"))
            ok.append("TPEx")
        except Exception as e:
            print(f"櫃買中心行情抓取失敗：{e}")
        return ok

    def _put(self, code, name, close, change):
        try:
            c, d = float(str(close).replace(",", "")), float(str(change).replace(",", "").replace("+", ""))
        except (TypeError, ValueError):
            return
        prev = c - d
        if code and name and prev > 0:
            self.market[str(code).strip()] = {"name": str(name).strip(), "chg": round(d / prev * 100, 2)}


def market_note(exposure, risk):
    chg = [e["chg"] for e in exposure if "chg" in e]
    if len(chg) < 2:
        return None
    avg = sum(chg) / len(chg)
    if avg <= -2:
        txt = "相關個股前一交易日平均下跌 {:.1f}%，市場已同步反應".format(-avg)
    elif avg >= 2:
        txt = "相關個股前一交易日平均上漲 {:.1f}%，市場解讀偏正面".format(avg)
    else:
        txt = "相關個股前一交易日平均漲跌 {:+.1f}%，市場反應有限".format(avg)
    if risk in ("critical", "high") and avg > -1:
        txt += "；輿情升溫但股價未同步走弱，宜確認是否為媒體放大"
    return {"avg": round(avg, 2), "n": len(chg), "text": txt}


# ---------- 5. 與上次更新相比 ----------
RISK_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}


def snapshot(events, top10, articles_by_id, at):
    return {
        "at": at,
        "top10": [{"id": t["id"], "title": t.get("titleZh") or articles_by_id.get(t["id"], {}).get("title", "")} for t in top10],
        "events": {e["id"]: {"risk": e["riskLevel"], "heat": e["history7d"][-1] if e["history7d"] else 0,
                             "th": e["threshold"], "title": e["title"], "emerging": e.get("emerging", False)} for e in events},
    }


def diff_snapshots(prev, cur):
    if not prev:
        return None
    prev_top = {t["id"] for t in prev.get("top10", [])}
    pe = prev.get("events", {})
    up, down, crossed, new_emg = [], [], [], []
    for k, e in cur["events"].items():
        p = pe.get(k)
        if not p:
            if e.get("emerging"):
                new_emg.append({"id": k, "title": e["title"]})
            continue
        if RISK_RANK[e["risk"]] > RISK_RANK[p["risk"]]:
            up.append({"id": k, "title": e["title"], "from": p["risk"], "to": e["risk"]})
        elif RISK_RANK[e["risk"]] < RISK_RANK[p["risk"]]:
            down.append({"id": k, "title": e["title"], "from": p["risk"], "to": e["risk"]})
        if e["heat"] >= e["th"] > p["heat"]:
            crossed.append({"id": k, "title": e["title"], "heat": e["heat"], "th": e["th"]})
    return {
        "since": prev.get("at"),
        "newTop": [t for t in cur["top10"] if t["id"] not in prev_top],
        "riskUp": up, "riskDown": down, "crossed": crossed, "newEmerging": new_emg,
    }


# ---------- 6. 預測驗證 ----------
def evaluate_forecasts(log, events, now: datetime, keep_days=14):
    """log：[{ev, at, p24, th}]。取 18–30 小時前的預估，與本次實際熱度比較。"""
    cur = {e["id"]: (e["history7d"][-1] if e["history7d"] else 0, e["threshold"]) for e in events}
    evals = []
    for x in log.get("pending", []):
        age = (now - datetime.fromisoformat(x["at"])).total_seconds() / 3600
        if 18 <= age <= 30 and x["ev"] in cur and not x.get("done"):
            actual = cur[x["ev"]][0]
            evals.append({"ev": x["ev"], "at": x["at"], "pred": x["p24"], "actual": actual, "th": x["th"]})
            x["done"] = True
    since = (now - timedelta(days=keep_days)).isoformat()
    hist = [e for e in log.get("evals", []) + evals if e["at"] >= since]
    pending = [x for x in log.get("pending", []) if x["at"] >= (now - timedelta(hours=36)).isoformat() and not x.get("done")]
    pending += [{"ev": e["id"], "at": now.isoformat(timespec="seconds"), "p24": e["forecast72h"][0], "th": e["threshold"]}
                for e in events if e.get("forecast72h")]
    skill = None
    if hist:
        errs = [abs(e["pred"] - e["actual"]) for e in hist]
        pc = [e for e in hist if e["pred"] >= e["th"]]
        ac = [e for e in hist if e["actual"] >= e["th"]]
        hit = [e for e in pc if e["actual"] >= e["th"]]
        skill = {
            "n": len(hist), "days": keep_days, "mae": round(sum(errs) / len(errs), 1),
            "within10": round(sum(1 for x in errs if x <= 10) / len(errs) * 100),
            "crossPrecision": round(len(hit) / len(pc) * 100) if pc else None,
            "crossRecall": round(len(hit) / len(ac) * 100) if ac else None,
        }
    return {"pending": pending, "evals": hist}, skill


# ---------- 7. 行事曆 ----------
def build_calendar(curated, articles, now: datetime, horizon_days=120, events=None):
    today = now.strftime("%Y-%m-%d")
    end = (now + timedelta(days=horizon_days)).strftime("%Y-%m-%d")
    out = [dict(c, origin="curated") for c in curated if today <= c["date"] <= end]
    seen = set()
    for a in articles:
        for key, label in (("effectiveOn", "生效"), ("commentsClose", "意見徵詢截止")):
            d = a.get(key)
            if d and today <= d <= end and (a["url"], key) not in seen:
                seen.add((a["url"], key))
                out.append({"date": d, "title": f"{label}：{a.get('titleZh') or a['title']}", "category": "美國法規",
                            "source": a["source"], "url": a["url"], "origin": "federal_register"})
    for ev in events or []:
        for d in (ev.get("elements") or {}).get("dates", []):
            if today <= d["date"] <= end and (d["url"], d["date"]) not in seen:
                seen.add((d["url"], d["date"]))
                out.append({"date": d["date"], "title": f"{ev['title'].split('：')[0]}｜{d['text']}", "category": "議題時程",
                            "source": d["source"], "url": d["url"], "origin": "news", "eventId": ev["id"]})
    out.sort(key=lambda x: (x["date"], x["title"]))
    return out
