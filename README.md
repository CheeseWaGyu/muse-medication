# muse-medication（お薬記録）

Home Assistant アドオン。お薬手帳アプリ用QRコード（JAHIS電子版お薬手帳
データフォーマット Ver.2.6 / `JAHISTC08`）を読み取って薬を登録し、
服用したタイミングを長期記録する。

想定は頓服のように不定期に飲む薬。QRを読むのは初回と調剤時だけで、
普段の記録は1タップ（または Muse への報告）で済む。

## できること

- **Ingressパネル「お薬記録」**（管理者のみ）
  - QR登録: カメラで撮った写真・画像をアドオン側（zbar）で解析 / テキスト貼り付け。
    対応ブラウザではライブカメラ読み取りも使える。
    分割QRは続けて読むと蓄積される。登録前に1回量・残量を確認・修正できる。
  - 薬ごとの大きな「飲んだ」ボタン。前回からの経過時間、
    今日・7日・30日の回数、残量目安を表示。
  - 履歴一覧、誤タップ取消、CSV書き出し。
  - 医師の指示がある場合、最小間隔・1日上限を目安表示できる
    （記録は止めない。服用可否の判断はしない）。
- **Muse API**（Bearerトークン）
  - `GET /v1/status` / `GET /v1/intakes` / `POST /v1/intakes`
  - `POST /v1/import/preview` / `POST /v1/import`
  - idempotency_key による二重記録防止。
- **標準規格との互換**（詳細は [docs/STANDARDS.md](docs/STANDARDS.md)）
  - HL7 FHIR R4（JP Core寄せ）: `GET/POST /v1/fhir/Bundle`。
    調剤=MedicationDispense、服用=MedicationAdministration、
    アレルギー等=AllergyIntolerance。薬剤コードはHOT/YJのJP Core URI、
    用法コードはJAMI、単位はMERIT-9/UCUM。
  - JAHISお薬手帳形式: `GET /v1/export/jahis`（患者→薬局方向の
    `JAHISTC08,2` テキスト。服用履歴は患者メモ601に要約）。
  - 独自JSON全データ書き出し `GET /v1/export.json` とCSVも併存。
  - 画面からも同じ書き出しができる。
- **長期保存**: SQLite（アドオンの `/data`、HAバックアップに含まれる）。
  HA recorder の短期履歴には依存しない。
  患者情報レコードは取り込み時に伏せ、保存しない。
- **HAヘルパーへの写し（任意）**: options で input_datetime（最終服用）と
  input_number（今日の回数）を指定すると記録のたびに更新する。

## 設置

1. HAの 設定 → アドオン → アドオンストア → ⋮ → リポジトリ に
   `https://github.com/CheeseWaGyu/muse-medication` を追加する。
   （Supervisorは匿名でcloneするため、リポジトリはpublicである必要がある）
2. 「muse-medication（お薬記録）」をインストールして起動する。
3. サイドバーの「お薬記録」からQRを登録する。

Muse API（8098番）は既定でホストに公開されない。Tailscale Serviceで
使う場合は、アドオンのネットワーク設定で8098/tcpを有効化してから
Serviceを設定すること。ポートを有効化するとHAホスト上でHTTP待受が
公開されるため、**Tailscale Serviceだけを経路にする設定に加え、
HAホストのファイアウォールでLAN側からの8098番接続を遮断すること。**
Bearer認証はありますが、HTTP通信は暗号化されません。
トークンは初回起動時に `/data/muse_token`（0600）へ生成される。

## 構成

- `addon/` — HAアドオン本体（Python標準ライブラリのみ、pip依存なし。
  写真のQR解析だけシステムパッケージの zbar を使う）
  - `app/main.py` — Ingress（8099）とAPI（8098）の2リスナー
  - `app/jahis.py` — JAHISTC08パーサ（分割QR結合、和暦変換、患者情報の伏せ）
  - `app/store.py` — SQLiteストア
  - `app/static/index.html` — Ingress画面
- `tests/` — 取り込み・記録・取消・再調剤のテスト

## 注意・既知のリスク

- QRコードには氏名・生年月日・薬剤情報などが含まれる。
  公開のQR読み取りサービスには送らないこと。このアドオンは
  読み取りをブラウザ内とHA内で完結させる。
  「カメラで撮って読む」の写真はHA内のアドオンへ送られ、
  解析用の一時ファイルとして使われた後、削除される。
  写真自体は保存されず、外部へも送られない。
- ライブカメラ読み取り（BarcodeDetector）はChrome/WebView 83以降かつ
  HTTPS等のセキュアコンテキストが必要。使えない環境（古いAndroid、
  LANのhttp経由など）では「カメラで撮って読む」の写真解析を使う。
- **写真解析はシステムパッケージ zbar に依存する。**
  アドオンのビルド時に Alpine では `zbar`、Debian では `zbar-tools` を
  取得する。ベースイメージ側でこのパッケージが取得できない場合、
  設置・更新のビルドが失敗する可能性がある
  （v0.1.2時点では実機ビルド未検証）。失敗した場合は
  アドオンのログを確認すること。服用記録（`/data` のSQLite）は
  ビルドとは別に保持される。
- 残量はQRの数量からの目安であり、実際の残薬とはずれうる。

## ライセンス

MIT

## MQTT Discovery（任意）

options の `mqtt_host` / `mqtt_port` / `mqtt_username` /
`mqtt_password` を設定すると、薬ごとにHAデバイスが自動で生える
（最終服用・前回からの経過分・残量目安・今日の回数のsensorと
「飲んだ」button）。状態は60秒ごとと記録のたびに更新される。
エンティティ名には薬名が入る。MQTTユーザーはこのアドオン専用に
分けること。
