"""1.3 で足した処理。scrape_ipos.py から呼ぶ。どれも失敗してもほかの処理は止めない。

1. ロックアップ解除の暦（lockups）
   NASDAQ の IPO カレンダー（過去8か月）の priced から、各 IPO の詳細（overview）を1回だけ読み、
   ロックアップ解除日・日数・クワイエット期間明けを lockup_cache.json に残す（日付は上場時に決まり変わらない）。
   Worker の /api/admin/lockups に送る。SPAC は除く。
2. ロックアップ解除の3日前通知（ウォッチリストの銘柄、Pro）
3. 韓国語・ドイツ語訳（会社概要・製品、S-1 分析の資金使途・リスク）
"""
import asyncio, hashlib, json, re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

LOCKUP_CACHE = "lockup_cache.json"
LOCKUP_MONTHS = 8          # ロックアップは多くが180日。過去8か月分の上場を見れば解除前の銘柄はそろう
LANGS = {"ko": "Korean", "de": "German"}
LANG_STYLE = {
    "ko": "Write concise Korean for Korean retail investors (plain declarative style, e.g. ~한다/~이다 or noun endings).",
    "de": "Write concise German for German-speaking retail investors (neutral, factual; use standard financial terms).",
}
TR_MAX_PER_RUN = 400
TR_CHUNK = 20

_last_lockups = []         # 通知で使う（update_lockups が入れる）

NULLISH = {"null", "none", "n/a", "na", "unknown", "-", ""}
TEXT_KEYS = ["description", "products_services"] + [f"{k}_{l}" for k in ("description", "products_services")
                                                     for l in ("ja", "ko", "de")]


def clean_nullish(rows):
    """LLM が文字列の "null" を返すことがある（FBLL の製品欄）。空として扱う"""
    n = 0
    for r in rows:
        for k in TEXT_KEYS:
            v = r.get(k)
            if isinstance(v, str) and v.strip().lower() in NULLISH:
                r[k] = None
                n += 1
    return n


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)


def _mdy(s):
    try:
        return datetime.strptime(s.strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
    except Exception:
        return None


def _num(s):
    s = re.sub(r"[^\d.]", "", str(s or ""))
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _is_spac(row):
    name = (row.get("companyName") or "").lower()
    t = row.get("proposedTickerSymbol") or ""
    price = _num(row.get("proposedSharePrice"))
    if re.search(r"acquisition|blank check|\bspac\b|merger corp", name):
        return True
    if price == 10.0 and re.search(r"\b(corp|corporation|co|company|inc)\.?\s+(i|ii|iii|iv|v|vi|vii|viii)\b", name):
        return True          # "Research Alliance Corp III" のような番号付きの SPAC
    return price == 10.0 and len(t) == 5 and t.endswith("U")


# ------------------------------------------------------------------ 1. lockups

QUIET_DAYS = 25   # クワイエット期間：上場から25日（Nasdaq が取れないときの計算用）


def _alt_lockup_rows(alt_priced, lockup_days_of, now):
    """Nasdaq が取れないときの代わり：IPOScoop の上場日 + S-1 分析のロックアップ日数。日数が分からなければ作らない"""
    out = {}
    for it in alt_priced or []:
        tk, d = it.get("ticker"), it.get("actual_date")
        days = lockup_days_of(tk)
        if not (tk and d and days) or _is_spac({"companyName": it.get("company_name"), "proposedTickerSymbol": tk,
                                                 "proposedSharePrice": str(it.get("offer_price") or "")}):
            continue
        d0 = datetime.strptime(d, "%Y-%m-%d")
        did = f"scoop:{tk}:{d}"
        out[did] = {"deal_id": did, "ticker": tk, "company_name": it.get("company_name"), "exchange": it.get("exchange"),
                    "priced_date": d, "offer_price": it.get("offer_price"), "shares_offered": it.get("shares_offered"),
                    "shares_outstanding": None, "lockup_days": days,
                    "lockup_date": (d0 + timedelta(days=int(days))).strftime("%Y-%m-%d"),
                    "quiet_period_date": (d0 + timedelta(days=QUIET_DAYS)).strftime("%Y-%m-%d"),
                    "checked": now.strftime("%Y-%m-%d"), "source": "iposcoop+s1"}
    return out


LOCKUP_WORD = re.compile(r"lock-?up", re.I)
# 実際に変えたことを表す言い方（「できる」の決まり文句ではなく）
LOCKUP_CHANGED = re.compile(
    r"\b(waived|has waived|have waived|agreed to waive|waiver (?:of|from)|granted (?:a )?(?:waiver|release)|"
    r"early release|released (?:from|early)|extended|extension of|amended|amendment (?:to|of)|terminated|"
    r"will (?:now )?expire on|expiration (?:date )?(?:has been|was) (?:changed|moved|extended))\b", re.I)
LOCKUP_BOILERPLATE = re.compile(r"\bmay\b|\bcould\b|\bmight\b|in (?:its|their) (?:sole )?discretion|without notice", re.I)
RECHECK_FORMS = ("8-K", "6-K", "424B4", "S-1", "S-1/A", "F-1", "F-1/A")   # 424B3（再販）は定型文で誤検知が多いので外す
IPO_DOC_DAYS = 10   # 上場日から10日以内の書類（上場時の目論見書など）は見ない


def lockup_change_snippet(text: str):
    """「lock-up」を含む文に、変えたことを表す言い方があればその文（「できる」の決まり文句は除く）"""
    text = re.sub(r"&#\d+;|&[a-z]+;", " ", text)
    for sent in re.split(r"(?<=[.;])\s+", re.sub(r"\s+", " ", text)):
        if len(sent) > 1200 or not LOCKUP_WORD.search(sent):
            continue
        if LOCKUP_CHANGED.search(sent) and not LOCKUP_BOILERPLATE.search(sent):
            return sent.strip()[:400]
    return None


async def sec_lockup_recheck(client, worker_url, admin_token, cache, now, cik_of):
    """Nasdaq が使えないときの、解除が近い銘柄の確かめ直し（Nasdaq なら週1回 overview を読み直していた）。
    前回の確認より後の SEC の書類（8-K・追加の目論見書など）に、ロックアップの免除・前倒し・延長らしい記述が
    あれば印（sec_flag）を付けて警告を出す。日付は書き換えない（言い回しがさまざまで、読み違えると害が大きい）"""
    auth = {"Authorization": f"Bearer {admin_token}"}
    today = now.strftime("%Y-%m-%d")
    soon = (now + timedelta(days=30)).strftime("%Y-%m-%d")
    flagged = checked = 0
    for did, v in cache.items():
        if not (today <= (v.get("lockup_date") or "") <= soon) or not v.get("ticker"):
            continue
        cik = await cik_of(v["ticker"])
        if not cik:
            continue
        try:
            r = await client.get(f"{worker_url}/api/admin/sec-submissions", params={"cik": cik}, headers=auth)
            f = r.json().get("filings", {}).get("recent", {})
        except Exception:
            continue
        rows = [dict(zip(f.keys(), x)) for x in zip(*f.values())] if f else []
        since = v.get("sec_checked") or v.get("checked") or v.get("priced_date") or ""
        if v.get("priced_date"):
            ipo_docs = (datetime.strptime(v["priced_date"], "%Y-%m-%d") + timedelta(days=IPO_DOC_DAYS)).strftime("%Y-%m-%d")
            since = max(since, ipo_docs)
        seen = set(v.get("sec_seen") or [])
        for row in rows:
            if row["form"] not in RECHECK_FORMS or row["filingDate"] <= since or row["accessionNumber"] in seen:
                continue
            url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                   f"{row['accessionNumber'].replace('-', '')}/{row['primaryDocument']}")
            try:
                d = await client.get(f"{worker_url}/api/admin/sec-fetch", params={"url": url}, headers=auth)
                text = re.sub(r"<[^>]+>", " ", d.text[:2_000_000]) if d.status_code == 200 else ""
            except Exception:
                continue
            seen.add(row["accessionNumber"])
            checked += 1
            snip = lockup_change_snippet(text)
            if snip:
                v["sec_flag"] = {"form": row["form"], "date": row["filingDate"], "url": url, "text": snip}
                flagged += 1
                print(f"  ::warning::{v['ticker']} lockup ({v['lockup_date']}) may have changed — {row['form']} "
                      f"{row['filingDate']} {url}")
            await asyncio.sleep(0.5)
        v["sec_seen"] = sorted(seen)[-50:]
        v["sec_checked"] = today
    print(f"  SEC recheck of lockups ending within 30 days: {checked} filings read, {flagged} possible changes")


async def update_lockups(httpx, headers, worker_url, admin_token, alt_priced=None, lockup_days_of=None, cik_of=None):
    """alt_priced：Nasdaq のカレンダーが取れなかったときの代わりの上場済の一覧（calendar_alt）"""
    global _last_lockups
    print("\n=== Lockups ===")
    cache = _load(LOCKUP_CACHE, {})
    now = datetime.now()
    months = sorted({(now - timedelta(days=30 * i)).strftime("%Y-%m") for i in range(LOCKUP_MONTHS + 1)})
    priced = {}
    async with httpx.AsyncClient(timeout=30, headers=headers) as client:
        for m in months:
            try:
                r = await client.get(f"https://api.nasdaq.com/api/ipo/calendar?date={m}")
                rows = ((r.json().get("data") or {}).get("priced") or {}).get("rows") or []
            except Exception as e:
                print(f"  [{m}] calendar error: {type(e).__name__}")
                continue
            for row in rows:
                if row.get("dealID") and not _is_spac(row):
                    priced[row["dealID"]] = row
        new = 0
        soon = (now + timedelta(days=30)).strftime("%Y-%m-%d")
        week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
        for did, row in priced.items():
            c = cache.get(did) or {}
            # 一度読んだ銘柄は読み直さない。ただし解除まで30日を切ったら週1回読み直す
            # （延長・前倒し・段階的な解除で日付が変わることがある）
            if c.get("checked") and not ((c.get("lockup_date") or "") <= soon
                                         and (c.get("lockup_date") or "") >= now.strftime("%Y-%m-%d")
                                         and c["checked"] < week_ago):
                continue
            try:
                r = await client.get("https://api.nasdaq.com/api/ipo/overview/", params={"dealId": did})
                po = ((r.json().get("data") or {}).get("poOverview")) or {}
            except Exception as e:
                print(f"  {row.get('proposedTickerSymbol')}: overview error {type(e).__name__}")
                continue
            v = lambda k: (po.get(k) or {}).get("value")
            cache[did] = {
                "deal_id": did,
                "ticker": row.get("proposedTickerSymbol"),
                "company_name": row.get("companyName"),
                "exchange": row.get("proposedExchange"),
                "priced_date": _mdy(row.get("pricedDate") or ""),
                "offer_price": _num(row.get("proposedSharePrice")),
                "shares_offered": _num(row.get("sharesOffered")),
                "shares_outstanding": _num(v("SharesOutstanding")),
                "lockup_days": _num(v("LockupPeriodNumberofDays")),
                "lockup_date": _mdy(v("LockupPeriodExpirationDate") or ""),
                "quiet_period_date": _mdy(v("QuietPeriodExpirationDate") or ""),
                "checked": now.strftime("%Y-%m-%d"),
            }
            new += 1
            await asyncio.sleep(0.4)
    if priced:
        # Nasdaq が戻ったら、同じ銘柄の代わりの行（scoop:）は捨てる（同じ解除が2行にならないように）
        nq = {(r.get("proposedTickerSymbol"), _mdy(r.get("pricedDate") or "")) for r in priced.values()}
        cache = {k: v for k, v in cache.items() if not (k.startswith("scoop:") and (v.get("ticker"), v.get("priced_date")) in nq)}
    elif alt_priced:
        alt = _alt_lockup_rows(alt_priced, lockup_days_of or (lambda t: None), now)
        have = {(v.get("ticker"), v.get("priced_date")) for k, v in cache.items() if not k.startswith("scoop:")}
        # すでにある代わりの行は作り直さない（作り直すと SEC の確かめ直しの記録が毎回消えていた）
        added = {k: v for k, v in alt.items() if (v["ticker"], v["priced_date"]) not in have and k not in cache}
        cache.update(added)
        print(f"  ::warning::Nasdaq calendar unavailable — {len(added)} lockup rows from IPOScoop + S-1 lockup days")
    if not priced and worker_url and admin_token and cik_of:
        try:
            async with httpx.AsyncClient(timeout=60) as sc:
                await sec_lockup_recheck(sc, worker_url, admin_token, cache, now, cik_of)
        except Exception as e:
            print(f"  ! SEC lockup recheck failed: {type(e).__name__}: {str(e)[:150]}")
    # 解除から60日を過ぎたものは暦から外す（キャッシュも軽く保つ）
    cutoff = (now - timedelta(days=60)).strftime("%Y-%m-%d")
    window = (now - timedelta(days=30 * LOCKUP_MONTHS + 31)).strftime("%Y-%m-%d")
    # 解除日がある銘柄は解除から60日まで、無い銘柄は8か月の窓のあいだ残す（毎回読み直さないため）
    cache = {k: v for k, v in cache.items()
             if (v.get("lockup_date") or "") >= cutoff
             or (not v.get("lockup_date") and (v.get("priced_date") or "9999") >= window)}
    _save(LOCKUP_CACHE, cache)
    items = [v for v in cache.values() if v.get("lockup_date") and v.get("ticker")
             and not _is_spac({"companyName": v.get("company_name"), "proposedTickerSymbol": v.get("ticker"),
                               "proposedSharePrice": str(v.get("offer_price") or "")})]
    items += _staged_releases(cache, cutoff)
    _last_lockups = items
    print(f"  priced deals {len(priced)}, new overviews {new}, with lockup date {len(items)}")
    if not worker_url or not admin_token or not items:
        return items
    async with httpx.AsyncClient(timeout=90) as client:
        for i in range(0, len(items), 40):
            try:
                r = await client.post(f"{worker_url}/api/admin/lockups", json={"items": items[i:i + 40]},
                                      headers={"Authorization": f"Bearer {admin_token}"})
                print(f"  push {i // 40 + 1}: {r.status_code} {r.text[:80]}")
            except Exception as e:
                print(f"  push error: {type(e).__name__}")
        # 通知の宛先は D1 の ipos.id。Worker がティッカーで引いた id を使う（古い上場は ipos がこの実行に無い）
        try:
            r = await client.get(f"{worker_url}/api/lockups")
            ids = {x["deal_id"]: x.get("ipo_id") for x in r.json() if isinstance(x, dict)}
            for x in items:
                if ids.get(x["deal_id"]):
                    x["ipo_id"] = ids[x["deal_id"]]
        except Exception as e:
            print(f"  lockup id lookup error: {type(e).__name__}")
    return items


LOCKUP_RELEASES = "lockup_releases.json"


def _staged_releases(cache, cutoff):
    """段階的な解除日を、元の銘柄の行を写して別の行として足す（deal_id は「元の id~日付」）。

    NASDAQ の IPO 詳細は解除日を1つ（多くは180日目）しか持たない。Anthropic（ANT）のように
    数回に分けて解除される銘柄は、目論見書の表から lockup_releases.json に手で書く。
    Worker・D1・アプリは deal_id ごとの1行なので、そのまま一覧に日付ごとに並ぶ。"""
    try:
        with open(LOCKUP_RELEASES, encoding="utf-8") as f:
            table = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for ticker, spec in table.items():
        if ticker.startswith("_") or not isinstance(spec, dict):
            continue
        base = cache.get(spec.get("deal_id") or "")
        if not base or base.get("ticker") != ticker:
            print(f"  staged lockup {ticker}: base deal not in cache, skipped")
            continue
        for r in spec.get("releases") or []:
            d = r.get("date") or ""
            if d < cutoff or d == base.get("lockup_date"):
                continue
            out.append({**base, "deal_id": f"{base['deal_id']}~{d}", "lockup_date": d,
                        "lockup_days": r.get("days")})
    if out:
        print(f"  staged lockup releases: {len(out)}")
    return out


# ------------------------------------------------------------------ 2. lockup notice

def lockup_notices(ipos, sent_state):
    """解除の3日前（米国東部の日付）にウォッチリストの銘柄へ1回だけ。ipo_id は D1 の ipos.id（ティッカー一致）"""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    soon = (today + timedelta(days=3)).isoformat()
    by_ticker = {}
    for ipo in ipos:
        if ipo.get("ticker") and ipo.get("id"):
            by_ticker.setdefault(ipo["ticker"], ipo["id"])
    sent = sent_state.get("lockup", {})
    out = []
    for x in _last_lockups:
        d = x.get("lockup_date")
        if not d or not (today.isoformat() < d <= soon):
            continue
        ipo_id = x.get("ipo_id") or by_ticker.get(x["ticker"]) or x["ticker"]
        if sent.get(ipo_id) == d:
            continue
        sent[ipo_id] = d
        t, name = x["ticker"], x.get("company_name") or x["ticker"]
        out.append({
            "ipo_id": ipo_id, "type": "lockup",
            "title": f"{t} - Lockup expires {d}",
            "body": f"The IPO lockup for {name} ends on {d}. Insiders may be able to sell shares after this date.",
            "title_ja": f"{t} - ロックアップ解除 {d}",
            "body_ja": f"{name} のロックアップが {d}（米国時間）に明けます。この日から既存株主が売れるようになります。",
            "title_ko": f"{t} - 보호예수 해제 {d}",
            "body_ko": f"{name}의 보호예수(락업)가 {d}(미국 시간)에 해제됩니다. 이날부터 기존 주주가 주식을 팔 수 있습니다.",
            "title_de": f"{t} - Lock-up endet am {d}",
            "body_de": f"Die Lock-up-Frist von {name} endet am {d} (US-Zeit). Danach dürfen Altaktionäre verkaufen.",
        })
        if "~" in x.get("deal_id", ""):
            # 段階的な解除の1回分。「ロックアップが明ける」と書くと全部が解けたように読めるので言い分ける
            out[-1].update({
                "title": f"{t} - Lockup release {d}",
                "body": f"Part of {name}'s IPO lockup is scheduled to be released on {d} (US time). More shares may become sellable.",
                "body_ja": f"{name} のロックアップの一部が {d}（米国時間）に解除される予定です。売却できる株が増えます。",
                "body_ko": f"{name}의 보호예수 일부가 {d}(미국 시간)에 해제될 예정입니다. 매도 가능한 주식이 늘어납니다.",
                "title_de": f"{t} - Lock-up-Teilfreigabe {d}",
                "body_de": f"Ein Teil der Lock-up-Frist von {name} wird am {d} (US-Zeit) aufgehoben. Mehr Aktien werden handelbar.",
            })
    sent_state["lockup"] = {k: v for k, v in sent.items() if v >= today.isoformat()}
    if out:
        print(f"  lockup notices: {len(out)}")
    return out


def quiet_notices(ipos, sent_state, today=None):
    """1.4 クワイエット期間の終了（アナリストの評価が出始める日）。前日（米国東部の日付）に 1 回だけ。
    日付は Nasdaq の QuietPeriodExpirationDate（lockups.quiet_period_date）。
    段階的なロックアップで同じ銘柄の行が複数あるので、ipo_id ごとに 1 通にまとめる。
    受け取るのは subscriptions.quiet_period = 1 の端末だけ（1.3.1 以前のアプリの人には届かない）"""
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    by_ticker = {}
    for ipo in ipos:
        if ipo.get("ticker") and ipo.get("id"):
            by_ticker.setdefault(ipo["ticker"], ipo["id"])
    sent = sent_state.get("quiet", {})
    out, done = [], set()
    for x in _last_lockups:
        d = x.get("quiet_period_date")
        if not d or d != tomorrow:
            continue
        ipo_id = x.get("ipo_id") or by_ticker.get(x["ticker"]) or x["ticker"]
        if ipo_id in done or sent.get(ipo_id) == d:
            continue
        done.add(ipo_id)
        sent[ipo_id] = d
        t, name = x["ticker"], x.get("company_name") or x["ticker"]
        out.append({
            "ipo_id": ipo_id, "type": "quiet_period",
            "title": f"{t} - Quiet period ends {d}",
            "body": f"The quiet period for {name} ends on {d} (per Nasdaq). Underwriters' analysts may start publishing ratings.",
            "title_ja": f"{t} - クワイエット期間の終了 {d}",
            "body_ja": f"{name} のクワイエット期間が {d}（米国時間、Nasdaq の発表による）に終わります。引受証券会社のアナリストが評価を出し始める時期です。",
            "title_ko": f"{t} - 조용한 기간 종료 {d}",
            "body_ko": f"{name}의 조용한 기간(Quiet Period)이 {d}(미국 시간, Nasdaq 발표 기준)에 끝납니다. 주관사 애널리스트들이 평가를 내기 시작하는 시기입니다.",
            "title_de": f"{t} - Quiet Period endet am {d}",
            "body_de": f"Die Quiet Period von {name} endet am {d} (US-Zeit, laut Nasdaq). Analysten der Konsortialbanken können dann Einstufungen veröffentlichen.",
        })
    sent_state["quiet"] = {k: v for k, v in sent.items() if v >= today.isoformat()}
    if out:
        print(f"  quiet period notices: {len(out)}")
    return out


# ------------------------------------------------------------------ 3. translations

def src_hash(ipo):
    s = (ipo.get("description") or "") + "\n" + (ipo.get("products_services") or "")
    return hashlib.sha1(s.encode()).hexdigest()[:12]


async def translate_more(ipos, client, model, parse_json):
    """description / products_services を韓国語・ドイツ語に。<lang>_src が今の英文と同じなら飛ばす"""
    print("\n=== Korean / German Translation ===")
    if not client:
        print("  [SKIP] no ANTHROPIC_API_KEY")
        return
    stats = {"done": 0, "in": 0, "out": 0}
    sem = asyncio.Semaphore(5)
    for lang, lang_name in LANGS.items():
        seen = {}
        for ipo in ipos:
            if not ipo.get("description"):
                continue
            h = src_hash(ipo)
            if ipo.get(f"description_{lang}") and ipo.get(f"{lang}_src") == h \
                    and not (lang == "ko" and _bad_ko([ipo.get("description_ko"), ipo.get("products_services_ko")])):
                continue
            seen.setdefault(h, []).append(ipo)
        todo = list(seen.items())[:TR_MAX_PER_RUN]
        print(f"  {lang}: {len(seen)} texts need translation (up to {TR_MAX_PER_RUN} this run)")

        async def one(start, lang=lang, lang_name=lang_name, todo=todo):
            chunk = todo[start:start + TR_CHUNK]
            items = {str(n): {"description": g[0].get("description"),
                              "products_services": _real(g[0].get("products_services"))}
                     for n, (_, g) in enumerate(chunk)}
            prompt = (
                f"Translate each company's description and products_services into natural {lang_name} "
                "for retail investors reading an IPO app. Keep company names, product names, drug codes and "
                f"tickers in their original spelling. Keep numbers exact. {LANG_STYLE[lang]} "
                "If a field is null, return null for it. Respond with JSON only, no markdown, "
                'in the form {"0": {"description": "...", "products_services": "..."}, ...}.\n\n'
                + json.dumps(items, ensure_ascii=False))
            async with sem:
                try:
                    resp = await client.messages.create(model=model, max_tokens=16000, thinking={"type": "disabled"},
                                                        messages=[{"role": "user", "content": prompt}])
                except Exception as e:
                    print(f"  ! {lang} chunk {start // TR_CHUNK}: {type(e).__name__}: {str(e)[:150]}")
                    return
            stats["in"] += resp.usage.input_tokens
            stats["out"] += resp.usage.output_tokens
            text = "".join(b.text for b in resp.content if b.type == "text")
            try:
                out = parse_json(text) or {}
            except Exception:
                out = {}
            if resp.stop_reason != "end_turn" or not isinstance(out, dict) or not out:
                print(f"  ! {lang} chunk {start // TR_CHUNK}: stop={resp.stop_reason}, unparsed")
                return
            for n, (h, group) in enumerate(chunk):
                t = out.get(str(n))
                if not isinstance(t, dict) or not isinstance(t.get("description"), str) or not t["description"].strip():
                    continue
                p = t.get("products_services") if isinstance(t.get("products_services"), str) else None
                if lang == "ko" and _bad_ko([t["description"], p]):
                    continue                     # 次の実行で訳し直す
                if p and p.strip().lower() in NULLISH:
                    p = None
                for ipo in group:
                    ipo[f"description_{lang}"] = t["description"].strip()
                    if p and p.strip():
                        ipo[f"products_services_{lang}"] = p.strip()
                    else:
                        ipo.pop(f"products_services_{lang}", None)
                    ipo[f"{lang}_src"] = h
                stats["done"] += 1

        await asyncio.gather(*(one(st) for st in range(0, len(todo), TR_CHUNK)))
    cost = stats["in"] / 1e6 * 0.10 + stats["out"] / 1e6 * 0.50
    print(f"  translated {stats['done']} texts, tokens in={stats['in']} out={stats['out']}, ~${cost:.4f}")


CACHE_KEYS = [f"{k}_{l}" for l in LANGS for k in ("description", "products_services")] + [f"{l}_src" for l in LANGS]


def apply_cache(ipos, cache):
    """enrichment_cache から韓国語・ドイツ語訳を戻す（英文が同じときだけ）"""
    for ipo in ipos:
        keys = [ipo.get("id"), ipo.get("ticker"), ipo.get("cik")]
        k = next((k for k in keys if k and k in cache), None)
        if not k:
            continue
        c, h = cache[k], src_hash(ipo)
        for lang in LANGS:
            if c.get(f"description_{lang}") and c.get(f"{lang}_src") == h:
                for key in (f"description_{lang}", f"products_services_{lang}", f"{lang}_src"):
                    if c.get(key):
                        ipo[key] = c[key]


async def translate_s1_lists(cache_path, client, model, parse_json, max_items=60):
    """S-1 分析の資金使途・リスク（英語の短い箇条書き）を韓国語・ドイツ語に。結果は s1_analysis_cache.json に足す。
    足した分は s1_analysis._push が次に Worker へ送る（data に入るだけなので D1 の列は増やさない）。"""
    print("\n=== S-1 list translation (ko/de) ===")
    if not client:
        return 0
    cache = _load(cache_path, {})
    todo = []
    for key, entry in cache.items():
        if not isinstance(entry, dict) or entry.get("empty") or not isinstance(entry.get("data"), dict):
            continue
        d = entry["data"]
        if any(d.get(f) and (d.get(f"{f}_{l}") is None or (l == "ko" and _bad_ko(d.get(f"{f}_{l}"))))
               for f in ("use_of_proceeds", "key_risks") for l in LANGS):
            todo.append((entry, d))
    todo = todo[:max_items]
    print(f"  {len(todo)} analyses to translate")
    done, tin, tout = 0, 0, 0
    for start in range(0, len(todo), 10):
        chunk = todo[start:start + 10]
        items = {str(n): {"use_of_proceeds": d.get("use_of_proceeds") or [], "key_risks": d.get("key_risks") or []}
                 for n, (_, d) in enumerate(chunk)}
        prompt = (
            "Translate these short bullet lists from an IPO prospectus summary into Korean (ko) and German (de). "
            "Same order and count as the English lists. Each item under 40 characters for Korean and under 70 for German. "
            "Keep company names, product names and numbers exact. Respond with JSON only, no markdown, in the form "
            '{"0": {"use_of_proceeds_ko": [...], "key_risks_ko": [...], "use_of_proceeds_de": [...], "key_risks_de": [...]}, ...}.\n\n'
            + json.dumps(items, ensure_ascii=False))
        try:
            resp = await client.messages.create(model=model, max_tokens=8000, thinking={"type": "disabled"},
                                                messages=[{"role": "user", "content": prompt}])
        except Exception as e:
            print(f"  ! s1 chunk: {type(e).__name__}: {str(e)[:150]}")
            continue
        tin += resp.usage.input_tokens
        tout += resp.usage.output_tokens
        try:
            out = parse_json("".join(b.text for b in resp.content if b.type == "text")) or {}
        except Exception:
            out = {}
        for n, (entry, d) in enumerate(chunk):
            t = out.get(str(n)) if isinstance(out, dict) else None
            if not isinstance(t, dict):
                continue
            ok = False
            for field in ("use_of_proceeds", "key_risks"):
                src = d.get(field) or []
                for l in LANGS:
                    v = t.get(f"{field}_{l}")
                    if isinstance(v, list) and len(v) == len(src) and all(isinstance(x, str) for x in v) \
                            and not (l == "ko" and _bad_ko(v)):
                        d[f"{field}_{l}"] = [x.strip()[:120] for x in v]
                        ok = True
            if ok:
                entry["pushed_to"] = []      # 訳を足したので Worker に送り直す
                done += 1
    _save_s1(cache_path, cache)
    print(f"  translated {done} analyses, tokens in={tin} out={tout}, ~${tin / 1e6 * 0.10 + tout / 1e6 * 0.50:.4f}")
    return done


def _save_s1(path, data):
    # s1_analysis._save と同じ書き方（差分を小さく保つ）
    with open(path, "w") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


HANJA = re.compile(r"[\u4e00-\u9fff]")


def _bad_ko(v):
    """韓国語の訳に漢字が混ざることがある（ANT のリスク「핵심 投入 요소」）。現代の韓国語ではほぼ使わないので失敗扱い"""
    items = v if isinstance(v, list) else [v]
    return any(isinstance(x, str) and HANJA.search(x) for x in items)


def _real(v):
    return None if isinstance(v, str) and v.strip().lower() in NULLISH else v


# ------------------------------------------------------------------ 4. lockup の銘柄の補完（1.3）
# ロックアップ一覧の銘柄の約半数は上場から3か月以上たち、毎日の対象（NASDAQ の直近3か月）から外れている。
# そのままだと日本語・韓国語・ドイツ語の訳も S-1 分析も付かないので、D1 の行を読んで補う。

ROW_KEYS = ["id", "company_name", "ticker", "exchange", "cik", "industry", "description", "products_services",
            "country", "filing_type", "filing_date", "expected_date", "actual_date", "price_range_low",
            "price_range_high", "offer_price", "shares_offered", "offer_amount", "shares_outstanding",
            "proposed_price_low", "proposed_price_high", "status", "sec_url", "ads_ratio"]


async def lockup_rows(httpx, worker_url, current_ids):
    """解除前のロックアップ銘柄のうち、今回の一覧に無いものの D1 の行（events 付き）"""
    if not worker_url:
        return []
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    want = sorted({x.get("ipo_id") for x in _last_lockups
                   if x.get("ipo_id") and (x.get("lockup_date") or "") >= today} - set(current_ids))
    rows = []
    async with httpx.AsyncClient(timeout=30) as client:
        for i in want:
            try:
                r = await client.get(f"{worker_url}/api/ipos/{i}")
                if r.status_code != 200:
                    continue
                d = r.json()
            except Exception:
                continue
            row = {k: d.get(k) for k in ROW_KEYS}
            for k in TEXT_KEYS:
                if k not in ("description", "products_services"):
                    row[k] = d.get(k)
            row["events"] = d.get("events") or []
            row["_lockup_watch"] = True
            rows.append(row)
            await asyncio.sleep(0.2)
    print(f"  lockup rows outside today's list: {len(rows)} (wanted {len(want)})")
    return rows


async def push_rows(httpx, worker_url, admin_token, rows):
    """D1 から読んだ行に訳を足して戻す。events は送らない（送ると作り直しになる）。
    値は D1 の行そのままなので、COALESCE の upsert で他の列は変わらない"""
    if not rows or not worker_url or not admin_token:
        return
    payload = []
    for r in rows:
        item = {k: v for k, v in r.items() if k in ROW_KEYS or k in TEXT_KEYS}
        item["status"] = r.get("status") or "listed"
        payload.append(item)
    async with httpx.AsyncClient(timeout=90) as client:
        for i in range(0, len(payload), 15):
            try:
                resp = await client.post(f"{worker_url}/api/admin/update", json={"ipos": payload[i:i + 15]},
                                         headers={"Authorization": f"Bearer {admin_token}"})
                print(f"  lockup rows push {i // 15 + 1}: {resp.status_code} {resp.text[:80]}")
            except Exception as e:
                print(f"  lockup rows push error: {type(e).__name__}")
