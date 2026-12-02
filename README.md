# RSIレポート（公開版）

日本株の日足 **RSI(14) が20以下** の銘柄を毎日自動でスクリーニングして表示する、静的なウェブサイトです。
GitHub Pages + GitHub Actions で、**平日18:00（JST）に自動更新**されます。

表示内容:

- RSI帯（10以下 / 10〜15 / 15〜20）ごとの銘柄一覧（終値・前日比・出来高）
- **リスクバッジ**（廃止・存続リスク / 決算・財務に悪材料 / 財務注意 / 大きな赤旗なし）— 財務指標とJPX監理銘柄リストからルールベースで機械判定
- **チャート形状バッジ**（急落 / 下げ継続 / 下げ止まり / 底打ち反発 / 戻り基調 / もみ合い）— 日足終値から機械判定
- 銘柄をクリックすると詳細がその場で開き、**日足（約6か月）/ 週足（約2年）チャート**を表示
- 一番下に **「その後上昇・急騰銘柄」** — 過去にリスト入りした銘柄を底から2週間追跡し、5%以上切り返した銘柄を記録

## セットアップ手順

1. **GitHubで新しいリポジトリを作成**する（例: `rsi-report`、Public）。
2. このフォルダの中身をそのリポジトリに push する。

   ```bash
   git init
   git add .
   git commit -m "RSIレポート初版"
   git branch -M main
   git remote add origin https://github.com/<あなたのユーザー名>/rsi-report.git
   git push -u origin main
   ```

3. リポジトリの **Settings → Pages** で、Build and deployment の Source を **「GitHub Actions」** にする。
4. **Settings → Actions → General** で、Workflow permissions を **「Read and write permissions」** にする（データ更新の自動コミットに必要）。
5. **Actions** タブで「RSIレポート自動更新」を選び、**Run workflow** を一度手動実行する。以後は平日18:00 JSTに自動で更新・デプロイされる。
6. 公開URLは `https://<あなたのユーザー名>.github.io/rsi-report/` になる。

## 仕組み

| ファイル | 役割 |
|---|---|
| `index.html` / `styles.css` / `app.js` | サイト本体（静的、ビルド不要） |
| `scripts/generate.py` | データ生成（Python標準ライブラリのみ） |
| `data/data.json` | 生成された最新レポート（サイトが読み込む） |
| `data/history.json` | 日々のスクリーニング履歴（反発追跡用に自動蓄積） |
| `.github/workflows/update.yml` | 平日18:00 JSTの自動実行・コミット・Pagesデプロイ |

データ取得:

- RSI・終値・財務指標: TradingView Scanner (`scanner.tradingview.com/japan/scan`)
- 価格履歴（日足/週足）: Yahoo Finance chart API
- 名古屋証券取引所の単独上場銘柄など、一部は Yahoo Finance で履歴が取得できず、チャート・形状が「データなし」になります（捏造はしません）。

## メンテナンス

- **JPX監理銘柄ウォッチリスト**は `scripts/generate.py` の `JPX_WATCHLIST` にハードコードしています。JPXの「監理・整理銘柄一覧」を時々確認し、該当銘柄が増えたら追加してください（2026-12-02時点: 7886、7600）。
- リスク判定・形状判定の閾値は `generate.py` の `judge_risk` / `judge_shape` で調整できます。

## 注意

本サイトは情報提供のみを目的とし、特定銘柄の売買を推奨するものではありません。
リスク判定は財務指標ベースの機械判定で、ニュース等の定性情報は含みません（Museアプリ版の調査レポートとは深さが異なります）。
