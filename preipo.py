"""1.4 上場前ウォッチ。

- pre_ipo_catalog.json：有名な未上場会社の一覧（cik・name・aliases）。四半期ごとに人が見直す。
  ここから申請済み・上場済みの状態を付けて Worker の preipo_catalog に送る（アプリの更新なしで足し引きできる）。
- 新しく見つかった申請（S-1・F-1 など）ごとに watch_filed の通知を 1 通送る。
  宛先は、その会社を CIK か名前で登録した端末だけ（Worker が watch_targets と照らし合わせる）。
- **初回は今ある銘柄を既読にするだけで、通知しない。**
- 名前の正規化（normalize）は、アプリの PreIPOWatch.normalize と同じ規則。変えるときは両方を変える。
"""
import asyncio
import json
import re
from datetime import date, timedelta

CATALOG_PATH = "pre_ipo_catalog.json"
STATE_PATH = "preipo_state.json"
DROP_AFTER_LISTING_DAYS = 30
ACTIVE = ("filed", "amended", "upcoming", "priced")

_SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "llc", "plc",
             "holdings", "holding", "group", "the", "sa", "ag", "nv", "se", "lp", "pbc", "bv", "gmbh"}


def normalize(name):
    """会社名を照合用に揃える：小文字・& は and・英数字以外は空白・法人の種類などの語を落とす"""
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    words = [w for w in s.split() if w not in _SUFFIXES]
    return " ".join(words)[:80]


def watch_keys(ipo):
    keys = []
    cik = (ipo.get("cik") or "").lstrip("0")
    if cik.isdigit():
        keys.append(f"cik:{cik.zfill(10)}")
    n = normalize(ipo.get("company_name"))
    if len(n) >= 2:
        keys.append(f"name:{n}")
    return keys


def notice(ipo):
    name = ipo.get("company_name") or ""
    t = ipo.get("ticker") or name[:20]
    return {
        "title": f"{t} - Filed for IPO",
        "body": f"{name}, on your Pre-Filing Watch, has publicly filed for an IPO with the SEC.",
        "title_ja": f"{t} - IPO を申請",
        "body_ja": f"申請前ウォッチの {name} が、SEC に IPO の申請書を公開しました。",
        "title_ko": f"{t} - IPO 신청",
        "body_ko": f"신청 전 관심 목록의 {name}이(가) SEC에 IPO 신청서를 공개했습니다.",
        "title_de": f"{t} - Börsengang beantragt",
        "body_de": f"{name} von Ihrer Watchlist vor dem Antrag hat den Börsengang bei der SEC öffentlich beantragt.",
    }


def catalog_keys(c):
    """一覧の 1 社の照合の鍵：cik（分かれば）＋ 名前 ＋ 別名"""
    keys = []
    cik = str(c.get("cik") or "").lstrip("0")
    if cik.isdigit():
        keys.append(f"cik:{cik.zfill(10)}")
    for n in [c.get("name"), *(c.get("aliases") or [])]:
        k = normalize(n)
        if len(k) >= 2 and f"name:{k}" not in keys:
            keys.append(f"name:{k}")
    return keys


def catalog_with_status(catalog, ipos, today=None):
    """一覧に申請・上場の状態を付ける（cik か名前が一致した銘柄）。上場から 30 日を過ぎた会社は外す"""
    today = today or date.today()
    by_key = {}
    for ipo in ipos:
        if ipo.get("status") in ("withdrawn", "excluded"):
            continue
        for k in watch_keys(ipo):
            by_key.setdefault(k, ipo)
    out = []
    for c in catalog:
        keys = catalog_keys(c)
        if not keys:
            continue
        cik = str(c.get("cik") or "").lstrip("0")
        item = {"id": c["id"], "name": c["name"], "cik": cik.zfill(10) if cik.isdigit() else None,
                "keys": keys, "status": "watching"}
        ipo = next((by_key[k] for k in keys if k in by_key), None)
        if ipo:
            item["ipo_id"] = ipo.get("id")
            item["filed_date"] = (ipo.get("filing_date") or "")[:10] or None
            if ipo.get("status") == "listed":
                listed = (ipo.get("actual_date") or ipo.get("expected_date") or "")[:10]
                try:
                    if listed and date.fromisoformat(listed) + timedelta(days=DROP_AFTER_LISTING_DAYS) < today:
                        continue
                except ValueError:
                    pass
                item["status"] = "listed"
            else:
                item["status"] = "filed"
        out.append(item)
    return out


def new_filings(ipos, state):
    """前回までに見ていない、申請中の銘柄。初回（state が空）は全部を既読にして空を返す"""
    seen = set(state.get("seen", []))
    first = not state.get("initialized")
    fresh = []
    for ipo in ipos:
        i = ipo.get("id")
        if not i or i in seen:
            continue
        seen.add(i)
        if not first and ipo.get("status") in ACTIVE:
            fresh.append(ipo)
    state["seen"] = sorted(seen)
    state["initialized"] = True
    return fresh


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


async def run(httpx, ipos, worker_url, admin_token, send_changes, dry_run=False):
    print("\n=== Pre-IPO watch ===")
    if not worker_url or not admin_token:
        print("  [SKIP] no worker credentials")
        return
    catalog = _load(CATALOG_PATH, [])
    state = _load(STATE_PATH, {})
    fresh = new_filings(ipos, state)
    changes = [{"ipo_id": i["id"], "type": "watch_filed", "watch_keys": watch_keys(i), **notice(i)}
               for i in fresh if watch_keys(i)]
    items = catalog_with_status(catalog, ipos)
    print(f"  catalog {len(items)} companies "
          f"({sum(1 for x in items if x['status'] != 'watching')} filed/listed), {len(changes)} new filings to match")
    for c in changes[:10]:
        print(f"    watch_filed: {c['title']} keys={c['watch_keys']}")
    if dry_run:
        print("  [DRY RUN] nothing saved or sent")
        return {"changes": changes, "catalog": items}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{worker_url}/api/admin/preipo", json={"items": items},
                              headers={"Authorization": f"Bearer {admin_token}"})
        print(f"  catalog push: {r.status_code} {r.text[:80]}")
        await send_changes(client, worker_url, admin_token, changes)
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    return {"changes": changes, "catalog": items}
