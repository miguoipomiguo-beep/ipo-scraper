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
FILED_HEADERS = ["File Date", "Company", "Symbol", "Managers", "Shares(millions)", "PriceLow", "PriceHigh"]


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
        if len(c) < len(CAL_HEADERS):
            continue   # 列の足りない行（広告や区切り）。ひとつのせいで全体を失わない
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
                        price_range=f"{low}-{high}" if low and high else None,
                        expected_week=(kind == "week"))   # 「Week of」：日付はその週の金曜日（仮）
            upcoming.append(item)
    return upcoming, priced


def parse_last12(page: str, today: date):
    heads, rows = _table(page)
    if heads[:len(L12_HEADERS)] != L12_HEADERS:
        raise ValueError(f"IPOScoop last-12-months layout changed: {heads[:7]}")
    since = today - timedelta(days=RECENT_DAYS)
    out = []
    for c, link in rows:
        if len(c) < len(L12_HEADERS):
            continue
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


FILED_PRICED_DAYS = 45


def parse_filed_priced(page: str, today: date):
    """「最近の申請」のページで「Priced」とだけ書かれた行（日付は無い。KACQU のように他のページに出ないことがある）。
    このページは数か月前の分まで並ぶので、申請日が FILED_PRICED_DAYS 日以内のものだけ（古い行は日付の無い銘柄を作ってしまう）"""
    since = (today - timedelta(days=FILED_PRICED_DAYS)).isoformat()
    heads, rows = _table(page)
    if [h.replace(" ", "") for h in heads[:len(FILED_HEADERS)]] != [h.replace(" ", "") for h in FILED_HEADERS]:
        raise ValueError(f"IPOScoop recently-filed layout changed: {heads[:8]}")
    out = []
    for c, link in rows:
        if len(c) < 9 or c[8].strip().lower() != "priced" or c[0] < since:
            continue
        low, high = _num(c[5]), _num(c[6])
        if not (low and low == high):
            continue
        out.append({"ticker": _ticker(c[2]), "company_name": _name(c[1]), "exchange": None,
                    "offer_price": low, "_detail": link})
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
            await asyncio.sleep(1)
            try:
                fl = await client.get(f"{BASE}/ipos-recently-filed/")
                fl.raise_for_status()
                filed_priced = parse_filed_priced(fl.text, today)
            except Exception as e:
                print(f"  ::warning::IPOScoop recently-filed failed: {type(e).__name__}: {str(e)[:120]}")
                filed_priced = []
        except Exception as e:
            print(f"  ::warning::IPOScoop failed: {type(e).__name__}: {str(e)[:150]}")
            return result
        # 公開価格が決まった分：カレンダー（当日）と直近12か月をティッカーでまとめる
        priced = {}
        known = {it["ticker"] for it in recent + priced_now if it.get("ticker")}
        recent = [it for it in filed_priced if it.get("ticker") and it["ticker"] not in known] + recent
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
        result["upcoming"] = upcoming
        result["priced"] = list(priced.values())
    print(f"  upcoming={len(result['upcoming'])}, priced(last {RECENT_DAYS}d)={len(result['priced'])}, exchanges={got}")
    for it in result["upcoming"]:
        print(f"    upcoming {it['ticker']}: {it['expected_date']} {it.get('price_range')} {it.get('exchange')}")
    return result


async def fill_offer_prices(httpx, worker_url, admin_token, today=None):
    """上場済なのに公開価格が空の銘柄を、IPOScoop の直近12か月の表で埋める（ティッカーと上場日±7日が一致したものだけ）。
    Nasdaq が動いていた頃から空の銘柄もある（2026-12-19：FBDT・IOND）。直接上場など公開価格が本当に無い銘柄は表に無いので触らない。
    送るのは公開価格だけ（status は listed のまま。D1 の更新は空の値で上書きしない）"""
    if not worker_url or not admin_token:
        return 0
    today = today or datetime.now().date()
    async with httpx.AsyncClient(timeout=40, follow_redirects=True) as client:
        r = await client.get(f"{worker_url}/api/ipos/listed")
        missing = [i for i in (r.json() if r.status_code == 200 else []) if not i.get("offer_price") and i.get("ticker")]
        if not missing:
            return 0
        page = await client.get(f"{BASE}/last-12-months/", headers={"User-Agent": UA})
        if page.status_code != 200:
            return 0
        global RECENT_DAYS
        keep, RECENT_DAYS = RECENT_DAYS, 400
        try:
            rows = parse_last12(page.text, today)
        finally:
            RECENT_DAYS = keep
        fixes = []
        for i in missing:
            d0 = i.get("actual_date") or i.get("expected_date")
            for row in rows:
                if row["ticker"] != i["ticker"].upper() or not row.get("offer_price") or not d0:
                    continue
                if abs((date.fromisoformat(row["actual_date"]) - date.fromisoformat(d0[:10])).days) <= 7:
                    # country は送らないと Worker が 'US' で上書きするので、今の値をそのまま送る
                    fixes.append({"id": i["id"], "company_name": i["company_name"], "ticker": i["ticker"],
                                  "country": i.get("country"), "status": "listed", "offer_price": row["offer_price"]})
                    break
        if fixes:
            resp = await client.post(f"{worker_url}/api/admin/update", json={"ipos": fixes},
                                     headers={"Authorization": f"Bearer {admin_token}"})
            print(f"  offer prices filled from IPOScoop: {[(f['ticker'], f['offer_price']) for f in fixes]} -> {resp.status_code}")
        return len(fixes)

