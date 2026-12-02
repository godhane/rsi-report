#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RSIレポート (公開版) データ生成スクリプト

- 日本株を TradingView Scanner でスクリーニング (日足 RSI(14) <= 20)
- Yahoo Finance chart API で日足/週足の価格履歴を取得
- リスクバッジ / チャート形状バッジをルールベースで機械的に判定
- data/history.json に日々のスクリーニング結果を蓄積し、
  「その後上昇・急騰銘柄」 (底から2週間の追跡) を計算する

標準ライブラリのみ使用 (urllib)。プロキシ環境変数 (http_proxy/https_proxy) は
urllib が自動で拾うため、ローカルでも GitHub Actions でもそのまま動く。
"""
import html
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
OUT_PATH = os.path.join(DATA_DIR, "data.json")
INDEX_PATH = os.path.join(ROOT, "index.html")
SITEMAP_PATH = os.path.join(ROOT, "sitemap.xml")
SITE_URL = "https://godhane.github.io/rsi-report/"

JST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}

# ---------------------------------------------------------------------------
# JPX 監理銘柄ウォッチリスト (手動メンテナンス)
# JPX「監理・整理銘柄一覧」https://www.jpx.co.jp/listing/market-alerts/supervision/
# を確認し、新たに該当した銘柄があればここに追加すること。 (2026-12-02 確認)
# ---------------------------------------------------------------------------
JPX_WATCHLIST = {
    "7886": "JPXの監理銘柄（確認中）に指定中（超過計画開示会社、計画期限2027年3月31日）。期限時点で上場維持基準に適合しなければ上場廃止となる可能性がある。",
    "7600": "プライム市場の上場維持基準（流通株式時価総額）に適合せず、2027年3月31日までの改善期間中。会社はスタンダード市場への市場変更申請方針を公表している（プライムからは外れる可能性が高い）。",
}

TV_COLUMNS = [
    "name", "description", "close", "change", "RSI", "volume",
    "market_cap_basic", "debt_to_equity", "current_ratio",
    "net_income_ttm", "earnings_per_share_diluted_ttm", "return_on_equity",
]


def http_json(url, payload=None, timeout=25):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_screen():
    payload = {
        "filter": [{"left": "RSI", "operation": "less", "right": 20.001}],
        "options": {"lang": "ja"},
        "markets": ["japan"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": TV_COLUMNS,
        "sort": {"sortBy": "RSI", "sortOrder": "asc"},
        "range": [0, 300],
    }
    res = http_json("https://scanner.tradingview.com/japan/scan", payload)
    stocks = []
    for row in res.get("data", []):
        d = dict(zip(TV_COLUMNS, row["d"]))
        # 先頭の市場プレフィックス (Ｐ− / Ｇ− など) は表示用にそのまま残す
        stocks.append(d)
    return stocks


def fetch_history(code, rng, interval):
    """Yahoo Finance chart API -> [(date_iso, close, volume), ...] (古い順)"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?range={rng}&interval={interval}"
    try:
        res = http_json(url)
        result = (res.get("chart") or {}).get("result") or []
        if not result:
            return []
        r0 = result[0]
        ts = r0.get("timestamp") or []
        quote = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
        closes = quote.get("close") or []
        volumes = quote.get("volume") or [None] * len(closes)
        out = []
        for t, c, v in zip(ts, closes, volumes):
            if c is None:
                continue
            d = datetime.fromtimestamp(t, JST).date().isoformat()
            out.append((d, round(float(c), 2), v))
        return out
    except Exception as e:
        print(f"  [warn] Yahoo取得失敗 {code} {interval}: {e}", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# リスク判定 (ルールベース)
# ラベル: 廃止・存続リスク / 決算・財務に悪材料 / 財務注意 / 大きな赤旗なし
# ---------------------------------------------------------------------------
def fmt_oku(v):
    return f"{v / 1e8:.1f}億円"


def judge_risk(s):
    code = s["name"]
    ni, roe, de = s.get("net_income_ttm"), s.get("return_on_equity"), s.get("debt_to_equity")
    eps, cr, mcap = s.get("earnings_per_share_diluted_ttm"), s.get("current_ratio"), s.get("market_cap_basic")
    facts = []
    if ni is not None:
        facts.append(f"純利益(TTM) {fmt_oku(ni) if abs(ni) >= 1e8 else str(round(ni/1e6)) + '百万円'}")
    if roe is not None:
        facts.append(f"ROE {roe:.1f}%")
    if de is not None:
        facts.append(f"負債比率 {de:.1f}倍")
    if mcap is not None:
        facts.append(f"時価総額 約{fmt_oku(mcap)}")

    if code in JPX_WATCHLIST:
        return {"level": "delist", "label": "廃止・存続リスク",
                "basis": JPX_WATCHLIST[code] + " 財務: " + "、".join(facts) + "。"}
    # 極端な財務悪化 (大幅赤字 + ROEが極端にマイナス + 高レバレッジ) は存続リスク扱い
    if ni is not None and ni < 0 and roe is not None and roe <= -70 and de is not None and de >= 3:
        return {"level": "delist", "label": "廃止・存続リスク",
                "basis": "大幅な赤字に加えROEが極端に低く負債比率も高い。財務: " + "、".join(facts) + "。"}
    if ni is not None and ni < 0 and ((roe is not None and roe <= -30) or (de is not None and de >= 3) or (eps is not None and eps <= -50)):
        return {"level": "bad", "label": "決算・財務に悪材料",
                "basis": "赤字決算で財務指標が悪化している。財務: " + "、".join(facts) + "。"}
    if (ni is not None and ni < 0) or (de is not None and de >= 3) or (cr is not None and cr < 1.0) or (mcap is not None and mcap < 2e9):
        reasons = []
        if ni is not None and ni < 0:
            reasons.append("純利益が赤字")
        if de is not None and de >= 3:
            reasons.append("負債比率が高い")
        if cr is not None and cr < 1.0:
            reasons.append("流動比率が1倍未満")
        if mcap is not None and mcap < 2e9:
            reasons.append("時価総額が小さい")
        return {"level": "caution", "label": "財務注意",
                "basis": "、".join(reasons) + "。財務: " + "、".join(facts) + "。"}
    return {"level": "ok", "label": "大きな赤旗なし",
            "basis": "このスクリーニングでは大きな赤旗は検出されなかった。財務: " + "、".join(facts) + "。"}


# ---------------------------------------------------------------------------
# チャート形状判定 (日足終値から決定的に計算)
# ---------------------------------------------------------------------------
def judge_shape(daily):
    closes = [c for _, c, _ in daily]
    if len(closes) < 21:
        return None
    last = closes[-1]
    ch5 = (last / closes[-6] - 1) * 100
    ch20 = (last / closes[-21] - 1) * 100
    low20 = min(closes[-20:])
    rebound = (last / low20 - 1) * 100 if low20 else 0.0
    if ch5 <= -8:
        label = "急落"
    elif rebound >= 5 and ch5 > 0 and ch20 < 5:
        label = "底打ち反発"
    elif ch20 >= 3:
        label = "戻り基調"
    elif abs(ch5) <= 2 and ch20 <= -5:
        label = "下げ止まり"
    elif abs(ch20) <= 3 and abs(ch5) <= 3:
        label = "もみ合い"
    else:
        label = "下げ継続"
    return {"label": label, "change5": round(ch5, 1), "change20": round(ch20, 1),
            "rebound_from_low": round(rebound, 1)}


def band_of(rsi):
    if rsi <= 10:
        return "<=10"
    if rsi <= 15:
        return "10-15"
    return "15-20"


# ---------------------------------------------------------------------------
# その後上昇・急騰銘柄 (history.json ベースの2週間追跡)
# ---------------------------------------------------------------------------
def load_history():
    if os.path.exists(HISTORY_PATH):
        with open(HISTORY_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"entries": []}


def compute_rebounds(history, daily_by_code, today):
    by_code = {}
    for e in history["entries"]:
        by_code.setdefault(e["code"], []).append(e)
    tracks = []
    for code, entries in by_code.items():
        entries.sort(key=lambda x: x["date"])
        bottom_e = min(entries, key=lambda x: x["close"])
        bottom_date = date.fromisoformat(bottom_e["date"])
        bottom = bottom_e["close"]
        window_end = bottom_date + timedelta(days=14)
        series = [(date.fromisoformat(d), c) for d, c, _ in daily_by_code.get(code, [])]
        window = [(d, c) for d, c in series if bottom_date <= d <= window_end]
        if not window or bottom <= 0:
            continue
        peak = max(c for _, c in window)
        max_rise = (peak / bottom - 1) * 100
        if max_rise < 5:
            continue
        latest_d, latest_c = window[-1]
        elapsed = min((today - bottom_date).days, 14)
        tracks.append({
            "code": code, "name": bottom_e["name"],
            "bottom_date": bottom_e["date"], "bottom_close": bottom,
            "bottom_rsi": bottom_e.get("rsi"),
            "peak_close": peak, "max_rise_pct": round(max_rise, 1),
            "latest_close": latest_c, "latest_date": latest_d.isoformat(),
            "latest_change_pct": round((latest_c / bottom - 1) * 100, 1),
            "days_recorded": len(window),
            "progress_pct": round(elapsed / 14 * 100),
            "status": "記録完了" if today > window_end else "追跡中",
            "spark": [c for _, c in window],
        })
    tracks.sort(key=lambda x: -x["max_rise_pct"])
    return tracks, len(by_code)


# ---------------------------------------------------------------------------
# SEO: sitemap.xml 生成と index.html への静的スナップショット埋め込み
# (JSを実行しない検索/AIクローラーでも銘柄一覧を読めるようにする)
# ---------------------------------------------------------------------------
BAND_TITLES = [("<=10", "RSI 10以下"), ("10-15", "RSI 10〜15"), ("15-20", "RSI 15〜20")]
SNAPSHOT_START = "<!-- SEO_SNAPSHOT_START -->"
SNAPSHOT_END = "<!-- SEO_SNAPSHOT_END -->"


def write_sitemap(report_date):
    rows = [
        (SITE_URL, report_date, "daily", "1.0"),
        (SITE_URL + "about.html", report_date, "monthly", "0.6"),
    ]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod, freq, prio in rows:
        lines.append("  <url>")
        lines.append(f"    <loc>{loc}</loc>")
        lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append(f"    <changefreq>{freq}</changefreq>")
        lines.append(f"    <priority>{prio}</priority>")
        lines.append("  </url>")
    lines.append("</urlset>")
    with open(SITEMAP_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"  sitemap.xml を生成 (lastmod={report_date})")


def _fmt_num(v, digits=0):
    if v is None:
        return "-"
    return f"{v:,.{digits}f}"


def update_seo_snapshot(stocks, report_date, generated_at):
    if not os.path.exists(INDEX_PATH):
        print("  [warn] index.html がないためスナップショットをスキップ", file=sys.stderr)
        return
    with open(INDEX_PATH, encoding="utf-8") as f:
        page = f.read()
    if SNAPSHOT_START not in page or SNAPSHOT_END not in page:
        print("  [warn] スナップショットのマーカーがないためスキップ", file=sys.stderr)
        return

    by_band = {k: [] for k, _ in BAND_TITLES}
    for st in stocks:
        by_band.setdefault(st["band"], []).append(st)
    summary = "／".join(f"{title} {len(by_band.get(key, []))}銘柄" for key, title in BAND_TITLES)

    parts = ['<section class="seo-snapshot">']
    parts.append(f"<h2>{report_date} のレポート（RSI 20以下 全{len(stocks)}銘柄）</h2>")
    gen_str = generated_at.replace("T", " ")[:16]
    parts.append(f"<p>生成時刻: {gen_str}（JST）。{html.escape(summary)}。"
                 "リスクバッジは財務指標とJPX監理銘柄リストによるルールベース判定、"
                 "形状バッジは日足終値からの機械判定です。</p>")
    for key, title in BAND_TITLES:
        rows = by_band.get(key, [])
        if not rows:
            continue
        parts.append(f"<h3>{html.escape(title)}（{len(rows)}銘柄）</h3>")
        parts.append("<table><thead><tr>"
                     "<th>コード</th><th>銘柄名</th><th class=\"num\">RSI</th>"
                     "<th class=\"num\">終値（円）</th><th class=\"num\">前日比（%）</th>"
                     "<th class=\"num\">出来高</th><th>リスク</th><th>形状</th>"
                     "</tr></thead><tbody>")
        for st in rows:
            chg = st.get("change")
            chg_str = f"{chg:+.2f}" if chg is not None else "-"
            risk_label = (st.get("risk") or {}).get("label") or "-"
            shape_label = (st.get("shape") or {}).get("label") or "データなし"
            parts.append(
                "<tr>"
                f"<td>{html.escape(str(st['code']))}</td>"
                f"<td>{html.escape(str(st['name']))}</td>"
                f"<td class=\"num\">{_fmt_num(st.get('rsi'), 1)}</td>"
                f"<td class=\"num\">{_fmt_num(st.get('close'))}</td>"
                f"<td class=\"num\">{chg_str}</td>"
                f"<td class=\"num\">{_fmt_num(st.get('volume'))}</td>"
                f"<td>{html.escape(risk_label)}</td>"
                f"<td>{html.escape(shape_label)}</td>"
                "</tr>")
        parts.append("</tbody></table>")
    parts.append("</section>")
    snapshot = "\n    ".join(parts)

    head, rest = page.split(SNAPSHOT_START, 1)
    _, tail = rest.split(SNAPSHOT_END, 1)
    new_page = head + SNAPSHOT_START + "\n    " + snapshot + "\n    " + SNAPSHOT_END + tail
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        f.write(new_page)
    print(f"  index.html にSEOスナップショットを埋め込み ({len(stocks)}銘柄)")


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    print("スクリーニング取得中...")
    screened = fetch_screen()
    print(f"  RSI<=20: {len(screened)}銘柄")

    stocks, daily_by_code = [], {}
    latest_dates = []
    for s in screened:
        code = s["name"]
        daily_full = fetch_history(code, "1y", "1d")
        time.sleep(0.1)
        weekly_full = fetch_history(code, "2y", "1wk")
        time.sleep(0.1)
        daily = daily_full[-130:]
        weekly = weekly_full[-104:]
        daily_by_code[code] = daily_full
        if daily_full:
            latest_dates.append(daily_full[-1][0])
        name = (s.get("description") or code).replace("Ｐ−", "").replace("Ｇ−", "").replace("Ｓ−", "")
        stocks.append({
            "code": code, "name": name,
            "close": s.get("close"), "change": round(s["change"], 2) if s.get("change") is not None else None,
            "rsi": round(s["RSI"], 1) if s.get("RSI") is not None else None,
            "volume": s.get("volume"), "market_cap": s.get("market_cap_basic"),
            "band": band_of(s["RSI"]) if s.get("RSI") is not None else "15-20",
            "risk": judge_risk(s),
            "shape": judge_shape(daily_full),
            "daily": [[d, c, v] for d, c, v in daily],
            "weekly": [[d, c] for d, c, _ in weekly],
        })
        print(f"  {code} {name}: daily={len(daily)} weekly={len(weekly)} shape={(stocks[-1]['shape'] or {}).get('label')}")

    report_date = max(latest_dates) if latest_dates else datetime.now(JST).date().isoformat()
    today = date.fromisoformat(report_date)

    # history.json に本日分を追記 (同一 code+date は重複させない)
    history = load_history()
    seen = {(e["code"], e["date"]) for e in history["entries"]}
    for st in stocks:
        key = (st["code"], report_date)
        if key not in seen and st["close"] is not None:
            history["entries"].append({
                "code": st["code"], "name": st["name"], "date": report_date,
                "close": st["close"], "rsi": st["rsi"],
            })
            seen.add(key)
    history["entries"].sort(key=lambda x: (x["date"], x["code"]))
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=1)

    rebounds, tracking_count = compute_rebounds(history, daily_by_code, today)

    out = {
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "report_date": report_date,
        "count": len(stocks),
        "stocks": stocks,
        "rebounds": rebounds,
        "tracking_count": tracking_count,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    write_sitemap(report_date)
    update_seo_snapshot(stocks, report_date, out["generated_at"])
    print(f"完了: data.json ({len(stocks)}銘柄, 反発記録 {len(rebounds)}件, 追跡中 {tracking_count}銘柄, report_date={report_date})")


if __name__ == "__main__":
    main()
