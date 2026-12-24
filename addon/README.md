# muse-medication（お薬記録）

お薬手帳QR（JAHISTC08）を読み取って薬を登録し、服用タイミングを
長期記録するアドオン。頓服など不定期に飲む薬を想定し、QRは
初回・調剤時だけ読めばよい。

- サイドバーの「お薬記録」（管理者のみ）から、QR登録と
  「飲んだ」ボタンでの記録、履歴確認、CSV書き出しができる。
- 記録は `/data` のSQLiteに保存され、HAバックアップに含まれる。
- Muse API（8098番、Bearerトークン）は既定でホストに公開されない。
  Tailscale Serviceで使う場合のみ、アドオンのネットワーク設定で
  8098/tcpを有効化し、HAホストのファイアウォールでLAN側からの接続を
  遮断すること。HTTPなので、Tailscale Service以外の経路を許可しない。
  トークンは初回起動時に `/data/muse_token` へ生成される。
- options の `helper_last_taken` / `helper_today_count` に
  input_datetime / input_number の entity_id を設定すると、
  記録のたびにそのヘルパーを更新する（任意）。
- QRの写真解析はシステムパッケージ zbar に依存する。ビルド時に
  取得できない環境では設置・更新が失敗する可能性がある
  （v0.1.2時点では実機ビルド未検証）。写真は解析後に削除され、
  保存も外部送信もされない。

## MQTT Discovery（任意）

options の `mqtt_host` / `mqtt_port` / `mqtt_username` /
`mqtt_password` を設定すると、薬ごとにHAデバイスが自動で生える
（最終服用・前回からの経過分・残量目安・今日の回数のsensorと
「飲んだ」button）。状態は60秒ごとと記録のたびに更新される。
エンティティ名には薬名が入る。MQTTユーザーはこのアドオン専用に
分けること。TLSは既定で有効（既定ポート `8883`）で、証明書の検証も
行う。独自CAの場合は `mqtt_tls_ca` にPEM形式のCA証明書を設定する。
TLSを無効にする場合は `mqtt_tls: false` を明示し、信頼できる隔離ネット
ワーク内に限ること。`core-mosquitto:1883` を使う場合はTLSを明示的に
無効化し、TLS対応listenerを設定した場合はそのTLSポートを使う。

MosquittoのACLでは、このアドオン専用ユーザーにDiscovery/state/
availabilityへのpublishと、`muse_medication/+/take/set` のsubscribe
だけを許可すること。`take/set` へのpublishはHome Assistant側のMQTT
ユーザーだけに許可する。服用ボタンは非retainの `PRESS` のみ受理し、
同じ薬への2秒以内の連続イベントは重複として無視する。
