"""1.4 内部者の売り（Form 144 = 売る予定、Form 4 = 売った報告）。

上場した会社の SEC 届出一覧（submissions）から新しい 144 / 4 を拾い、XML を読んで Worker に保存し、
ウォッチリストで「内部者の売り」を ON にしている端末へ通知する（列 subscriptions.insider）。

- 追う会社：上場済みで CIK のある銘柄。初めて見た日から 400 日追う（insider_state.json の tracked）。
- **初めて追う会社は、既存の届出を保存するだけで通知しない**（過去分がまとめて届かないように）。
- Form 4 は取引コード S（市場での売り）だけ。報酬の株・オプション行使・贈与は数えない。
- 1 回の実行で読む届出は MAX_DOCS まで。残りは次回に回す。
- 既存の処理とは切り離してある。ここで何が起きても、ほかの通知や更新には影響しない。
"""
import asyncio
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

STATE_PATH = "insider_state.json"
TRACK_DAYS = 400          # 上場から何日追うか
MAX_DOCS = 60             # 1 回の実行で読む届出の上限
MAX_NOTIFY_PER_IPO = 3    # 1 回の実行で 1 銘柄に送る通知の上限
BACKFILL_DAYS = 120       # 初回に保存する過去分（通知はしない）
FORMS = ("4", "144")


# ------------------------------------------------------------------ parsing（テストあり）

def _strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
        if isinstance(el.tag, str) and ":" in el.tag:
            el.tag = el.tag.split(":", 1)[1]
    return root


def _text(el, path):
    """path の要素の文字（<value> の入れ子にも対応）。無ければ None"""
    if el is None:
        return None
    found = el.find(path)
    if found is None:
        return None
    v = found.find("value")
    s = (v.text if v is not None else found.text) or ""
    s = s.strip()
    return s or None


def _num(s):
    try:
        return float(str(s).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None


def _mdy(s):
    """'12/11/2026' → '2026-12-11'"""
    if not s:
        return None
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", s)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"^\s*(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else None


def parse_form4(xml_text):
    """Form 4 の売り（コード S）を集計する。売りが無ければ None。

    戻り値：{filer, relation, tx_date, shares, price, value}
    price は株数で重み付けした平均。
    """
    root = _strip_ns(ET.fromstring(xml_text))
    owner = root.find("reportingOwner")
    filer = _text(owner, "reportingOwnerId/rptOwnerName") if owner is not None else None
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    parts = []
    if rel is not None:
        if _text(rel, "isDirector") in ("1", "true"):
            parts.append("Director")
        if _text(rel, "isOfficer") in ("1", "true"):
            title = _text(rel, "officerTitle")
            parts.append(f"Officer: {title}" if title else "Officer")
        if _text(rel, "isTenPercentOwner") in ("1", "true"):
            parts.append("10% Owner")
        if _text(rel, "isOther") in ("1", "true"):
            other = _text(rel, "otherText")
            parts.append(other or "Other")
    shares = value = 0.0
    priced_shares = 0.0
    dates = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        if (_text(tx, "transactionCoding/transactionCode") or "").upper() != "S":
            continue
        n = _num(_text(tx, "transactionAmounts/transactionShares")) or 0.0
        p = _num(_text(tx, "transactionAmounts/transactionPricePerShare"))
        shares += n
        if p is not None and p > 0:
            value += n * p
            priced_shares += n
        d = _text(tx, "transactionDate")
        if d:
            dates.append(d[:10])
    if shares <= 0:
        return None
    price = round(value / priced_shares, 4) if priced_shares else None
    return {
        "filer": filer,
        "relation": ", ".join(parts) or None,
        "tx_date": max(dates) if dates else None,
        "shares": shares,
        "price": price,
        "value": round(value, 2) if value else None,
    }


def parse_form144(xml_text):
    """Form 144（売る予定の届出）。戻り値：{filer, relation, tx_date, shares, value}"""
    root = _strip_ns(ET.fromstring(xml_text))
    fd = root.find("formData")
    if fd is None:
        fd = root
    seller = None
    for el in fd.iter("nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold"):
        seller = (el.text or "").strip() or seller
    rels = [(el.text or "").strip() for el in fd.iter("relationshipToIssuer") if (el.text or "").strip()]
    shares = value = 0.0
    sale_dates = []
    for info in fd.findall("securitiesInformation"):
        shares += _num(_text(info, "noOfUnitsSold")) or 0.0
        value += _num(_text(info, "aggregateMarketValue")) or 0.0
        d = _mdy(_text(info, "approxSaleDate"))
        if d:
            sale_dates.append(d)
    if shares <= 0:
        return None
    return {
        "filer": seller,
        "relation": ", ".join(dict.fromkeys(rels)) or None,
        "tx_date": min(sale_dates) if sale_dates else None,
        "shares": shares,
        "price": None,
        "value": round(value, 2) if value else None,
    }


def _raw_xml_path(primary_document):
    """submissions の primaryDocument は 'xslF345X06/form4.xml' のように表示用の XSL の下を指す。生の XML はその外"""
    return primary_document.split("/", 1)[1] if "/" in primary_document else primary_document


# ------------------------------------------------------------------ notification text

def _fmt_shares(n):
    return f"{int(round(n)):,}"


def _fmt_money(v):
    if v is None:
        return None
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:,.0f}"


def notice(ticker, name, rec):
    """通知の文面（4 言語）。rec は保存する行（form / filer / relation / shares / price / value）"""
    who = rec.get("filer") or "An insider"
    role = rec.get("relation")
    who_en = f"{who} ({role})" if role else who
    sh = _fmt_shares(rec["shares"])
    money = _fmt_money(rec.get("value"))
    if rec["form"] == "4":
        p = f"${rec['price']:.2f}" if rec.get("price") else None
        def detail(per_share, about, sep):
            bits = ([f"{per_share}{p}"] if p else []) + ([f"{about}{money}"] if money else [])
            return sep.join(bits)
        en, ja, ko, de = (detail("at ", "≈", ", "), detail("1株 ", "約 ", "、"),
                          detail("주당 ", "약 ", ", "), detail("zu ", "ca. ", ", "))
        return {
            "title": f"{ticker} - Insider sale",
            "body": f"{who_en} sold {sh} shares" + (f" ({en})" if en else "") + ". Source: SEC Form 4.",
            "title_ja": f"{ticker} - 内部者の売り",
            "body_ja": f"{who_en} が {sh} 株を売却しました" + (f"（{ja}）" if ja else "") + "。出典：SEC Form 4",
            "title_ko": f"{ticker} - 내부자 매도",
            "body_ko": f"{who_en}이(가) {sh}주를 매도했습니다" + (f"({ko})" if ko else "") + ". 출처: SEC Form 4",
            "title_de": f"{ticker} - Insider-Verkauf",
            "body_de": f"{who_en} hat {sh} Aktien verkauft" + (f" ({de})" if de else "") + ". Quelle: SEC Form 4.",
        }
    tail = f" (≈{money})" if money else ""
    return {
        "title": f"{ticker} - Insider plans to sell",
        "body": f"{who_en} filed to sell up to {sh} shares{tail}. Source: SEC Form 144.",
        "title_ja": f"{ticker} - 内部者の売却予定",
        "body_ja": f"{who_en} が最大 {sh} 株の売却を届け出ました" + (f"（約 {money}）" if money else "") + "。出典：SEC Form 144",
        "title_ko": f"{ticker} - 내부자 매도 예정",
        "body_ko": f"{who_en}이(가) 최대 {sh}주 매도를 신고했습니다" + (f"(약 {money})" if money else "") + ". 출처: SEC Form 144",
        "title_de": f"{ticker} - Insider plant Verkauf",
        "body_de": f"{who_en} hat den Verkauf von bis zu {sh} Aktien angemeldet" + (f" (ca. {money})" if money else "") + ". Quelle: SEC Form 144.",
    }


# ------------------------------------------------------------------ state

def _load_state():
    try:
        with open(STATE_PATH) as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("tracked", {})   # cik → {ipo_id, ticker, name, until, initialized}
    s.setdefault("seen", {})      # cik → [accession, ...]
    return s


def _save_state(s):
    with open(STATE_PATH, "w") as f:
        json.dump(s, f, ensure_ascii=False, indent=1, sort_keys=True)


def update_tracked(state, ipos, today=None):
    """上場済みで CIK のある銘柄を追加し、期限の切れたものを外す"""
    today = today or date.today()
    tracked = state["tracked"]
    for ipo in ipos:
        cik = (ipo.get("cik") or "").lstrip("0")
        if not cik or not ipo.get("id") or ipo.get("status") != "listed":
            continue
        if cik in tracked:
            continue
        listed = ipo.get("actual_date") or ipo.get("expected_date") or today.isoformat()
        try:
            until = (date.fromisoformat(listed[:10]) + timedelta(days=TRACK_DAYS)).isoformat()
        except ValueError:
            until = (today + timedelta(days=TRACK_DAYS)).isoformat()
        if until < today.isoformat():
            continue
        tracked[cik] = {"ipo_id": ipo["id"], "ticker": ipo.get("ticker") or "", "name": ipo.get("company_name") or "",
                        "until": until, "initialized": False}
    for cik in [c for c, t in tracked.items() if t["until"] < today.isoformat()]:
        tracked.pop(cik, None)
        state["seen"].pop(cik, None)


# ------------------------------------------------------------------ run

async def _post(client, worker_url, admin_token, path, body):
    r = await client.post(f"{worker_url}{path}", json=body, headers={"Authorization": f"Bearer {admin_token}"})
    return r


async def send_changes(client, worker_url, admin_token, changes):
    """detect_and_notify と同じやり方で送る（1 回 40 台まで、cursor で続き）"""
    if not changes:
        return
    cursor, pages, total = None, 0, {"sent": 0, "failed": 0}
    while pages < 100:
        r = await _post(client, worker_url, admin_token, "/api/admin/notify",
                        {"changes": changes, "broadcasts": [], "cursor": cursor, "limit": 40})
        pages += 1
        if r.status_code != 200:
            print(f"  ! notify {r.status_code} {r.text[:150]}")
            return
        j = r.json()
        for k in total:
            total[k] += j.get(k) or 0
        cursor = j.get("next")
        if not cursor:
            break
        await asyncio.sleep(0.5)
    print(f"  notify: {total} in {pages} call(s)")


async def run(httpx, ipos, worker_url, admin_token, dry_run=False, today=None):
    print("\n=== Insider sales (Form 144 / 4) ===")
    if not worker_url or not admin_token:
        print("  [SKIP] no worker credentials")
        return
    today = today or date.today()
    state = _load_state()
    update_tracked(state, ipos, today)
    tracked = state["tracked"]
    print(f"  tracking {len(tracked)} companies")
    auth = {"Authorization": f"Bearer {admin_token}"}
    to_read = []   # (cik, accession, form, filing_date, primary_document, silent)
    async with httpx.AsyncClient(timeout=60) as client:
        for cik, t in tracked.items():
            try:
                r = await client.get(f"{worker_url}/api/admin/sec-submissions", params={"cik": cik}, headers=auth)
                recent = (r.json().get("filings") or {}).get("recent") or {}
            except Exception as e:
                print(f"  ! submissions {t['ticker'] or cik}: {type(e).__name__}")
                continue
            seen = set(state["seen"].get(cik, []))
            silent = not t.get("initialized")
            cutoff = (today - timedelta(days=BACKFILL_DAYS)).isoformat()
            forms = recent.get("form", [])
            for i, form in enumerate(forms):
                if form not in FORMS:
                    continue
                acc = recent["accessionNumber"][i]
                fdate = recent["filingDate"][i]
                if acc in seen:
                    continue
                if silent and fdate < cutoff:
                    seen.add(acc)          # 古すぎる過去分は読まずに既読にする
                    continue
                to_read.append((cik, acc, form, fdate, recent["primaryDocument"][i], silent))
            state["seen"][cik] = sorted(seen)
            await asyncio.sleep(0.12)

        # 新しい順に、上限まで読む
        to_read.sort(key=lambda x: x[3], reverse=True)
        batch, rows, changes = to_read[:MAX_DOCS], [], []
        per_ipo = {}
        for cik, acc, form, fdate, prim, silent in batch:
            t = tracked[cik]
            path = _raw_xml_path(prim)
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{path}"
            try:
                r = await client.get(f"{worker_url}/api/admin/sec-fetch", params={"url": url}, headers=auth)
                parsed = (parse_form4 if form == "4" else parse_form144)(r.text)
            except Exception as e:
                print(f"  ! {t['ticker'] or cik} {form} {acc}: {type(e).__name__}")
                parsed = None
            state["seen"].setdefault(cik, [])
            if acc not in state["seen"][cik]:
                state["seen"][cik].append(acc)
            await asyncio.sleep(0.12)
            if not parsed:
                continue      # Form 4 に売りが無い（報酬の株など）
            rec = {"accession": acc, "ipo_id": t["ipo_id"], "form": form, "filed_date": fdate,
                   "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/", **parsed}
            rows.append(rec)
            if silent:
                continue
            n = per_ipo.get(t["ipo_id"], 0)
            if n >= MAX_NOTIFY_PER_IPO:
                continue
            per_ipo[t["ipo_id"]] = n + 1
            changes.append({"ipo_id": t["ipo_id"], "type": f"insider_{form}",
                            **notice(t["ticker"] or t["name"][:20], t["name"], rec)})

        # この実行で全部読み終えた会社は初期化済みにする（次からは通知する）
        pending = {c for c, *_ in to_read[MAX_DOCS:]}
        for cik, t in tracked.items():
            if not t.get("initialized") and cik not in pending:
                t["initialized"] = True

        print(f"  read {len(batch)} of {len(to_read)} new filings, {len(rows)} sales/notices, "
              f"{len(changes)} notifications")
        for c in changes[:10]:
            print(f"    {c['type']}: {c['title']} — {c['body'][:90]}")
        if dry_run:
            print("  [DRY RUN] nothing saved or sent")
            return {"rows": rows, "changes": changes}
        for i in range(0, len(rows), 45):
            r = await _post(client, worker_url, admin_token, "/api/admin/insiders", {"items": rows[i:i + 45]})
            print(f"  save {i // 45 + 1}: {r.status_code} {r.text[:80]}")
        await send_changes(client, worker_url, admin_token, changes)
    _save_state(state)
    return {"rows": rows, "changes": changes}
