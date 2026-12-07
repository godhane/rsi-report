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
import re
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
REPORT_DIR = os.path.join(ROOT, "report")
ARCHIVES_PATH = os.path.join(DATA_DIR, "archives.json")

# Google Analytics 4 の測定ID (例: "G-XXXXXXXXXX")。空文字なら GA は無効。
# ID を取得したらここに入れて再実行すれば、全ページに計測タグが入る。
GA_ID = "G-H7MF8HDYBN"


def ga_snippet():
    """GA_ID が設定されていれば gtag.js スニペット、なければ空文字を返す。"""
    if not GA_ID:
        return ""
    return (
        f'<script async src="https://www.googletagmanager.com/gtag/js?id={GA_ID}"></script>\n'
        "<script>\n"
        "window.dataLayer = window.dataLayer || [];\n"
        "function gtag(){dataLayer.push(arguments);}\n"
        "gtag('js', new Date());\n"
        f"gtag('config', '{GA_ID}');\n"
        "</script>"
    )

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


def attach_rebound_series(rebounds, stocks):
    """リバウンド銘柄に日足/週足チャート用の価格履歴 (series) を付ける。

    対象は rebounds に載る銘柄のみ (追跡中の全銘柄には広げない)。
    当日のスクリーニングに含まれる銘柄は取得済みの series を再利用し、
    それ以外は Yahoo Finance から取得する。履歴が取れない銘柄
    (名証単独上場など) には series を付けず、フロント側で
    「データなし」と表示させる。
    形式はメイン銘柄と同じ: daily=[date, close, volume] / weekly=[date, close]。
    """
    by_code = {st["code"]: st for st in stocks}
    for r in rebounds:
        code = r["code"]
        st = by_code.get(code)
        if st and st.get("daily"):
            r["daily"] = st["daily"]
            r["weekly"] = st.get("weekly") or []
            continue
        daily_full = fetch_history(code, "1y", "1d")
        time.sleep(0.1)
        weekly_full = fetch_history(code, "2y", "1wk")
        time.sleep(0.1)
        if len(daily_full) > 1:
            r["daily"] = [[d, c, v] for d, c, v in daily_full[-130:]]
            r["weekly"] = [[d, c] for d, c, _ in weekly_full[-104:]]
            print(f"  リバウンド {code} {r['name']}: daily={len(r['daily'])} weekly={len(r['weekly'])}")
        else:
            print(f"  [warn] リバウンド銘柄 {code} {r['name']} の価格履歴を取得できませんでした", file=sys.stderr)


# ---------------------------------------------------------------------------
# SEO: sitemap.xml 生成と index.html への静的スナップショット埋め込み
# (JSを実行しない検索/AIクローラーでも銘柄一覧を読めるようにする)
# ---------------------------------------------------------------------------
BAND_TITLES = [
    ("<=10", "RSI 10以下の銘柄"),
    ("10-15", "RSI 10〜15の銘柄"),
    ("15-20", "RSI 15〜20の銘柄"),
]
SNAPSHOT_START = "<!-- SEO_SNAPSHOT_START -->"
SNAPSHOT_END = "<!-- SEO_SNAPSHOT_END -->"
SUMMARY_START = "<!-- SUMMARY_START -->"
SUMMARY_END = "<!-- SUMMARY_END -->"


def _band_count_summary(by_band):
    labels = {"<=10": "RSI 10以下", "10-15": "RSI 10〜15", "15-20": "RSI 15〜20"}
    return "／".join(
        f"{labels[key]} {len(by_band.get(key, []))}銘柄" for key, _ in BAND_TITLES
    )


def _previous_report_codes(report_date, history):
    """前営業日の最終レポート銘柄コードを返す。

    history.json は同日内の複数実行で銘柄が累積するため、最終リストの
    正本として archives.json の codes、次に日別アーカイブHTMLを優先する。
    どちらも無い場合だけ history.json の当該日エントリへフォールバックする。
    """
    archives = [e for e in load_archives() if e.get("date") and e["date"] < report_date]
    if archives:
        previous = max(archives, key=lambda e: e["date"])
        previous_date = previous["date"]
        codes = previous.get("codes")
        if isinstance(codes, list) and codes:
            return previous_date, {str(code) for code in codes}
        archive_path = os.path.join(REPORT_DIR, f"{previous_date}.html")
        if os.path.exists(archive_path):
            with open(archive_path, encoding="utf-8") as f:
                codes = re.findall(r"<tr><td>([^<]+)</td>", f.read())
            if codes:
                return previous_date, set(codes)
    else:
        previous_date = None

    entries = (history or {}).get("entries", [])
    previous_dates = sorted({e.get("date") for e in entries if e.get("date") and e["date"] < report_date})
    if not previous_dates:
        return None, set()
    previous_date = previous_date or previous_dates[-1]
    return previous_date, {e["code"] for e in entries if e.get("date") == previous_date}


def build_daily_summary(stocks, report_date, history):
    """検索・AI引用向けに、その日の結果を1段落で答える要約文を作る。"""
    jp_date = _jp_date(report_date)
    if not stocks:
        return f"{jp_date}、RSI(14)が20以下の日本株はありませんでした。"

    sentences = [f"{jp_date}、RSI(14)が20以下の日本株は{len(stocks)}銘柄。"]

    rsi_values = [st["rsi"] for st in stocks if st.get("rsi") is not None]
    if rsi_values:
        lowest = min(rsi_values)
        lowest_stocks = [st for st in stocks if st.get("rsi") == lowest]
        names = "、".join(str(st["name"]) for st in lowest_stocks)
        if len(lowest_stocks) == 1:
            sentences.append(f"最もRSIが低いのは{names}（RSI {lowest:.1f}）。")
        else:
            sentences.append(f"最もRSIが低いのは{names}（いずれもRSI {lowest:.1f}）。")

    le10_count = sum(1 for st in stocks if st.get("band") == "<=10")
    sentences.append(f"RSI10以下は{le10_count}銘柄。")

    previous_date, previous_codes = _previous_report_codes(report_date, history)
    if previous_date and previous_codes:
        current_codes = {st["code"] for st in stocks}
        diff = len(current_codes) - len(previous_codes)
        previous_label = _jp_date(previous_date)
        if diff > 0:
            comparison = f"前営業日（{previous_label}）比で{diff}銘柄増え"
        elif diff < 0:
            comparison = f"前営業日（{previous_label}）比で{abs(diff)}銘柄減り"
        else:
            comparison = f"前営業日（{previous_label}）と同数で"

        new_stocks = [st for st in stocks if st["code"] not in previous_codes]
        if new_stocks:
            shown = new_stocks[:5]
            names = "、".join(str(st["name"]) for st in shown)
            if len(new_stocks) > len(shown):
                names += f"など{len(new_stocks)}銘柄"
            sentences.append(f"{comparison}、新たに加わったのは{names}。")
        else:
            sentences.append(f"{comparison}、新たに加わった銘柄はありません。")

    return "".join(sentences)


def update_daily_summary(summary_text):
    """通常表示でも見える位置に、要約文を冪等に埋め込む。"""
    if not os.path.exists(INDEX_PATH):
        print("  [warn] index.html がないため本日の要約をスキップ", file=sys.stderr)
        return
    with open(INDEX_PATH, encoding="utf-8") as f:
        page = f.read()
    if SUMMARY_START not in page or SUMMARY_END not in page:
        print("  [warn] 本日の要約マーカーがないためスキップ", file=sys.stderr)
        return

    section = (
        '<section class="daily-summary">\n'
        "    <h2>本日の要約</h2>\n"
        f"    <p>{html.escape(summary_text)}</p>\n"
        "  </section>"
    )
    head, rest = page.split(SUMMARY_START, 1)
    _, tail = rest.split(SUMMARY_END, 1)
    new_page = head + SUMMARY_START + "\n  " + section + "\n  " + SUMMARY_END + tail
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        f.write(new_page)
    print("  index.html に本日の要約を埋め込み")


def write_sitemap(report_date):
    rows = [
        (SITE_URL, report_date, "daily", "1.0"),
        (SITE_URL + "about.html", report_date, "monthly", "0.6"),
        (SITE_URL + "report/", report_date, "daily", "0.7"),
    ]
    for entry in load_archives():
        d = entry["date"]
        rows.append((SITE_URL + f"report/{d}.html", d, "monthly", "0.5"))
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


def _band_tables_html(stocks):
    """帯ごとの銘柄表 (HTML断片のリスト) を返す。SEOスナップショットと
    アーカイブページで共用する。"""
    by_band = {k: [] for k, _ in BAND_TITLES}
    for st in stocks:
        by_band.setdefault(st["band"], []).append(st)
    parts = []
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
    return parts


def update_seo_snapshot(stocks, report_date, generated_at, summary_text=""):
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
    summary = _band_count_summary(by_band)

    parts = ['<section class="seo-snapshot">']
    parts.append(f"<h2>{report_date} のレポート（RSI 20以下 全{len(stocks)}銘柄）</h2>")
    if summary_text:
        parts.append(f"<p>{html.escape(summary_text)}</p>")
    gen_str = generated_at.replace("T", " ")[:16]
    parts.append(f"<p>生成時刻: {gen_str}（JST）。{html.escape(summary)}。"
                 "リスクバッジは財務指標とJPX監理銘柄リストによるルールベース判定、"
                 "形状バッジは日足終値からの機械判定です。</p>")
    parts.extend(_band_tables_html(stocks))
    parts.append("</section>")
    snapshot = "\n    ".join(parts)

    head, rest = page.split(SNAPSHOT_START, 1)
    _, tail = rest.split(SNAPSHOT_END, 1)
    new_page = head + SNAPSHOT_START + "\n    " + snapshot + "\n    " + SNAPSHOT_END + tail
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        f.write(new_page)
    print(f"  index.html にSEOスナップショットを埋め込み ({len(stocks)}銘柄)")


# ---------------------------------------------------------------------------
# 日別アーカイブページ (report/<date>.html と report/index.html)
# 過去レポートを静的ページとして蓄積し、検索/AIクローラーの入口を増やす。
# ---------------------------------------------------------------------------
def _jp_date(iso):
    d = date.fromisoformat(iso)
    return f"{d.year}年{d.month}月{d.day}日"


def _page_head(title, description, canonical):
    """アーカイブ系ページ共通の <head>。ga_snippet() は空なら何も出ない。"""
    ga = ga_snippet()
    ga_block = ga + "\n" if ga else ""
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(description)}">
<link rel="canonical" href="{canonical}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+JP:wght@400;500;700;900&family=Noto+Sans+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../styles.css">
{ga_block}</head>"""


def write_archive_page(report_date, stocks):
    os.makedirs(REPORT_DIR, exist_ok=True)
    jp = _jp_date(report_date)
    title = f"{jp}のRSIレポート | RSI(14)20以下の日本株一覧"
    desc = (f"{jp}のRSIレポート。日本株の日足RSI(14)が20以下の銘柄 全{len(stocks)}銘柄を、"
            "リスクバッジ・チャート形状バッジつきで掲載するアーカイブページです。")
    canonical = SITE_URL + f"report/{report_date}.html"

    by_band = {k: [] for k, _ in BAND_TITLES}
    for st in stocks:
        by_band.setdefault(st["band"], []).append(st)
    summary = _band_count_summary(by_band)

    parts = [_page_head(title, desc, canonical)]
    parts.append("<body>")
    parts.append('<header class="site-header">')
    parts.append("  <h1>RSIレポート</h1>")
    parts.append(f'  <p class="sub">{jp} のレポート（アーカイブ）</p>')
    parts.append("</header>")
    parts.append("<main>")
    parts.append('<section class="seo-snapshot">')
    parts.append(f"<h2>{jp} のレポート（RSI 20以下 全{len(stocks)}銘柄）</h2>")
    parts.append(f"<p>このページは {jp} のレポートのアーカイブです。{html.escape(summary)}。"
                 "リスクバッジは財務指標とJPX監理銘柄リストによるルールベース判定、"
                 "形状バッジは日足終値からの機械判定です。"
                 "最新のレポートは<a href=\"../\">トップページ</a>をご覧ください。</p>")
    parts.extend(_band_tables_html(stocks))
    parts.append("</section>")
    parts.append('<p class="note"><a href="../">トップページ（最新のレポート）</a> ／ '
                 '<a href="index.html">アーカイブ一覧</a></p>')
    parts.append("</main>")
    parts.append("</body>")
    parts.append("</html>")
    path = os.path.join(REPORT_DIR, f"{report_date}.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts) + "\n")
    print(f"  report/{report_date}.html を生成 ({len(stocks)}銘柄)")


def load_archives():
    if os.path.exists(ARCHIVES_PATH):
        with open(ARCHIVES_PATH, encoding="utf-8") as f:
            return json.load(f)
    return []


def update_archives(report_date, count, codes=None):
    """archives.json に当日エントリを追加/更新し、日付降順に保つ。"""
    archives = [e for e in load_archives() if e.get("date") != report_date]
    entry = {"date": report_date, "count": count}
    if codes is not None:
        entry["codes"] = [str(code) for code in codes]
    archives.append(entry)
    archives.sort(key=lambda x: x["date"], reverse=True)
    with open(ARCHIVES_PATH, "w", encoding="utf-8") as f:
        json.dump(archives, f, ensure_ascii=False, indent=1)
    print(f"  archives.json を更新 (全{len(archives)}日分)")
    return archives


def update_archive_index():
    archives = load_archives()
    title = "RSIレポート アーカイブ | 過去のレポート一覧"
    desc = ("RSIレポートの日別アーカイブ一覧。日本株の日足RSI(14)が20以下だった銘柄を"
            "日ごとに静的ページで掲載しています。")
    canonical = SITE_URL + "report/"
    parts = [_page_head(title, desc, canonical)]
    parts.append("<body>")
    parts.append('<header class="site-header">')
    parts.append("  <h1>RSIレポート</h1>")
    parts.append('  <p class="sub">過去のレポート（日別アーカイブ）</p>')
    parts.append("</header>")
    parts.append("<main>")
    parts.append('<section class="article">')
    parts.append("<h2>アーカイブ一覧</h2>")
    parts.append("<p>日付を選ぶと、その日のRSI(14) 20以下の銘柄一覧（アーカイブ）を表示します。"
                 "最新のレポートは<a href=\"../\">トップページ</a>をご覧ください。</p>")
    parts.append("<ul>")
    for e in archives:
        parts.append(f'<li><a href="{e["date"]}.html">{_jp_date(e["date"])} のレポート</a>'
                     f'（全{e["count"]}銘柄）</li>')
    parts.append("</ul>")
    parts.append("</section>")
    parts.append('<p class="note"><a href="../">トップページ（最新のレポート）</a></p>')
    parts.append("</main>")
    parts.append("</body>")
    parts.append("</html>")
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts) + "\n")
    print(f"  report/index.html を生成 ({len(archives)}日分)")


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
    attach_rebound_series(rebounds, stocks)
    summary_text = build_daily_summary(stocks, report_date, history)

    out = {
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "report_date": report_date,
        "summary": summary_text,
        "count": len(stocks),
        "stocks": stocks,
        "rebounds": rebounds,
        "tracking_count": tracking_count,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    write_archive_page(report_date, stocks)
    update_archives(report_date, len(stocks), [st["code"] for st in stocks])
    update_archive_index()
    write_sitemap(report_date)
    update_daily_summary(summary_text)
    update_seo_snapshot(stocks, report_date, out["generated_at"], summary_text)
    print(f"完了: data.json ({len(stocks)}銘柄, 反発記録 {len(rebounds)}件, 追跡中 {tracking_count}銘柄, report_date={report_date})")


if __name__ == "__main__":
    main()
