"""
似た過去IPO（アプリの詳細画面。無料は1社、Pro は3社と似た10社の傾向）

- 過去の分は similar_history.json（2015年以降の事業会社。初値は IPOScoop の公開値で、別の株価DBと 1pt 以内で一致したものだけ）。
  上場前に分かっていた値だけを持つ。作り方は ~/USIPOCalendar_research/similar_trial/build_history.py。
- 新しい銘柄の値は SEC の書類から作る（Worker の SEC 中継を使う）。
  ・仮条件：最新の S-1/A・F-1/A の本文から正規表現で読む
  ・時価総額：目論見書の「The Offering」の、offering 後の発行済株式数（全種類）を Haiku で読み、価格を掛ける
    （Nasdaq の発行済株式数は Class A だけのことがある。調達額より小さければ読み違いとして使わない）
  ・業種：SEC の SIC コード／海外企業か：F-1 か所在地
  ・ロックアップ：S-1 分析（s1_analysis_cache.json）の値
- 上場した銘柄は、初値（IPOScoop の直近12か月の表）が取れたら過去の分に足す。
- 似ているかは 9 項目に 1〜10 点を付け、重み付き平均。片方の値が無い項目は 4 点（項目の少ない会社が高く出ないように）。
  2018年以降 1,351 社での検証：似た10社の中央値の外れ 30.8pt（過去全体の中央値なら 33.3pt）、
  初値が公開価格を上回るかの当たり 66%（いつも「上回る」と言うと 64%）。予想ではなく傾向として出す。
- 結果は Worker の /api/admin/similar に送る。変わったものだけ送る。
"""
import asyncio
import gzip
import hashlib
import html
import json
import math
import re
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

HERE = Path(__file__).parent
HISTORY_PATH = HERE / "similar_history.json"   # {"v", "rows": [{id,t,n,d,o,c,r,f:{...}}]}
STATE_PATH = HERE / "similar_state.json"       # SEC の読み取り結果のキャッシュと、送った中身のハッシュ
MODEL = "claude-haiku-5-5"
LISTED_LOOKBACK_DAYS = 400   # 上場済タブ（最近の100件）に出る銘柄はすべて
MAX_NEW_DOCS = 200         # 1回の実行で新しく読む SEC 書類の上限（読んだ書類はキャッシュする。1通1秒前後なので200通で数分）
PUSH_CHUNK = 50
SCOOP_URL = "https://www.iposcoop.com/last-12-months/"
UA = "usaipocalendarapp miguoipomiguo@gmail.com"

SECTORS = [[6798, 6798, "reit"], [100, 999, "agriculture"], [1000, 1499, "mining_energy"], [1500, 1799, "construction"],
           [2000, 2799, "consumer_goods"], [2800, 2829, "chemicals"], [2830, 2836, "biotech_pharma"],
           [2837, 2999, "chemicals"], [3000, 3569, "industrials"], [3570, 3579, "hardware"], [3580, 3659, "industrials"],
           [3660, 3699, "hardware"], [3700, 3799, "transport_equipment"], [3800, 3839, "medtech"],
           [3840, 3851, "medtech"], [3852, 3999, "industrials"], [4000, 4799, "transport"],
           [4800, 4899, "telecom_media"], [4900, 4999, "utilities"], [5000, 5999, "retail_wholesale"],
           [6000, 6199, "banks_finance"], [6200, 6299, "brokers_exchanges"], [6300, 6499, "insurance"],
           [6500, 6553, "real_estate"], [6700, 6799, "holding_shell"], [7000, 7369, "services"],
           [7370, 7379, "software_internet"], [7380, 7999, "services"], [8000, 8099, "health_services"],
           [8100, 8999, "services"]]
US_STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
             "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
             "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "GU", "VI"}

_SPAC = re.compile(r"special purpose acquisition|blank check|\bSPAC\b", re.I)
_SPAC_NAME = re.compile(r"\bAcquisition(?: [IVX]+| \d+)? (Corp|Co\b|Company|Inc|Ltd|Limited)|\bMerger Corp", re.I)
_FUND = re.compile(r"\b(ETF|Fund|Closed-End|Interval)\b", re.I)


# ------------------------------------------------------------
# 点の付け方（研究の trial.py と同じ。地合い・VIX・直前の件数は外した：検証でほぼ差が無く、株価の取得が要るため）
# ------------------------------------------------------------

def clamp(x):
    return max(1, min(10, round(x)))


def s_ratio(a, b):
    """規模：同じなら 10、2 倍で 7、10 倍以上で 1"""
    if not a or not b or a <= 0 or b <= 0:
        return None
    return clamp(10 - 9 * abs(math.log10(a / b)))


def s_diff(a, b, span):
    if a is None or b is None:
        return None
    return clamp(10 - 9 * abs(a - b) / span)


def s_same(a, b, other):
    if a is None or b is None:
        return None
    return 10 if a == b else other


# key, 点の付け方, 重み
ITEMS = [
    ("revision", lambda a, b: s_diff(a, b, 25), 6.0),   # 公開価格が仮条件の中央から何 % 動いたか
    ("mcap", s_ratio, 2.0),                              # 時価総額（公開価格。決まる前は仮条件の中央）
    ("deal", s_ratio, 1.0),                              # 調達額
    ("sector", lambda a, b: s_same(a, b, 1), 2.0),       # 業種（SIC から）
    ("float", lambda a, b: s_diff(a, b, 40), 1.0),       # 公開する株の割合（%）
    ("secondary", lambda a, b: s_diff(a, b, 60), 0.5),   # 既存株主の売出しの割合（%）
    ("lockup", lambda a, b: s_diff(a, b, 180), 0.5),     # ロックアップ日数
    ("exchange", lambda a, b: s_same(a, b, 5), 0.5),     # NYSE / Nasdaq
    ("foreign", lambda a, b: s_same(a, b, 3), 0.5),      # 海外企業か
]
MISSING = 4


def compare(a: dict, b: dict):
    items, tot, wsum = [], 0.0, 0.0
    for key, score, w in ITEMS:
        va, vb = a.get(key), b.get(key)
        s = score(va, vb)
        items.append({"key": key, "this": va, "other": vb, "score": s})
        tot += w * (s if s is not None else MISSING)
        wsum += w
    return tot / wsum, items


def similar_block(feat: dict, as_of: str, history: List[dict], exclude_id=None, k=10, top=3, exclude_ticker=None):
    """as_of より前に上場した会社だけから選ぶ（あとから分かることを使わない）。同じ銘柄（ID が違っても）は外す"""
    cutoff = (date.fromisoformat(as_of) - timedelta(days=4)).isoformat()
    scored = []
    for h in history:
        if h["d"] >= as_of or h["id"] == exclude_id or (exclude_ticker and h["t"] == exclude_ticker and h["d"] >= cutoff):
            continue
        s, items = compare(feat, h["f"])
        scored.append((s, h, items))
    if len(scored) < k:
        return None
    scored.sort(key=lambda x: (-x[0], x[1]["d"]))
    best = scored[:k]
    rets = [h["r"] for _, h, _ in best]
    return {
        "median10": round(statistics.median(rets), 1),
        "up10": sum(x > 0 for x in rets),
        "down10": sum(x < 0 for x in rets),
        "count": k,
        "top": [{"ticker": h["t"], "name": h["n"], "date": h["d"], "offer": h["o"], "first_close": h["c"],
                 "return_pct": round(h["r"], 1), "score": round(s, 1), "items": items}
                for s, h, items in best[:top]],
    }


# ------------------------------------------------------------
# SEC の書類から値を作る
# ------------------------------------------------------------

def sector_of(sic):
    s = int(sic) if str(sic or "").isdigit() else None
    if s is None:
        return None
    for lo, hi, name in SECTORS:
        if lo <= s <= hi:
            return name
    return "other"


def exch(x):
    x = (x or "").lower()
    return "NYSE" if ("new york" in x or "nyse" in x) else "Nasdaq" if "nasdaq" in x else "other" if x else None


def text_of(raw: str) -> str:
    t = re.sub(r"<[^>]+>", " ", raw)
    t = re.sub(r"&nbsp;|&#160;|&#xa0;|&#8203;", " ", t)
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t)


RANGE = re.compile(r"(?:offering\s+price|price\s+per)[^$]{0,160}?(?:between|range\s+of|from)\s+\$\s?(\d{1,4}(?:\.\d{1,2})?)"
                   r"\s+(?:and|to|-)\s+\$\s?(\d{1,4}(?:\.\d{1,2})?)", re.I)
SINGLE = re.compile(r"(?:initial public offering price|offering price)[^.]{0,80}?(?:is|will be)\s+(?:expected to be\s+)?"
                    r"\$\s?(\d{1,4}(?:\.\d{1,2})?)\s+per", re.I)
OUT_RE = re.compile(r"outstanding (?:immediately )?(?:after|upon (?:the )?(?:completion|closing) of|following) (?:this|the) offering", re.I)


def find_range(t: str):
    m = RANGE.search(t)
    if m:
        lo, hi = float(m[1]), float(m[2])
        if 0 < lo <= hi < 10000:
            return lo, hi
    m = SINGLE.search(t)
    if m:
        return float(m[1]), float(m[1])
    return None


def offering_section(t: str):
    """「The Offering」の欄（目次の行は飛ばす）"""
    for m in re.finditer(r"THE OFFERING|The Offering", t):
        win = t[m.start(): m.start() + 9000]
        if OUT_RE.search(win):
            return win
    m = OUT_RE.search(t)
    return t[max(0, m.start() - 3000): m.start() + 6000] if m else None


def _models():
    from pydantic import BaseModel, Field

    class ShareClass(BaseModel):
        name: str = Field(description="株の種類（例 'Class A common stock', 'ordinary shares'）")
        shares_after_offering: int = Field(description="この offering の後に outstanding になる株数。引受会社の追加購入（over-allotment）は含めない数")

    class Offering(BaseModel):
        classes: List[ShareClass] = Field(description="offering 後に outstanding になる株を、種類ごとにすべて（議決権の違う Class B なども含める）")
        is_ads: bool = Field(description="公開されるのが ADS（American Depositary Shares）なら true")
        shares_per_ads: Optional[float] = Field(None, description="ADS のとき 1 ADS が表す株数。ADS でなければ null")
        selling_holder_shares: Optional[int] = Field(None, description="既存株主（selling stockholders / shareholders）が売り出す株数（ADS なら ADS の数）。無ければ 0、書いていなければ null")
        quote: str = Field(description="株数を読んだ本文の一節（200 字以内）")

    return Offering


SYSTEM = ("You read the 'The Offering' summary of a US IPO prospectus. Extract the number of shares of EACH class "
          "that will be outstanding immediately after the offering, assuming NO exercise of the underwriters' option to "
          "purchase additional shares. Include every class (e.g. Class A, Class B, Class C common stock, ordinary shares). "
          "If a figure is only given 'assuming full exercise', prefer the figure without it when stated. "
          "Also report how many of the offered shares are sold by selling stockholders (not by the company). "
          "Report numbers exactly as written in the text. Do not guess numbers that are not in the text.")


async def read_offering(client, section: str):
    Offering = _models()
    resp = await client.messages.parse(model=MODEL, max_tokens=2000, system=SYSTEM,
                                       messages=[{"role": "user", "content": section}], output_format=Offering)
    o = resp.parsed_output
    total = sum(c.shares_after_offering for c in o.classes)
    ratio = o.shares_per_ads if o.is_ads and o.shares_per_ads else 1.0
    return {"total_units": total / ratio if ratio else None, "classes": [c.model_dump() for c in o.classes],
            "is_ads": o.is_ads, "shares_per_ads": o.shares_per_ads,
            "selling": o.selling_holder_shares, "quote": o.quote[:200]}


class Sec:
    """Worker の SEC 中継で書類を読む。結果は state にキャッシュする（同じ書類は二度と読まない）"""

    def __init__(self, httpx_client, worker_url, auth, state, anthropic_client):
        self.c, self.w, self.auth, self.st, self.ai = httpx_client, worker_url, auth, state, anthropic_client
        self.new_docs = 0

    async def submissions(self, cik):
        if self.auth:
            r = await self.c.get(f"{self.w}/api/admin/sec-submissions", params={"cik": cik}, headers=self.auth)
        else:   # 手元での試し（管理用トークンが無い）：SEC から直接
            r = await self.c.get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json", headers={"User-Agent": UA})
            await asyncio.sleep(0.2)
        if r.status_code != 200:
            return None
        return r.json()

    async def doc_text(self, cik, acc, primary):
        if self.new_docs >= MAX_NEW_DOCS:
            return None
        self.new_docs += 1
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{primary}"
        for attempt in range(3):
            if self.auth:
                r = await self.c.get(f"{self.w}/api/admin/sec-fetch", params={"url": url}, headers=self.auth)
            else:
                r = await self.c.get(url, headers={"User-Agent": UA})
            if r.status_code == 200:
                await asyncio.sleep(0.5)
                return text_of(r.text[:3_000_000])[:700_000]
            if r.status_code in (403, 429) and attempt < 2:
                await asyncio.sleep(30 * (attempt + 1))
        return None

    async def range_of(self, cik, rows, before):
        """仮条件：pricing より前の最新の S-1/A・F-1/A（研究と同じく新しい順に最大 6 通）"""
        cands = [r for r in rows if r["form"] in ("S-1/A", "F-1/A", "S-1", "F-1") and (not before or r["filingDate"] <= before)]
        cands.sort(key=lambda r: r["filingDate"], reverse=True)
        cache = self.st.setdefault("ranges", {})
        single = None
        for r in cands[:6]:
            acc = r["accessionNumber"]
            if acc not in cache:
                t = await self.doc_text(cik, acc, r["primaryDocument"])
                if t is None:
                    return None          # 上限に達した。次の実行で続きから
                m = RANGE.search(t)
                if m and 0 < float(m[1]) <= float(m[2]) < 10000:
                    cache[acc] = {"low": float(m[1]), "high": float(m[2])}
                else:
                    m = SINGLE.search(t)
                    cache[acc] = {"low": float(m[1]), "high": float(m[1]), "single": True} if m else {}
            got = cache[acc]
            if got.get("low") and not got.get("single"):
                return got
            if got.get("low") and not single:
                single = got
        return single

    async def offering_of(self, cik, rows, priced, listed_on=None):
        """時価総額のための株数：決まった後は 424B4（無ければ 424B1/424B3）、前は最新の S-1/A・F-1/A"""
        newest = lambda forms: sorted([r for r in rows if r["form"] in forms], key=lambda r: r["filingDate"], reverse=True)
        cands = []
        if priced:
            # 上場時の目論見書＝上場日ごろの最初の 424B4（上場後の売出しなどでも 424B4 が出るので「最新」は使わない）
            since = (date.fromisoformat(listed_on) - timedelta(days=10)).isoformat() if listed_on else ""
            for forms in (("424B4",), ("424B1", "424B3")):
                cands = sorted([r for r in rows if r["form"] in forms and r["filingDate"] >= since], key=lambda r: r["filingDate"])
                if cands:
                    break
        cands = cands or newest(("S-1/A", "F-1/A", "S-1", "F-1"))
        if not cands or not self.ai:
            return None
        r = cands[0]
        acc = r["accessionNumber"]
        cache = self.st.setdefault("offerings", {})
        if acc not in cache:
            t = await self.doc_text(cik, acc, r["primaryDocument"])
            if t is None:
                return None
            sec = offering_section(t)
            if not sec:
                cache[acc] = {"status": "no_section"}
            else:
                try:
                    cache[acc] = {"status": "ok", **(await read_offering(self.ai, sec))}
                except Exception as e:
                    print(f"  ! similar: offering read failed {acc}: {type(e).__name__}: {str(e)[:120]}")
                    return None
        return cache[acc]


def is_operating(ipo: dict) -> bool:
    name, ind = ipo.get("company_name") or "", ipo.get("industry") or ""
    if _SPAC.search(ind) or _SPAC_NAME.search(name):
        return False
    if _FUND.search(name) and not ipo.get("shares_outstanding"):
        return False
    return True


def ipo_date(ipo: dict):
    return ipo.get("actual_date") or ipo.get("expected_date")


async def features_of(ipo: dict, sec: Sec, lockups: dict):
    """上場前に分かる値。足りないものは None（4 点で数える）"""
    cik = ipo.get("cik")
    if not cik or not str(cik).strip("0").isdigit():
        return None
    sub = await sec.submissions(cik)
    if not sub:
        return None
    f = sub.get("filings", {}).get("recent", {})
    rows = [dict(zip(f.keys(), v)) for v in zip(*f.values())] if f else []
    offer = ipo.get("offer_price") or None
    priced = bool(offer)
    p424 = [r["filingDate"] for r in rows if r["form"] in ("424B4", "424B1", "424B3")]
    before = min(p424) if (priced and p424) else None
    rng = await sec.range_of(cik, rows, before)
    if rng is None and ipo.get("proposed_price_low") and ipo.get("proposed_price_high"):
        rng = {"low": float(ipo["proposed_price_low"]), "high": float(ipo["proposed_price_high"])}
    mid = (rng["low"] + rng["high"]) / 2 if rng else None
    price = offer or mid
    off = await sec.offering_of(cik, rows, priced, ipo_date(ipo))
    shares_offered = ipo.get("shares_offered") or None
    deal = shares_offered * price if (shares_offered and price) else None
    total = None
    if off and off.get("status") == "ok":
        shares = sum(c.get("shares_after_offering") or 0 for c in off.get("classes") or [])
        # 1 ADS あたりの株数：一覧の確認済みの値（ads_ratio）を優先し、無ければ目論見書から読んだ値
        ratio = ipo.get("ads_ratio") or (off.get("shares_per_ads") if off.get("is_ads") and off.get("shares_per_ads") else 1)
        total = shares / ratio if (shares and ratio) else None
    mcap = total * price if (total and price) else None
    if mcap and deal and mcap < deal * 1.05:       # 調達額より小さいのは読み違い
        mcap, total = None, None
    if not mcap and ipo.get("shares_outstanding") and price:
        m2 = ipo["shares_outstanding"] / (ipo.get("ads_ratio") or 1) * price   # 株数は普通株、価格は 1 ADS あたり
        mcap = m2 if (not deal or m2 >= deal * 1.05) else None
        total = ipo["shares_outstanding"] / (ipo.get("ads_ratio") or 1) if mcap else None
    sell = off.get("selling") if off and off.get("status") == "ok" else None
    forms = {r["form"] for r in rows}
    state = ((sub.get("addresses") or {}).get("business") or {}).get("stateOrCountry")
    return {
        "revision": round((offer - mid) / mid * 100, 2) if (offer and mid) else None,
        "mcap": round(mcap) if mcap else None,
        "deal": round(deal) if deal else None,
        "sector": sector_of(sub.get("sic")),
        "float": round(shares_offered / total * 100, 2) if (shares_offered and total) else None,
        "secondary": round(sell / shares_offered * 100, 2) if (sell is not None and shares_offered) else None,
        "lockup": lockups.get(ipo.get("id")),
        "exchange": exch(ipo.get("exchange")),
        "foreign": bool(forms & {"F-1", "F-1/A"}) or bool(state and state not in US_STATES),
        "_range": [rng["low"], rng["high"]] if rng else None,
        "_basis": "offer" if offer else "range" if mid else None,
    }


def lockup_days_by_id(cache_path: Path) -> dict:
    """S-1 分析のキャッシュから ipo_id → ロックアップ日数（新しい分析を優先）"""
    out = {}
    if not cache_path.exists():
        return out
    rows = sorted(json.load(open(cache_path)).values(), key=lambda v: v.get("analyzed_at") or "")
    for v in rows:
        d = (v.get("data") or {}).get("lockup_days")
        if not d:
            continue
        for i in {v.get("ipo_id"), *(v.get("pushed_to") or [])} - {None}:
            out[i] = d
    return out


# ------------------------------------------------------------
# 初値（IPOScoop）
# ------------------------------------------------------------

def _money(s):
    s = (s or "").replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def parse_scoop(page: str) -> List[dict]:
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
        cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)]
        if len(cells) < 8:
            continue
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", cells[3])
        if not m:
            continue
        offer, close = _money(cells[5]), _money(cells[6])
        if offer and close:
            out.append({"ticker": cells[1].strip().upper(), "name": cells[0],
                        "date": date(int(m[3]), int(m[1]), int(m[2])).isoformat(), "offer": offer, "close": close})
    return out


def first_day_for(ipo: dict, scoop: List[dict]):
    """同じティッカー・上場日の前後 4 日・公開価格が 1% 以内で一致するものだけ。初日が +1000% 超や -90% 未満は採らない"""
    t, d, offer = (ipo.get("ticker") or "").upper(), ipo_date(ipo), ipo.get("offer_price")
    if not (t and d and offer):
        return None
    d0 = date.fromisoformat(d)
    for r in scoop:
        if r["ticker"] != t or abs((date.fromisoformat(r["date"]) - d0).days) > 4:
            continue
        if abs(r["offer"] - offer) / offer > 0.01:
            continue
        ret = (r["close"] / r["offer"] - 1) * 100
        if -90 <= ret <= 1000:
            return {"date": r["date"], "offer": r["offer"], "close": r["close"], "ret": round(ret, 2)}
    return None


# ------------------------------------------------------------
# 実行
# ------------------------------------------------------------

def _load(p, default):
    try:
        return json.load(open(p))
    except Exception:
        return default


def _hash(x) -> str:
    return hashlib.sha1(json.dumps(x, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


async def run(httpx, worker_url, admin_token, anthropic_key, s1_cache_path, dry_run=False):
    if not worker_url or not HISTORY_PATH.exists():
        print("  similar: skip (no worker url or history)")
        return
    hist = _load(HISTORY_PATH, {"rows": []})
    history = hist["rows"]
    state = _load(STATE_PATH, {})
    auth = {"Authorization": f"Bearer {admin_token}"} if admin_token else None
    ai = None
    if anthropic_key:
        import anthropic
        ai = anthropic.AsyncAnthropic(api_key=anthropic_key, max_retries=3)
    today = datetime.now(timezone.utc).date()
    since = (today - timedelta(days=LISTED_LOOKBACK_DAYS)).isoformat()

    async with httpx.AsyncClient(timeout=60) as client:
        ipos = []
        for path in ("/api/ipos/upcoming", "/api/ipos/listed", "/api/ipos/undated"):
            r = await client.get(worker_url + path)
            if r.status_code == 200:
                ipos += r.json()
        seen, targets = set(), []
        for i in ipos:
            if i.get("id") in seen or not is_operating(i):
                continue
            seen.add(i.get("id"))
            if i.get("status") == "listed" and (ipo_date(i) or "") < since:
                continue
            targets.append(i)

        scoop = []
        try:
            r = await client.get(SCOOP_URL, headers={"User-Agent": UA}, follow_redirects=True)
            if r.status_code == 200:
                scoop = parse_scoop(r.text)
        except Exception as e:
            print(f"  ! similar: IPOScoop {type(e).__name__}")

        sec = Sec(client, worker_url, auth, state, ai)
        lockups = lockup_days_by_id(Path(s1_cache_path))
        feats = state.setdefault("features", {})
        pushed = state.setdefault("pushed", {})
        have = {h["id"] for h in history}
        items, added = [], 0
        for ipo in targets:
            iid = ipo["id"]
            try:
                f = await features_of(ipo, sec, lockups)
            except Exception as e:
                print(f"  ! similar {ipo.get('ticker')}: {type(e).__name__}: {str(e)[:150]}")
                continue
            if not f:
                continue
            if not f.get("_basis"):
                continue   # 価格（公開価格・仮条件）がまだ分からない：規模で比べられないので出さない
            feats[iid] = {"at": today.isoformat(), "f": f}
            fd = first_day_for(ipo, scoop) if ipo.get("status") == "listed" else None
            # 過去の分に足す（上場前の値と、事実の初値だけ）
            dup = fd and any(h["t"] == ipo["ticker"] and abs((date.fromisoformat(h["d"]) - date.fromisoformat(fd["date"])).days) <= 4
                             for h in history[-400:])
            if fd and iid not in have and not dup and f.get("_basis") == "offer":
                history.append({"id": iid, "t": ipo["ticker"], "n": ipo.get("company_name"), "d": fd["date"],
                                "o": fd["offer"], "c": fd["close"], "r": fd["ret"],
                                "f": {k: v for k, v in f.items() if not k.startswith("_")}, "src": "scraper"})
                have.add(iid)
                added += 1
            as_of = (fd or {}).get("date") or ipo_date(ipo) or today.isoformat()
            b = similar_block(f, as_of, history, exclude_id=iid, exclude_ticker=ipo.get("ticker"))
            if not b:
                continue
            data = {"v": 1, "basis": f["_basis"], "range": f["_range"],
                    "this": {k: v for k, v in f.items() if not k.startswith("_")}, **b}
            if fd:
                data["actual"] = {"first_close": fd["close"], "return_pct": fd["ret"]}
            h = _hash(data)
            if pushed.get(iid) != h:
                items.append({"ipo_id": iid, "data": data, "computed_at": datetime.now(timezone.utc).isoformat(), "_h": h})

        print(f"  similar: targets {len(targets)}, SEC docs read {sec.new_docs}, to push {len(items)}, history +{added}")
        if dry_run:
            for it in items[:5]:
                d = it["data"]
                print(f"    {it['ipo_id']}: median {d['median10']:+.1f}% (up {d['up10']}/down {d['down10']}) "
                      f"top {[t['ticker'] for t in d['top']]} basis={d['basis']}")
        else:
            for i in range(0, len(items), PUSH_CHUNK):
                chunk = items[i:i + PUSH_CHUNK]
                r = await client.post(f"{worker_url}/api/admin/similar", headers=auth,
                                      json={"items": [{k: v for k, v in x.items() if k != "_h"} for x in chunk]})
                if r.status_code == 200:
                    for x in chunk:
                        pushed[x["ipo_id"]] = x["_h"]
                else:
                    print(f"  ! similar push {r.status_code}: {r.text[:120]}")
    if added and not dry_run:
        hist["rows"] = history
        json.dump(hist, open(HISTORY_PATH, "w"), ensure_ascii=False, separators=(",", ":"))
    json.dump(state, open(STATE_PATH, "w"), ensure_ascii=False, separators=(",", ":"))
