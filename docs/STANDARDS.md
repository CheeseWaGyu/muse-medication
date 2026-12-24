# 規格調査と対応方針

お薬手帳まわりの一般的な規格を調べ、このシステムをどう合わせ、
どこを独自拡張したかの記録（2026-12-23調査）。

## 見つかった規格の層

### 1. お薬手帳データそのもの: JAHIS電子版お薬手帳データフォーマット

- 保健医療福祉情報システム工業会（JAHIS）の技術文書。最新はVer.2.6
  （2024年9月）、データ先頭は `JAHISTC08`。
- 薬局・医療機関→患者、患者→薬局・医療機関、アプリ移行の3用途を想定。
  調剤（薬剤・用法・数量・剤形）、調剤機関、処方機関、アレルギー・
  副作用・既往歴（レコード2）、一般用医薬品（3/31）、残薬確認（421）、
  患者入力メモ（601）、かかりつけ薬剤師（701）まで項目がある。
- 厚生労働省「電子版お薬手帳ガイドライン」（令和5年3月）でも、
  JAHIS標準フォーマットでのデータ移行が求められている。
  電子版お薬手帳はPHRの一つと位置づけられ、マイナポータル連携も
  将来像として挙がっている。
- **弱点（私たちの状況とのずれ）**: 実際に飲んだ日時のレコードがない。
  頓服を不定期に飲む記録は、この規格だけでは表せない。

### 2. 処方・調剤の医療連携: HL7 FHIR R4 / JP Core

- 国際標準HL7 FHIRでは、指示=MedicationRequest、調剤=
  MedicationDispense、実際に飲んだ=MedicationAdministration、
  アレルギー=AllergyIntolerance、と役割が分かれている。
  **服用日時はMedicationAdministrationが標準の置き場所**。
- 日本向けJP Coreプロファイル（日本医療情報学会）が、
  JAHIS処方データ交換規約と電子版お薬手帳フォーマットを参考に
  日本の用法・コード体系を取り込んでいる。
  電子処方箋や電子カルテ情報共有サービスもこの系譜。
- コード体系のURIもJP Coreが割り当てている:
  HOT（MEDIS）、YJコード、JAMI用法コード、MERIT-9単位など。

### 3. 薬剤・用法のコード体系

| 体系 | 用途 |
|---|---|
| HOTコード（MEDIS、厚労省標準HS001） | コード間の対応付け。7/9/11/13桁で粒度が変わる |
| YJコード（個別医薬品コード） | 薬剤の特定、添付文書連携 |
| 薬価基準収載医薬品コード（厚労省コード） | 保険収載品目の特定 |
| レセプト電算コード | レセプト算定 |
| JAN/GTIN（GS1） | 流通・包装単位のバーコード |
| ATC（WHO） | 国際的な分類 |
| JAMI処方・注射オーダ標準用法規格（HS027） | 用法のコード化（16桁） |
| MERIT-9 | 剤形・単位 |
| UCUM | mg・mL・日などの計量単位 |

JAHISお薬手帳フォーマットの薬剤コード種別（2=レセ電、3=厚労省、
4=YJ、6=HOT）は、この表への入口になっている。

### 4. その他

- 処方箋QRは別規格（JAHIS院外処方箋2次元シンボル記録条件規約、
  先頭 `JAHIS10`）。お薬手帳QRとは混同しない。
- 日時はISO 8601、CSVは表計算ソフト向けの互換形式として併存させる。

## このシステムの対応（v0.2.0）

方針: **中核は私たちの状況（頓服・不定期・長期記録・1タップ）に合わせ、
出入口は標準に合わせる。** 独自拡張は、標準に置き場所がない情報だけに
限定し、拡張であることを明示する。

| 情報 | 内部 | JAHIS出力 | FHIR出力 |
|---|---|---|---|
| 調剤された薬・用法・数量 | medicines | 201/301 | MedicationDispense |
| 実際に飲んだ日時・量 | intakes | 601患者メモに要約（拡張） | MedicationAdministration |
| アレルギー・副作用・既往歴 | patient_notes | レコード2 | AllergyIntolerance |
| 残量目安 | remaining | 421残薬確認 | ローカル拡張 |
| 薬剤コード | code_type+codeを保持 | そのまま | JP CoreのURI（HOT/YJ）、他は種別を保持するローカルURN |
| 用法コード | usage_code（JAMI）を保持 | 301の用法コード | timing.code（JAMI URI） |
| 患者の氏名等 | **保存しない** | レコード1を省略 | 匿名Patient |
| 記録経路（画面/Muse） | source | 出力しない | ローカル拡張 |
| 薬の備考 | remarks | 501備考レコード | MedicationDispense.note |
| 服用のメモ | intakes.note | 601要約には含めない | MedicationAdministration.note |

API:

- `GET /v1/fhir/Bundle` / `POST /v1/fhir/Bundle`（取り込み、服用は冪等）
- `GET /v1/export/jahis`（JAHISTC08テキスト、患者→薬局方向）
- `GET /v1/export.json`（独自スキーマ `muse-medication/export` v1、全データ）
- Ingress画面からも同じ書き出しができる。CSVも継続。

## やらないこと（現時点）

- 電子版お薬手帳としての認定・e薬Link・マイナポータル連携。
  個人用PHRとしての範囲に留める。
- 電子処方箋CDAの生成。FHIR Bundleが将来の接続点になる。
- 薬剤コードの相互変換（HOT↔YJ等）。マスター配布条件の確認が要るため、
  元コードを保持して失わないことを優先する。


## Local extension: manufacturer packaging classification

Manufacturer packaging design (e.g. Tsumura TJ sachet colour/lines,
which encode the TJ product number: ones digit = colour, thick line =
50, thin line = 10, black lines when the ones digit is 4 or 6) has no
home in JAHIS or JP Core. It is stored as `manufacturer_code`
(e.g. `TJ-16`, additive column), derived into a `classification`
object in status/API responses, exported in FHIR as the local
extension `.../tsumura-packaging` (valueString = product code) and
read back on FHIR import. JAHIS export omits it (no standard record;
remarks 501 is not repurposed). Own-JSON export carries the column.
Unknown products are left unclassified rather than guessed; the code
can be set explicitly per medicine.
