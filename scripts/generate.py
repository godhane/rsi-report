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
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")
OUT_PATH = os.path.join(DATA_DIR, "data.json")
INDEX_PATH = os.path.join(ROOT, "index.html")
ABOUT_PATH = os.path.join(ROOT, "about.html")
STATS_PATH = os.path.join(ROOT, "stats.html")
SITEMAP_PATH = os.path.join(ROOT, "sitemap.xml")
SITE_URL = "https://godhane.github.io/rsi-report/"
REPORT_DIR = os.path.join(ROOT, "report")
ARCHIVES_PATH = os.path.join(DATA_DIR, "archives.json")
PROFILES_PATH = os.path.join(DATA_DIR, "profiles.json")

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
    "sector", "industry", "number_of_employees", "exchange",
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
# 企業概要 (詳細パネル用)
# 事業内容の短文は日本語Wikipediaの冒頭1文、取れない銘柄は業種ベースの一文。
# 取得結果は data/profiles.json にキャッシュし、既存分は再取得しない。
# ---------------------------------------------------------------------------
SECTOR_JA = {
    "Commercial Services": "商業サービス",
    "Communications": "通信",
    "Consumer Durables": "耐久消費財",
    "Consumer Non-Durables": "非耐久消費財",
    "Consumer Services": "消費者サービス",
    "Distribution Services": "流通サービス",
    "Electronic Technology": "電子技術",
    "Energy Minerals": "エネルギー鉱物",
    "Finance": "金融",
    "Government": "政府",
    "Health Services": "ヘルスケアサービス",
    "Health Technology": "ヘルステクノロジー",
    "Industrial Services": "産業サービス",
    "Miscellaneous": "その他",
    "Non-Energy Minerals": "非エネルギー鉱物",
    "Process Industries": "プロセス産業",
    "Producer Manufacturing": "製造業",
    "Retail Trade": "小売",
    "Technology Services": "テクノロジーサービス",
    "Transportation": "運輸",
    "Utilities": "公益事業",
}

INDUSTRY_JA = {
    "Advertising": "広告",
    "Aerospace & Defense": "航空宇宙・防衛",
    "Agricultural Commodities/Milling": "農産物・製粉",
    "Air Freight/Couriers": "航空貨物・宅配",
    "Airlines": "航空",
    "Aluminum": "アルミニウム",
    "Apparel/Footwear": "衣料・履物",
    "Apparel/Footwear Retail": "衣料品小売",
    "Auto Parts: OEM": "自動車部品",
    "Beverages: Alcoholic": "酒類",
    "Beverages: Non-Alcoholic": "清涼飲料",
    "Biotechnology": "バイオテクノロジー",
    "Broadcasting": "放送",
    "Building Products": "建築資材",
    "Cable/Satellite TV": "ケーブル・衛星放送",
    "Casinos/Gaming": "カジノ・ゲーム",
    "Catalog/Specialty Distribution": "カタログ・専門流通",
    "Chemicals: Agricultural": "農業化学",
    "Chemicals: Major Diversified": "総合化学",
    "Chemicals: Specialty": "特殊化学",
    "Coal": "石炭",
    "Computer Communications": "コンピュータ通信",
    "Computer Peripherals": "コンピュータ周辺機器",
    "Computer Processing Hardware": "コンピュータ処理機器",
    "Construction Materials": "建設資材",
    "Consumer Electronics": "家電",
    "Containers/Packaging": "容器・包装",
    "Contract Drilling": "掘削請負",
    "Data Processing Services": "データ処理サービス",
    "Department Stores": "百貨店",
    "Discount Stores": "ディスカウントストア",
    "Diversified Commercial Services": "総合商業サービス",
    "Drugstore Chains": "ドラッグストア",
    "Educational Services": "教育サービス",
    "Electric Utilities": "電力",
    "Electrical Products": "電気製品",
    "Electronic Components": "電子部品",
    "Electronic Equipment/Instruments": "電子機器・計測",
    "Electronic Production Equipment": "電子製造装置",
    "Electronics Distributors": "電子部品卸売",
    "Electronics/Appliance Stores": "家電量販",
    "Engineering & Construction": "建設・エンジニアリング",
    "Environmental Services": "環境サービス",
    "Finance/Rental/Leasing": "金融・リース",
    "Financial Conglomerates": "金融コングロマリット",
    "Financial Publishing/Services": "金融情報サービス",
    "Food Distributors": "食品卸売",
    "Food Retail": "食品小売",
    "Food: Major Diversified": "総合食品",
    "Food: Meat/Fish/Dairy": "食肉・水産・乳製品",
    "Food: Specialty/Candy": "食品・菓子",
    "Forest Products": "林産物",
    "Gas Distributors": "ガス",
    "Home Furnishings": "家具・インテリア",
    "Home Improvement Chains": "ホームセンター",
    "Homebuilding": "住宅建設",
    "Hospitals/Nursing Management": "病院・介護",
    "Hotels/Resorts/Cruise lines": "ホテル・リゾート",
    "Household/Personal Care": "日用品・パーソナルケア",
    "Industrial Conglomerates": "複合企業",
    "Industrial Machinery": "産業機械",
    "Information Technology Services": "ITサービス",
    "Insurance Brokers/Services": "保険代理・サービス",
    "Integrated Oil": "石油総合",
    "Internet Retail": "ネット小売",
    "Internet Software/Services": "インターネットサービス",
    "Investment Banks/Brokers": "証券",
    "Investment Managers": "資産運用",
    "Investment Trusts/Mutual Funds": "投資信託",
    "Life/Health Insurance": "生命・医療保険",
    "Major Banks": "大手銀行",
    "Marine Shipping": "海運",
    "Media Conglomerates": "メディア複合",
    "Medical Distributors": "医療卸売",
    "Medical Specialties": "医療機器・用品",
    "Medical/Nursing Services": "医療・介護サービス",
    "Metal Fabrication": "金属加工",
    "Miscellaneous Commercial Services": "その他商業サービス",
    "Miscellaneous Manufacturing": "その他製造",
    "Motor Vehicles": "自動車",
    "Movies/Entertainment": "映画・エンタメ",
    "Multi-Line Insurance": "損害保険総合",
    "Office Equipment/Supplies": "オフィス機器",
    "Oil & Gas Pipelines": "石油・ガスパイプライン",
    "Oil & Gas Production": "石油・ガス生産",
    "Oil Refining/Marketing": "石油精製・販売",
    "Other Consumer Services": "その他消費者サービス",
    "Other Metals/Minerals": "その他金属・鉱物",
    "Other Transportation": "その他運輸",
    "Packaged Software": "パッケージソフト",
    "Personnel Services": "人材サービス",
    "Pharmaceuticals: Generic": "ジェネリック医薬品",
    "Pharmaceuticals: Major": "大手製薬",
    "Pharmaceuticals: Other": "その他医薬品",
    "Precious Metals": "貴金属",
    "Professional Services": "専門サービス",
    "Property/Casualty Insurance": "損害保険",
    "Publishing": "出版",
    "Pulp & Paper": "紙・パルプ",
    "Railroads": "鉄道",
    "Real Estate Development": "不動産開発",
    "Real Estate Investment Trusts": "不動産投資信託（REIT）",
    "Recreational Products": "レジャー用品",
    "Regional Banks": "地方銀行",
    "Restaurants": "飲食店",
    "Savings Banks": "貯蓄銀行",
    "Semiconductor Equipment": "半導体製造装置",
    "Semiconductors": "半導体",
    "Services to the Health Industry": "医療関連サービス",
    "Specialty Insurance": "専門保険",
    "Specialty Stores": "専門店",
    "Specialty Telecommunications": "専門通信",
    "Steel": "鉄鋼",
    "Telecommunications Equipment": "通信機器",
    "Textiles": "繊維",
    "Tobacco": "たばこ",
    "Tools & Hardware": "工具・金物",
    "Trucking": "トラック運送",
    "Trucks/Construction/Farm Machinery": "トラック・建設・農業機械",
    "Wholesale Distributors": "卸売",
    "Wireless Telecommunications": "無線通信",
}

WIKI_UA = {"User-Agent": "RSIReport/1.0 (https://godhane.github.io/rsi-report/; stock screening site)",
           "Accept": "application/json"}
COMPANY_KEYWORDS = ["株式会社", "会社", "本社", "企業", "メーカー", "法人", "銀行", "証券", "保険", "運営", "事業"]


def market_label(s):
    """市場区分の表示名。銘柄名の市場プレフィックス（Ｐ−等）があれば優先する。"""
    desc = s.get("description") or ""
    for prefix, label in (("Ｐ−", "東証プライム"), ("Ｓ−", "東証スタンダード"),
                          ("Ｇ−", "東証グロース"), ("P-", "東証プライム"),
                          ("S-", "東証スタンダード"), ("G-", "東証グロース")):
        if desc.startswith(prefix):
            return label
    return {"TSE": "東証", "NAG": "名証", "FSE": "福証", "SSE": "札証"}.get(
        s.get("exchange"), s.get("exchange"))


def _wiki_get(url):
    """Wikipedia JSON取得。戻り値 (data|None, err) err は None/'notfound'/'error'。"""
    req = urllib.request.Request(url, headers=WIKI_UA)
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        return None, "notfound" if e.code == 404 else "error"
    except Exception:
        return None, "error"


def _first_sentence(extract):
    text = re.sub(r"\[\d+\]", "", re.sub(r"\s+", " ", extract or "")).strip()
    if not text:
        return None
    idx = text.find("。")
    sent = text[:idx + 1] if idx >= 0 else text
    if len(sent) > 90:
        sent = sent[:90].rstrip("、") + "…"
    return sent


def _name_variants(name):
    """記事照合用の銘柄名バリアント（全半角・接尾辞の揺れを吸収する）。"""
    n = unicodedata.normalize("NFKC", str(name)).strip()
    core = re.sub(r"^(株式会社|有限会社)", "", n)
    core = re.sub(r"(株式会社|ホールディングス|コーポレーション)$", "", core)
    variants = {n, core, core.rstrip("Jj"), core.replace("・", ""),
                core.replace("&", "＆"), core.replace("＆", "&")}
    if n.endswith("J"):
        variants.add(n[:-1] + "ジャパン")  # 例: イーエムネットJ → イーエムネットジャパン
    return {v for v in variants if len(v) >= 2}


def _is_company_sentence(sent, variants):
    """文の主語がその会社自体かを判定する（同名の別対象の誤取得防止）。

    「ガーラ湯沢スキー場は…」のような別対象の文は、銘柄名の直後に
    別の語が続くため主語パターンに一致せず棄却される。
    """
    if not any(k in sent for k in COMPANY_KEYWORDS):
        return False
    for v in sorted(variants, key=len, reverse=True):
        pat = r"^(株式会社)?" + re.escape(v) + r"(株式会社)?(（[^）]*）)?\s*は"
        if re.match(pat, sent):
            return True
    return False


def _wiki_sentence_from_title(title, variants):
    """記事タイトルから企業概要の1文を取る。戻り値 (sentence|None, err)。"""
    url = "https://ja.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title, safe="")
    data, err = _wiki_get(url)
    if err or not data:
        return None, err
    if data.get("type") == "disambiguation":
        return None, None
    sent = _first_sentence(data.get("extract"))
    if not sent:
        return None, None
    # 誤取得防止: 文の主語がその会社自体であること
    if not _is_company_sentence(sent, variants):
        return None, None
    return sent, None


def fetch_wiki_summary(name):
    """銘柄名からWikipediaの企業概要1文を探す。

    戻り値 (sentence|None, status)。status は 'ok'/'notfound'/'error'。
    ネットワーク起因の失敗は 'error' としてキャッシュせず次回再試行する。
    """
    nfkc = unicodedata.normalize("NFKC", str(name)).strip()
    variants = _name_variants(name)
    saw_error = False

    candidates = []
    core = sorted(variants, key=len, reverse=True)[0] if variants else nfkc
    for t in (name, f"{name}株式会社", f"株式会社{name}", nfkc, f"{nfkc}株式会社",
              f"株式会社{nfkc}", f"{nfkc} (企業)", f"{core} (企業)"):
        if t and t not in candidates:
            candidates.append(t)
    for title in candidates:
        sent, err = _wiki_sentence_from_title(title, variants)
        time.sleep(0.15)
        if sent:
            return sent, "ok"
        if err == "error":
            saw_error = True

    # 曖昧さ回避や表記揺れ対策: 検索APIで企業記事を探す
    for query in (f"{nfkc} 株式会社", f"{nfkc} 企業"):
        url = ("https://ja.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=5&srsearch="
               + urllib.parse.quote(query, safe=""))
        data, err = _wiki_get(url)
        time.sleep(0.15)
        if err == "error":
            saw_error = True
            continue
        results = ((data or {}).get("query") or {}).get("search") or []
        for item in results:
            sent, err = _wiki_sentence_from_title(item.get("title") or "", variants)
            time.sleep(0.15)
            if sent:
                return sent, "ok"
            if err == "error":
                saw_error = True
        if results:
            break
    return None, "error" if saw_error else "notfound"


def _fallback_summary(sector_ja, industry_ja):
    if industry_ja and sector_ja:
        return f"業種：{industry_ja}（セクター：{sector_ja}）"
    if industry_ja:
        return f"業種：{industry_ja}"
    if sector_ja:
        return f"セクター：{sector_ja}"
    return None


def load_profiles():
    if os.path.exists(PROFILES_PATH):
        with open(PROFILES_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def attach_profiles(stocks):
    """各銘柄に企業概要 (profile) を付ける。Wikipedia取得分はキャッシュする。"""
    profiles = load_profiles()
    fetched = wiki_n = fallback_n = 0
    for st in stocks:
        code = str(st["code"])
        sector_raw = st.pop("_sector", None)
        industry_raw = st.pop("_industry", None)
        employees = st.pop("_employees", None)
        exchange = st.pop("_exchange", None)
        market = st.pop("_market", None)
        sector_ja = SECTOR_JA.get(sector_raw, sector_raw)
        industry_ja = INDUSTRY_JA.get(industry_raw, industry_raw)

        cached = profiles.get(code) or {}
        summary = cached.get("summary")
        source = cached.get("source")
        if not summary:
            fetched += 1
            sentence, status = fetch_wiki_summary(st["name"])
            if sentence:
                summary, source = sentence, "wiki"
            else:
                summary, source = _fallback_summary(sector_ja, industry_ja), "fallback"
            if status != "error":
                profiles[code] = {"summary": summary, "source": source}
            else:
                print(f"  [warn] 企業概要の取得に失敗 {code} {st['name']}（次回再試行）", file=sys.stderr)
        # メタ情報は毎回のスクリーニング値で更新する（概要文はキャッシュ優先）
        if code in profiles:
            profiles[code].update({"sector": sector_ja, "industry": industry_ja,
                                   "employees": employees, "exchange": exchange, "market": market})
        if summary:
            if source == "wiki":
                wiki_n += 1
            else:
                fallback_n += 1
            st["profile"] = {"summary": summary, "industry": industry_ja, "sector": sector_ja,
                             "market": market, "employees": employees, "source": source}
        else:
            st["profile"] = None
    with open(PROFILES_PATH, "w", encoding="utf-8") as f:
        json.dump(profiles, f, ensure_ascii=False, indent=1)
    print(f"  企業概要: Wikipedia {wiki_n}件 / 業種フォールバック {fallback_n}件"
          f"（今回の新規取得 {fetched}件、キャッシュ {len(profiles)}件）")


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
ABOUT_SUMMARY_START = "<!-- ABOUT_SUMMARY_START -->"
ABOUT_SUMMARY_END = "<!-- ABOUT_SUMMARY_END -->"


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


def _codes_by_date(report_date, current_codes, history):
    """日付 -> その日の最終レポート銘柄コード集合 を作る。

    アーカイブ（archives.json の codes、無ければ日別アーカイブHTML）を正本とし、
    アーカイブに無い日（アーカイブ開始前など）は history.json のその日の銘柄で補う。
    当日分は現在のスクリーニング結果を使う。
    """
    by_date = {}
    for entry in load_archives():
        d = entry.get("date")
        if not d or d >= report_date:
            continue
        codes = entry.get("codes")
        if isinstance(codes, list) and codes:
            by_date[d] = {str(code) for code in codes}
            continue
        archive_path = os.path.join(REPORT_DIR, f"{d}.html")
        if os.path.exists(archive_path):
            with open(archive_path, encoding="utf-8") as f:
                found = re.findall(r"<tr><td>([^<]+)</td>", f.read())
            if found:
                by_date[d] = set(found)
    hist_by_date = {}
    for e in (history or {}).get("entries", []):
        d = e.get("date")
        if d and d < report_date:
            hist_by_date.setdefault(d, set()).add(e["code"])
    for d, codes in hist_by_date.items():
        by_date.setdefault(d, codes)
    by_date[report_date] = {str(code) for code in current_codes}
    return by_date


def compute_ranked_in(stocks, report_date, history):
    """各銘柄のランクイン日（現在の連続掲載の開始日）と isNew を付ける。

    レポート日から日付を遡り、連続して掲載されている最古の日をランクイン日とする。
    アーカイブ開始前まで連続している銘柄は history.json の記録で遡る。
    前日以前の記録が一切ない場合は新規とは判定しない（isNew=false）。
    """
    by_date = _codes_by_date(report_date, [st["code"] for st in stocks], history)
    dates = sorted(by_date)
    idx = dates.index(report_date)
    for st in stocks:
        code = str(st["code"])
        ranked = None
        i = idx
        while i >= 0 and code in by_date[dates[i]]:
            ranked = dates[i]
            i -= 1
        st["rankedIn"] = ranked
        # 連続掲載日数: ランクイン当日を1日目とするカレンダー日数
        st["daysListed"] = (
            (date.fromisoformat(report_date) - date.fromisoformat(ranked)).days + 1
            if ranked else None
        )
        st["isNew"] = bool(ranked == report_date and idx > 0)
    return by_date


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


def _sparkline_svg(daily, points=30):
    """日足終値のミニ折れ線（インラインSVG）を静的生成する。

    価格履歴が2点未満の銘柄は空文字を返し、呼び出し側で
    スパークラインなし表示にする（データを捏造しない）。
    """
    closes = []
    for entry in daily or []:
        if entry and len(entry) > 1 and entry[1] is not None:
            closes.append(entry[1])
    closes = closes[-points:]
    if len(closes) < 2:
        return ""
    lo, hi = min(closes), max(closes)
    w, h, pad = 120, 36, 2
    span = hi - lo
    coords = []
    for i, c in enumerate(closes):
        x = pad + (w - 2 * pad) * i / (len(closes) - 1)
        y = h / 2 if span == 0 else pad + (h - 2 * pad) * (1 - (c - lo) / span)
        coords.append(f"{x:.1f},{y:.1f}")
    trend = "down" if closes[-1] < closes[0] else "up"
    return (
        f'<svg class="spark spark-{trend}" viewBox="0 0 {w} {h}" '
        'preserveAspectRatio="none" aria-hidden="true">'
        f'<polyline points="{" ".join(coords)}"/></svg>'
    )


def build_about_card(stocks, report_date):
    """about.html 冒頭の「本日の売られすぎ銘柄」カードを作る。

    検索で about.html に着地した訪問者が、その日の結果とトップページへの
    導線を最初に目にできるようにするためのカード。RSIが低い上位5銘柄を
    銘柄カード（スパークライン・バッジつき）で並べ、数値は実データから算出する。
    """
    jp_date = _jp_date(report_date)
    if not stocks:
        summary = f"{jp_date}、RSI(14)が20以下の日本株はありませんでした。"
        return (
            '<section class="today-card">\n'
            "    <h2>本日の売られすぎ銘柄</h2>\n"
            f'    <p class="today-summary">{html.escape(summary)}</p>\n'
            '    <p class="today-cta"><a class="btn-primary" href="./">本日のRSIレポートを見る →</a></p>\n'
            "  </section>"
        )

    sentences = [f"{jp_date}、RSI(14)が20以下の日本株は{len(stocks)}銘柄。"]
    rsi_values = [st["rsi"] for st in stocks if st.get("rsi") is not None]
    if rsi_values:
        lowest = min(rsi_values)
        lowest_stocks = sorted(
            (st for st in stocks if st.get("rsi") == lowest),
            key=lambda st: str(st["code"]),
        )
        names = "、".join(str(st["name"]) for st in lowest_stocks)
        if len(lowest_stocks) == 1:
            sentences.append(f"最もRSIが低いのは{names}（RSI {lowest:.1f}）。")
        else:
            sentences.append(f"最もRSIが低いのは{names}（いずれもRSI {lowest:.1f}）。")
    summary = "".join(sentences)

    top5 = sorted(
        stocks,
        key=lambda st: (
            st.get("rsi") is None,
            st.get("rsi") if st.get("rsi") is not None else 0,
            str(st["code"]),
        ),
    )[:5]
    cards = []
    for st in top5:
        rsi = st.get("rsi")
        rsi_text = f"{rsi:.1f}" if rsi is not None else "—"
        chg = st.get("change")
        if chg is None:
            chg_html = '<span class="sc-change">-</span>'
        elif chg < 0:
            chg_html = f'<span class="sc-change down">{chg:+.2f}%</span>'
        elif chg > 0:
            chg_html = f'<span class="sc-change up">{chg:+.2f}%</span>'
        else:
            chg_html = f'<span class="sc-change">{chg:+.2f}%</span>'
        spark = _sparkline_svg(st.get("daily"))
        spark_html = spark if spark else '<div class="spark-empty">価格履歴データなし</div>'
        risk = st.get("risk") or {}
        risk_html = (
            f'<span class="badge {html.escape(str(risk.get("level") or "caution"))}">'
            f'{html.escape(str(risk.get("label") or "-"))}</span>'
        )
        shape_label = (st.get("shape") or {}).get("label")
        if shape_label:
            shape_html = f'<span class="badge shape">{html.escape(str(shape_label))}</span>'
        else:
            shape_html = '<span class="badge shape-none">データなし</span>'
        cards.append(
            '      <a class="stock-card" href="./">\n'
            f'        <span class="sc-head"><span class="sc-name">{html.escape(str(st["name"]))}</span>'
            f'<span class="sc-code">{html.escape(str(st["code"]))}</span></span>\n'
            f'        <span class="sc-rsi"><small>RSI</small> {rsi_text}</span>\n'
            f'        <span class="sc-price">{_fmt_num(st.get("close"))}円 {chg_html}</span>\n'
            f"        {spark_html}\n"
            f'        <span class="sc-badges">{risk_html}{shape_html}</span>\n'
            "      </a>"
        )
    grid = '    <div class="stock-grid">\n' + "\n".join(cards) + "\n    </div>"
    return (
        '<section class="today-card">\n'
        "    <h2>本日の売られすぎ銘柄</h2>\n"
        f'    <p class="today-summary">{html.escape(summary)}</p>\n'
        f"{grid}\n"
        f'    <p class="today-cta"><a class="btn-primary" href="./">全{len(stocks)}銘柄とチャートを見る →</a></p>\n'
        "  </section>"
    )

def update_about_card(stocks, report_date):
    """about.html 冒頭の「本日のレポート」カードを冪等に更新する。"""
    if not os.path.exists(ABOUT_PATH):
        print("  [warn] about.html がないため本日のレポートカードをスキップ", file=sys.stderr)
        return
    with open(ABOUT_PATH, encoding="utf-8") as f:
        page = f.read()
    if ABOUT_SUMMARY_START not in page or ABOUT_SUMMARY_END not in page:
        print("  [warn] about.html のカードマーカーがないためスキップ", file=sys.stderr)
        return

    card = build_about_card(stocks, report_date)
    head, rest = page.split(ABOUT_SUMMARY_START, 1)
    _, tail = rest.split(ABOUT_SUMMARY_END, 1)
    new_page = head + ABOUT_SUMMARY_START + "\n  " + card + "\n  " + ABOUT_SUMMARY_END + tail
    with open(ABOUT_PATH, "w", encoding="utf-8") as f:
        f.write(new_page)
    print("  about.html に本日のレポートカードを埋め込み")


def write_sitemap(report_date):
    rows = [
        (SITE_URL, report_date, "daily", "1.0"),
        (SITE_URL + "about.html", report_date, "monthly", "0.6"),
        (SITE_URL + "stats.html", report_date, "daily", "0.7"),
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
                f"<td>{html.escape(str(st['name']))}{'（NEW）' if st.get('isNew') else ''}</td>"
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


def _page_head(title, description, canonical, css_href="../styles.css"):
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
<link rel="stylesheet" href="{css_href}">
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


# ---------------------------------------------------------------------------
# 反発統計ページ (stats.html)
# history.json の追跡記録から、底から14日間の追跡が完了した銘柄について
# 「5%以上反発した割合」を集計する。未完了の銘柄は集計に入れず件数のみ示す。
# ---------------------------------------------------------------------------
RISK_ORDER = ["廃止・存続リスク", "決算・財務に悪材料", "財務注意", "大きな赤旗なし"]
SHAPE_ORDER = ["急落", "下げ継続", "下げ止まり", "底打ち反発", "戻り基調", "もみ合い"]
STATS_MIN_SAMPLE = 30  # 完了件数がこれ未満なら「参考値」と明記する


def _archive_badge_lookup():
    """日別アーカイブHTMLから (日付, コード) -> (リスク, 形状) を読む。

    history.json の古いエントリにはバッジが保存されていないため、
    底値時点のバッジをアーカイブ表から補うために使う。
    """
    lookup = {}
    if not os.path.isdir(REPORT_DIR):
        return lookup
    for fn in sorted(os.listdir(REPORT_DIR)):
        m = re.match(r"(\d{4}-\d{2}-\d{2})\.html$", fn)
        if not m:
            continue
        d = m.group(1)
        with open(os.path.join(REPORT_DIR, fn), encoding="utf-8") as f:
            text = f.read()
        for row in re.findall(r"<tr>(.*?)</tr>", text, re.S):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row)
            if len(cells) >= 8:
                code = html.unescape(cells[0]).strip()
                risk = html.unescape(cells[6]).strip()
                shape = html.unescape(cells[7]).strip()
                lookup[(d, code)] = (risk, None if shape == "データなし" else shape)
    return lookup


def compute_stats(history, stocks, daily_by_code, today):
    """銘柄ごとの追跡エピソード (底〜14日間) を作り、完了分を集計する。"""
    by_code = {}
    for e in history["entries"]:
        by_code.setdefault(e["code"], []).append(e)
    stocks_by_code = {st["code"]: st for st in stocks}
    archive_badges = _archive_badge_lookup()

    episodes = []
    no_data = 0
    for code, entries in by_code.items():
        entries.sort(key=lambda x: x["date"])
        bottom_e = min(entries, key=lambda x: x["close"])
        bottom_date = date.fromisoformat(bottom_e["date"])
        bottom = bottom_e["close"]
        window_end = bottom_date + timedelta(days=14)

        series = daily_by_code.get(code)
        if series is None:
            series = fetch_history(code, "1y", "1d")
            time.sleep(0.1)
            daily_by_code[code] = series
        window = [(date.fromisoformat(d), c) for d, c, _ in series
                  if bottom_date <= date.fromisoformat(d) <= window_end]
        if not window or bottom <= 0:
            no_data += 1
            continue
        peak = max(c for _, c in window)
        max_rise = (peak / bottom - 1) * 100

        risk = bottom_e.get("risk")
        shape = bottom_e.get("shape")
        if risk is None or shape is None:
            ab = archive_badges.get((bottom_e["date"], code))
            if ab:
                if risk is None:
                    risk = ab[0]
                if shape is None:
                    shape = ab[1]
        if risk is None and code in JPX_WATCHLIST:
            # judge_risk は JPX_WATCHLIST を財務指標より優先して判定するため、
            # ウォッチリスト銘柄のラベルは銘柄コードだけで決まる (底時点でも同じ)。
            risk = "廃止・存続リスク"
        if shape is None:
            # 形状バッジは日足終値だけから決定的に計算されるため、底日までの
            # 終値系列で judge_shape を再計算すれば底時点の判定を復元できる。
            past = [x for x in series if x[0] <= bottom_e["date"]]
            past_shape = judge_shape(past)
            if past_shape:
                shape = past_shape.get("label")
        if risk is None or shape is None:
            st = stocks_by_code.get(code)
            if st:
                if risk is None:
                    risk = (st.get("risk") or {}).get("label")
                if shape is None:
                    shape = (st.get("shape") or {}).get("label")

        episodes.append({
            "code": code, "name": bottom_e["name"],
            "first_date": entries[0]["date"],
            "bottom_date": bottom_e["date"],
            "bottom_rsi": bottom_e.get("rsi"),
            "band": band_of(bottom_e["rsi"]) if bottom_e.get("rsi") is not None else None,
            "risk": risk, "shape": shape,
            "max_rise_pct": max_rise,
            "completed": today > window_end,
            "window_end": window_end.isoformat(),
        })

    completed = [e for e in episodes if e["completed"]]
    tracking = [e for e in episodes if not e["completed"]]
    start_date = min((e["first_date"] for e in episodes), default=None)
    first_completion = None
    if tracking:
        first_completion = (min(date.fromisoformat(e["window_end"]) for e in tracking)
                            + timedelta(days=1)).isoformat()
    return {
        "total": len(by_code),
        "episodes": episodes,
        "completed": completed,
        "tracking_count": len(tracking),
        "no_data_count": no_data,
        "start_date": start_date,
        "first_completion": first_completion,
    }


def _stats_agg(episodes):
    """(銘柄数, 5%以上反発した銘柄数, 反発率%, 平均最大上昇率%) を返す。"""
    n = len(episodes)
    r = sum(1 for e in episodes if e["max_rise_pct"] >= 5)
    rate = (r / n * 100) if n else None
    avg = (sum(e["max_rise_pct"] for e in episodes) / n) if n else None
    return n, r, rate, avg


def _stats_group_rows(completed, key, order, labels):
    rows = []
    for value in order:
        group = [e for e in completed if e.get(key) == value]
        rows.append((labels[value], _stats_agg(group)))
    unknown = [e for e in completed if e.get(key) not in order]
    if unknown:
        rows.append(("判定なし", _stats_agg(unknown)))
    return rows


def _stats_table_html(rows):
    parts = ["<table><thead><tr><th>区分</th>"
             "<th class=\"num\">追跡完了銘柄数</th>"
             "<th class=\"num\">5%以上反発した銘柄数</th>"
             "<th class=\"num\">反発率</th>"
             "<th class=\"num\">平均最大上昇率</th>"
             "</tr></thead><tbody>"]
    for label, (n, r, rate, avg) in rows:
        rate_str = f"{rate:.1f}%" if rate is not None else "—"
        avg_str = f"{avg:+.1f}%" if avg is not None else "—"
        parts.append(
            "<tr>"
            f"<td>{html.escape(label)}</td>"
            f"<td class=\"num\">{n}</td>"
            f"<td class=\"num\">{r}</td>"
            f"<td class=\"num\">{rate_str}</td>"
            f"<td class=\"num\">{avg_str}</td>"
            "</tr>")
    parts.append("</tbody></table>")
    return parts


def build_stats_summary(stats):
    """AIO引用向けに、統計の結論を1段落で答える要約文を作る。"""
    completed = stats["completed"]
    n, r, rate, avg = _stats_agg(completed)
    start = _jp_date(stats["start_date"]) if stats["start_date"] else ""
    if n == 0:
        text = (f"{start}以降にRSI(14)20以下で登場した日本株{stats['total']}銘柄を追跡しています。"
                f"底から2週間（14日間）の追跡が完了した銘柄はまだ0銘柄で、"
                f"{stats['tracking_count']}銘柄が追跡中です。")
        if stats["first_completion"]:
            text += f"追跡完了の集計は、最も早い銘柄でも{_jp_date(stats['first_completion'])}以降に始まります。"
        return text
    return (f"{start}以降にRSI(14)20以下で登場した日本株{stats['total']}銘柄を追跡した結果、"
            f"底から2週間の追跡が完了した{n}銘柄のうち、5%以上反発したのは{r}銘柄（{rate:.1f}%）でした。"
            f"平均最大上昇率は{avg:+.1f}%です。")


def write_stats_page(stats, report_date):
    title = "RSI20以下銘柄はその後どうなったか【実測統計】| RSIレポート"
    desc = ("RSI(14)が20以下まで下がった日本株は、その後どれくらい反発するのか。"
            "底から2週間（14日間）の実測追跡データを、RSI帯別・リスクバッジ別・"
            "チャート形状バッジ別に集計した統計ページです。")
    canonical = SITE_URL + "stats.html"
    completed = stats["completed"]
    summary_text = build_stats_summary(stats)

    band_labels = {"<=10": "RSI 10以下", "10-15": "RSI 10〜15", "15-20": "RSI 15〜20"}
    overall_rows = [("全体（追跡完了分）", _stats_agg(completed))]
    band_rows = _stats_group_rows(completed, "band", [k for k, _ in BAND_TITLES], band_labels)
    risk_rows = _stats_group_rows(completed, "risk", RISK_ORDER, {v: v for v in RISK_ORDER})
    shape_rows = _stats_group_rows(completed, "shape", SHAPE_ORDER, {v: v for v in SHAPE_ORDER})

    parts = [_page_head(title, desc, canonical, css_href="styles.css?v=20261207-18")]
    parts.append("<body>")
    parts.append('<header class="site-header">')
    parts.append("  <h1>RSIレポート</h1>")
    parts.append('  <p class="sub">RSI20以下銘柄はその後どうなったか【実測統計】</p>')
    parts.append(f'  <p class="meta">{_jp_date(report_date)}時点の集計 ／ '
                 '<a href="index.html">トップページ（本日のレポート）へ戻る</a></p>')
    parts.append("</header>")
    parts.append("<main>")
    parts.append('<article class="article">')
    parts.append("<h2>要約</h2>")
    parts.append(f"<p>{html.escape(summary_text)}</p>")
    if len(completed) < STATS_MIN_SAMPLE:
        parts.append("<p>追跡開始から日が浅く、追跡完了のサンプル数が少ないため、"
                     "本ページの数値は参考値としてご覧ください。集計は毎日更新され、"
                     "追跡完了銘柄が増えるにつれて数値の信頼性が上がります。</p>")
    parts.append("<h2>全体</h2>")
    parts.append(f"<p>追跡対象は{stats['total']}銘柄です。うち追跡完了は{len(completed)}銘柄、"
                 f"追跡中は{stats['tracking_count']}銘柄です。"
                 f"価格履歴データを取得できず集計から除外した銘柄は{stats['no_data_count']}銘柄です。"
                 "反発率と平均最大上昇率は、追跡が完了した銘柄だけを対象に集計しています。</p>")
    parts.extend(_stats_table_html(overall_rows))
    parts.append("<h2>底時点のRSI帯別</h2>")
    parts.append("<p>底値（掲載期間中の最安値の終値）の日のRSIで分類しています。</p>")
    parts.extend(_stats_table_html(band_rows))
    parts.append("<h2>リスクバッジ別</h2>")
    parts.append("<p>底値時点のリスクバッジで分類しています（底時点の記録がない場合は日別アーカイブや"
                 "JPXの監理銘柄リストで確認し、それもできない場合は最新の判定を用いています。"
                 "それでも取得できない場合は「判定なし」としています）。</p>")
    parts.extend(_stats_table_html(risk_rows))
    parts.append("<h2>チャート形状バッジ別</h2>")
    parts.append("<p>底値時点のチャート形状バッジで分類しています（底時点の記録がない場合は、"
                 "底値時点までの日足終値から同じ計算方法で再計算しています）。</p>")
    parts.extend(_stats_table_html(shape_rows))
    parts.append("<h2>集計方法</h2>")
    parts.append("<ul>")
    parts.append("<li>対象：本サイトのレポートにRSI(14) 20以下で登場した日本株。銘柄ごとに、掲載期間中の最安値の終値を「底」とし、底は銘柄ごとに1回だけ数えます。</li>")
    parts.append("<li>追跡期間：底の日から14日間（暦日）。期間中の最高値（終値ベース）が底から5%以上高ければ「反発」と数えます。</li>")
    parts.append("<li>平均最大上昇率：追跡完了銘柄について、底から期間中最高値（終値）までの上昇率を平均したものです。期間中の最高値が底と同値の銘柄は0%になります。</li>")
    parts.append("<li>追跡が完了していない銘柄は集計に入れず、件数のみを示しています。途中で5%以上反発しても、14日間が終わるまでは集計対象になりません。</li>")
    parts.append("<li>価格履歴データを取得できない銘柄（名古屋証券取引所の単独上場銘柄など）は集計から除外し、件数を明示しています。</li>")
    parts.append("<li>価格データ出典：Yahoo Finance。集計は毎日のレポート更新に合わせて再計算されます。</li>")
    parts.append("</ul>")
    parts.append("<h2>注意事項・免責</h2>")
    parts.append("<p>本ページの数値は過去の実測結果であり、将来の値動きや反発を保証するものではありません。"
                 "RSIが20以下まで下がった銘柄の中には、業績悪化などを理由に下がり続けるものも含まれます。"
                 "本サイトは情報提供のみを目的とし、投資助言を行うものではありません。"
                 "投資判断はご自身の責任でお願いします。</p>")
    parts.append('<p><a href="index.html">トップページ（本日のレポート）</a> ／ '
                 '<a href="about.html">このサイトについて・RSIの解説</a></p>')
    parts.append('<p>関連サイト：<a href="https://godhane.github.io/rsi-report-us/">'
                 '米国版 RSI Report US（米国株の売られすぎ銘柄一覧）</a></p>')
    parts.append("</article>")
    parts.append("</main>")
    parts.append("</body>")
    parts.append("</html>")
    with open(STATS_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(parts) + "\n")
    n, r, rate, avg = _stats_agg(completed)
    print(f"  stats.html を生成 (対象{stats['total']}銘柄, 完了{n}銘柄, 反発{r}銘柄, "
          f"反発率{rate if rate is None else round(rate, 1)}, 追跡中{stats['tracking_count']}銘柄, "
          f"データなし{stats['no_data_count']}銘柄)")
    return summary_text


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
            "_sector": s.get("sector"), "_industry": s.get("industry"),
            "_employees": s.get("number_of_employees"), "_exchange": s.get("exchange"),
            "_market": market_label(s),
        })
        print(f"  {code} {name}: daily={len(daily)} weekly={len(weekly)} shape={(stocks[-1]['shape'] or {}).get('label')}")

    report_date = max(latest_dates) if latest_dates else datetime.now(JST).date().isoformat()
    today = date.fromisoformat(report_date)

    # history.json に本日分を追記 (同一 code+date は重複させない)
    history = load_history()

    # ランクイン日と新規判定: アーカイブ（＋開始前はhistory）を遡って連続掲載の
    # 開始日を求める。新規判定は要約文の「新たに加わったのは」と同じ前日比較になる。
    compute_ranked_in(stocks, report_date, history)
    print(f"  新規ランクイン: {sum(1 for st in stocks if st['isNew'])}銘柄")

    # 企業概要: Wikipediaの1文（キャッシュあり）または業種フォールバック
    attach_profiles(stocks)

    seen = {(e["code"], e["date"]) for e in history["entries"]}
    for st in stocks:
        key = (st["code"], report_date)
        if key not in seen and st["close"] is not None:
            history["entries"].append({
                "code": st["code"], "name": st["name"], "date": report_date,
                "close": st["close"], "rsi": st["rsi"],
                "risk": (st.get("risk") or {}).get("label"),
                "shape": (st.get("shape") or {}).get("label"),
                "band": st.get("band"),
            })
            seen.add(key)
    history["entries"].sort(key=lambda x: (x["date"], x["code"]))
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=1)

    rebounds, tracking_count = compute_rebounds(history, daily_by_code, today)
    attach_rebound_series(rebounds, stocks)
    summary_text = build_daily_summary(stocks, report_date, history)
    stats = compute_stats(history, stocks, daily_by_code, today)
    stats_summary_text = build_stats_summary(stats)
    _cn, _cr, _crate, _cavg = _stats_agg(stats["completed"])
    stats_out = {
        "summary": stats_summary_text,
        "total": stats["total"],
        "completed": _cn,
        "rebounded": _cr,
        "rebound_rate_pct": round(_crate, 1) if _crate is not None else None,
        "avg_max_rise_pct": round(_cavg, 1) if _cavg is not None else None,
        "tracking": stats["tracking_count"],
        "no_data": stats["no_data_count"],
        "start_date": stats["start_date"],
    }

    out = {
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "report_date": report_date,
        "summary": summary_text,
        "count": len(stocks),
        "stocks": stocks,
        "rebounds": rebounds,
        "tracking_count": tracking_count,
        "stats": stats_out,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    write_archive_page(report_date, stocks)
    update_archives(report_date, len(stocks), [st["code"] for st in stocks])
    update_archive_index()
    write_stats_page(stats, report_date)
    write_sitemap(report_date)
    update_daily_summary(summary_text)
    update_about_card(stocks, report_date)
    update_seo_snapshot(stocks, report_date, out["generated_at"], summary_text)
    print(f"完了: data.json ({len(stocks)}銘柄, 反発記録 {len(rebounds)}件, 追跡中 {tracking_count}銘柄, report_date={report_date})")


if __name__ == "__main__":
    main()
