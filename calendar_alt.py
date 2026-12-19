"""
Nasdaq の IPO カレンダーが取れないときの代わり（IPOScoop の公開ページ）。

2026-12-17 から api.nasdaq.com がプログラムからのアクセスに返事をしなくなった（ブラウザ以外を弾く設定。
本物の画面なしブラウザでも即座に切られる）。そのあいだ、上場予定・公開価格・上場の判定を IPOScoop から取る。

- 上場予定：https://www.iposcoop.com/ipo-calendar/ の「Expected to Trade」
    「12/18/2026 Thursday」＝その日 / 「1/12/2027 Week of」＝その週（金曜日の日付にする。週の途中で過去の日付になり
    「上場済」に入ってしまわないように）/ 「12/18/2026 Priced」＝公開価格が決まった（Price Low = High = 公開価格）
- 上場済：https://www.iposcoop.com/last-12-months/（公開日・株数・公開価格）。直近 RECENT_DAYS 日分
- 取引所：銘柄ごとの詳細ページ（上場予定と最近の分だけ。1 秒ずつあける）
返すのは fetch_nasdaq_data() と同じ形 {"upcoming", "priced", "filed", "withdrawn"}。撤回は SEC の RW で分かるので空。
"""
import asyncio
import html
import re
from datetime import date, datetime, timedelta

BASE = "https://www.iposcoop.com"
UA = "usaipocalendarapp miguoipomiguo@gmail.com"
RECENT_DAYS = 120
FRESH_DAYS = 10
MAX_DETAIL_PAGES = 40
CAL_HEADERS = ["Company", "Symbol proposed", "Lead Managers", "Shares (Millions)", "Price Low", "Price High",
               "Est. $ Volume", "Expected to Trade"]
L12_HEADERS = ["Company", "Symbol", "Industry", "Offer Date", "Shares (millions)", "Offer Price"]


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _table(page: str):
    """(見出し, 行のリスト[(セルの文字, 詳細ページの URL)])"""
    heads = [_text(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", page, re.S | re.I)]
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        if len(cells) < 6:
            continue
        link = re.search(r'href="(https://www\.iposcoop\.com/ipo/[^"]+)"', tr)
        rows.append(([_text(c) for c in cells], link.group(1) if link else None))
    return heads, rows


def _num(s):
    s = (s or "").replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _mdy(s):
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s or "")
    return date(int(m[3]), int(m[1]), int(m[2])) if m else None


def parse_expected(s: str):
    """「Expected to Trade」→ (種類, 日付)。種類は "day" / "week" / "priced"、分からなければ (None, None)"""
    d = _mdy(s)
    if not d:
        return None, None
    rest = s.split(maxsplit=1)[1].strip().lower() if " " in s.strip() else ""
    if rest.startswith("priced"):
        return "priced", d
    if rest.startswith("week of"):
        return "week", d + timedelta(days=(4 - d.weekday()) % 7)   # その週の金曜日
    return "day", d


def _ticker(s: str):
    t = re.sub(r"\s+", "", s or "").upper()
    return t if re.fullmatch(r"[A-Z][A-Z0-9.]{0,7}", t) else None


def _name(s: str) -> str:
    """「(Stock-Only SPAC)」などの括弧書きを外す（SEC の会社名との照合のため）"""
    return re.sub(r"\s*\([^)]*\)", "", s or "").strip()


def _amount(mil: float):
    return f"${int(round(mil * 1_000_000)):,}" if mil else None


def parse_calendar(page: str):
    heads, rows = _table(page)
    if heads[:len(CAL_HEADERS)] != CAL_HEADERS:
        raise ValueError(f"IPOScoop calendar layout changed: {heads[:9]}")
    upcoming, priced = [], []
    for c, link in rows:
        kind, d = parse_expected(c[7])
        tk = _ticker(c[1])
        if not kind or not c[0]:
            continue
        shares = _num(c[3])
        low, high = _num(c[4]), _num(c[5])
        vol = _num(re.sub(r"[^\d.]", "", c[6]))
        item = {"ticker": tk, "company_name": _name(c[0]), "exchange": None,
                "shares_offered": int(shares * 1_000_000) if shares else None,
                "offer_amount": _amount(vol), "_detail": link}
        if kind == "priced":
            item.update(actual_date=d.isoformat(), offer_price=low if (low and low == high) else None)
            priced.append(item)
        else:
            item.update(expected_date=d.isoformat(),
                        price_range=f"{low}-{high}" if low and high else None, _week=(kind == "week"))
            upcoming.append(item)
    return upcoming, priced


def parse_last12(page: str, today: date):
    heads, rows = _table(page)
    if heads[:len(L12_HEADERS)] != L12_HEADERS:
        raise ValueError(f"IPOScoop last-12-months layout changed: {heads[:7]}")
    since = today - timedelta(days=RECENT_DAYS)
    out = []
    for c, link in rows:
        d = _mdy(c[3])
        if not d or d < since:
            continue
        shares, offer = _num(c[4]), _num(c[5])
        # 株数は 0.1M 単位に丸めてある。D1 にある正確な値（Nasdaq 由来）を上書きしないよう、新しい分だけ使う
        fresh = d >= today - timedelta(days=FRESH_DAYS)
        out.append({"ticker": _ticker(c[1]), "company_name": _name(c[0]), "exchange": None, "actual_date": d.isoformat(),
                    "offer_price": offer if offer else None,
                    "shares_offered": int(shares * 1_000_000) if (shares and fresh) else None,
                    "offer_amount": _amount(shares * offer) if (shares and offer and fresh) else None, "_detail": link})
    return out


def parse_exchange(page: str):
    m = re.search(r"Exchange\s*</[^>]+>\s*(?:<[^>]+>\s*)*([A-Za-z][A-Za-z .]{1,40}?)\s*<", page)
    if not m:
        t = _text(page)
        m = re.search(r"Exchange\s+(NASDAQ|NYSE(?: American| MKT)?|Nasdaq)\b", t)
    v = (m.group(1) if m else "").strip()
    return v.upper() if v and re.match(r"(?i)nasdaq|nyse", v) else None


async def fetch(httpx, today=None) -> dict:
    """Nasdaq の代わり。失敗したら空の結果（呼び出し側は Nasdaq と同じく扱う）"""
    today = today or datetime.now().date()
    result = {"upcoming": [], "priced": [], "filed": [], "withdrawn": []}
    print("\n=== IPOScoop (Nasdaq の代わり) ===")
    async with httpx.AsyncClient(timeout=40, headers={"User-Agent": UA}, follow_redirects=True) as client:
        try:
            cal = await client.get(f"{BASE}/ipo-calendar/")
            cal.raise_for_status()
            upcoming, priced_now = parse_calendar(cal.text)
            await asyncio.sleep(1)
            l12 = await client.get(f"{BASE}/last-12-months/")
            l12.raise_for_status()
            recent = parse_last12(l12.text, today)
        except Exception as e:
            print(f"  ::warning::IPOScoop failed: {type(e).__name__}: {str(e)[:150]}")
            return result
        # 公開価格が決まった分：カレンダー（当日）と直近12か月をティッカーでまとめる
        priced = {}
        for it in recent + priced_now:
            key = it["ticker"] or it["company_name"]
            prev = priced.get(key)
            priced[key] = {**(prev or {}), **{k: v for k, v in it.items() if v is not None}}
        # 取引所（詳細ページ）：上場予定と、直近30日に決まった分だけ
        near = (today - timedelta(days=30)).isoformat()
        need = [it for it in upcoming + list(priced.values())
                if it.get("_detail") and (it.get("expected_date") or it.get("actual_date") or "") >= near]
        got = 0
        for it in need[:MAX_DETAIL_PAGES]:
            try:
                r = await client.get(it["_detail"])
                if r.status_code == 200:
                    it["exchange"] = parse_exchange(r.text)
                    got += 1
            except Exception:
                pass
            await asyncio.sleep(1)
        for it in upcoming + list(priced.values()):
            it.pop("_detail", None)
            it.pop("_week", None)
        result["upcoming"] = upcoming
        result["priced"] = list(priced.values())
    print(f"  upcoming={len(result['upcoming'])}, priced(last {RECENT_DAYS}d)={len(result['priced'])}, exchanges={got}")
    for it in result["upcoming"]:
        print(f"    upcoming {it['ticker']}: {it['expected_date']} {it.get('price_range')} {it.get('exchange')}")
    return result
