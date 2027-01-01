# Daily Stock Analysis ｜ 日本株のAI分析

[简体中文](../README.md) · [English](README_EN.md) · [繁體中文](README_CHT.md) · **日本語** · [한국어](README_KO.md)

毎日、ウォッチリストの銘柄を自動で分析します。株価の推移、関連ニュース、注意すべきリスクを銘柄ごとのレポートで確認できます。

**まずはトヨタ自動車（`7203.T`）で試してみましょう。** 日本株のコードには末尾に `.T` を付けます。米国株（`AAPL` など）も同じリストに追加できます。

[![銘柄ごとの分析結果と履歴を表示する画面](assets/readme_workspace_preview.gif)](assets/readme_workspace_tour_20260510.gif)

> 日本株の分析に対応しています。レポートは英語・中国語・韓国語で出力できます。日本語での出力には未対応のため、この例では英語を使います。画面表示は英語・中国語です。

## 最初のレポートを作る

GitHub Actions を使えば、PC にソフトをインストールする必要はありません。AI モデルの利用には料金がかかる場合があります。

### 1. 自分のリポジトリを準備する

[元のリポジトリ](https://github.com/ZhuLinsen/daily_stock_analysis) を `Fork` し、作成したリポジトリで `Settings → Secrets and variables → Actions` を開きます。

### 2. 3 つの値を登録する

`New repository secret` で、次の項目を 1 つずつ登録します。

| Name | Secret |
| --- | --- |
| `STOCK_LIST` | `7203.T` |
| `REPORT_LANGUAGE` | `en` |
| `GEMINI_API_KEY` | ご自身の Gemini API キー |

別のモデルを使う場合は、3 行目を [利用するサービスのキー](LLM_CONFIG_GUIDE_EN.md) に置き換えてください。

### 3. 実行して結果を見る

1. `Actions` を有効にし、`每日股票分析 → Run workflow` を開きます。
2. `mode` で `stocks-only` を選びます。休場日に試す場合は `force_run` にチェックを入れ、`Run workflow` を押します。
3. 実行が完了したら、実行結果の `Artifacts` から `analysis-reports-<run_number>` をダウンロードし、`reports/` を開きます。

平日には自動実行されます。お試しだけの場合は、実行後に `每日股票分析 → … → Disable workflow` で停止できます。

## 次にできること

- `STOCK_LIST` を `7203.T,9984.T,AAPL` に変更して、複数の銘柄をまとめて分析する。
- [メールや Telegram で受け取る](notifications_EN.md) · [デスクトップ版を使う](beginner-client-setup_EN.md) · [市場別の対応範囲](market-support_EN.md) · [英語のドキュメント](INDEX_EN.md)

[MIT ライセンス](../LICENSE) · 本プロジェクトは情報提供を目的としており、投資助言を行うものではありません。
