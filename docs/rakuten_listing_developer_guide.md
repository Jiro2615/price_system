# 楽天新規出品フロー 開発・運用ガイド

このドキュメントは `C:\price_system_listing` の楽天新規出品フローを、次の人が迷わず追えるようにまとめた開発・運用ガイドです。

`C:\price_system` は既存のAmazon巡回・価格更新系の本体です。楽天新規出品フローの開発・検証・実行は、原則としてこの `C:\price_system_listing` worktree 内で完結させます。

## 1. 安全ルール

- 作業場所は `C:\price_system_listing`。
- `C:\price_system` は参照のみ。コード、DB、worker、ファイルを書き換えない。
- `--execute`、楽天API送信、画像download/upload、CSV upload、DB write、worker起動は、明示的な許可があるときだけ実行する。
- 通常の確認は `offline`、`dry-run`、`preflight`、`mock execute`、`real readiness`、`plan-only` までで止める。
- 秘密情報は `.env` または環境変数から読む。コードやJSONにAPIキー、Authorization、Cookieを出さない。
- 長い一括テストはCodex側で勝手に回さない。必要な場合はPowerShellに貼れるコマンドを提示してユーザー側で実行する。
- 実API許可がある場合でも、実行前に `ready_for_real_execute=true`、`blocking_reasons=[]`、対象ASIN・management number・store一致を確認する。

## 2. 全体フロー

### Amazonカテゴリ除外（2026-10-17追加）

- Web Orchestratorの「Amazonカテゴリ除外」（`#amazon-category-exclusions`）でカテゴリID、確認用の名前、有効／無効を編集する。全店舗共通。名前の部分一致ではなくカテゴリIDで判定する。
- 指定カテゴリ自身と、その配下の商品を通常出品・条件無視出品の両方から除外する。条件無視出品で「Amazonカテゴリ除外（ファッションなど）」を明示的にチェックした場合だけ、この除外を無視する（初期値は未チェック）。Keepaの`category_tree`の祖先ID、または直接の`category_id`との一致を使う。有効な除外設定がありカテゴリ階層を確認できない商品は、チェック済みでも`missing_required_data`で保留する。ASIN一致・成人向け・オンラインコード納品等の必須判定は解除しない。
- 保存先は共有PostgreSQLの`public.amazon_category_exclusions`。最初の明示的な保存時に作成する。画面の読み込みと出品判定は読み取りだけで、テーブルがまだ無ければ除外設定なしとして従来どおり動作する。DB取得失敗時は出品を停止する。
- 設定変更はバッチの準備判定で最大30秒のキャッシュ後に反映。実送信では待機枠を取得した後、Cabinet操作の前と送信サービス入口で最新設定を読み直す。保存済みeligible結果や再開処理も対象。カテゴリ除外を過去NGとして固定保存しないため、設定解除後は再判定できる。
- 明示的な除外無視は`--ignore-rules amazon_category_exclusion`から準備結果の`force_bypass_rules`へ引き継ぎ、実送信直前にも適用する。無視した理由は`forced_bypass_checks`へ記録する。共有のカテゴリ除外設定は変更しない。保存結果にこの設定がない過去ジョブは無視しない。チェック済みでも設定DBの取得失敗では出品を止める。
- 実装は`scripts/listing/amazon_category_policy.py`、`master_loader.py`、`prepare_service.py`、`listing_evaluator.py`、`real_execute_service.py`、`listing_execute_service.py`。画面側は隣接する`web_orchestrator/scripts/amazon_category_editor.py`と`assets/app.js`。今回の作業環境では`C:\rakuten\price_system_listing`と`C:\rakuten\web_orchestrator`を使用。
- 全出品PCに同じ更新が必要。更新済みOrchestratorの一括出品コマンドは`--require-amazon-category-policy`を渡すため、非対応の旧版ワーカーは実行前に引数エラーで停止する。更新前から実行中の旧版ジョブや、旧版Orchestratorからの起動には遡って適用されない。
- 検証用: `python -X utf8 -B tests/run_amazon_category_regression.py`。実DB・HTTPを禁止し、親カテゴリの除外、強制出品、出品直前・再開時の阻止、従来のモック実行を確認する。Web側は`tests/test_amazon_category_editor.py`、`tests/test_amazon_category_ui.cjs`、`tests/test_force_listing_marketplace.py`。

楽天新規出品は、次の段階で進めます。

1. `offline` / `dry-run`
   - 商品判定、属性解決、payload作成、画像計画作成まで。
   - `offline` は保存済みJSONだけを使い、DB/Amazon/Keepaへ接続しません。
   - `dry-run` はDB SELECT、Amazon単品確認、Keepa取得などの読み取りを許可するモードです。DB writeや楽天API送信はしません。
2. `preflight`
   - dry-run JSONから、実行前に不足している人間確認事項やpayload整合性を確認します。
3. `mock execute`
   - 外部通信なしで、画像、item upsert、inventory upsertの流れをモック実行します。
4. `real readiness`
   - API仕様、認証設定、duplicate guard、mock結果をまとめて、本番実行できる状態か判定します。
5. `real execute plan`
   - 実APIは呼ばず、送信予定の画像XML、item payload、inventory payload、実行順序を確認します。
6. `real execute`
   - 明示的な全confirmと `--allow-live-transport` が揃ったときだけ実APIを呼びます。
7. `DB sync`
   - 実登録成功後、`amazon_products`、`store_products`、`rakuten_api_snapshots` へ保存します。`--execute` がなければpreviewのみです。

## 3. ディレクトリ構成

| パス | 役割 |
| --- | --- |
| `scripts/` | CLI入口。PowerShellから実行するコマンド群。 |
| `scripts/listing/` | 楽天出品フロー本体。判定、payload、API transport、DB syncなど。 |
| `reference/legacy_listing/` | 旧システム由来のマスター。カテゴリ、禁止語、出品済み一覧、属性定義など。 |
| `reference/rakuten_api/spec_pages/` | RMS WEB SERVICEから取得したAPI仕様ページ。API仕様の正本。 |
| `reference/rakuten_api/rakuten_listing_api_spec.json` | 実装側で使うAPI仕様サマリー。迷ったら `spec_pages` を優先。 |
| `tests/fixtures/` | offline / mock用の最小fixture。実Keepa rawや秘密情報は入れない。 |
| `output/listing/` | dry-run、preflight、mock、readiness、real execute結果。Git追加しない運用。 |
| `output/listing/execution_history/` | 実行履歴。二重実行防止のための状態ファイル。 |
| `output/keepa_inspect/` | Keepa raw調査・field report・mapping report。 |
| `docs/` | 設計、運用、調査メモ。 |

## 4. API仕様の正本

楽天API仕様は `reference/rakuten_api/spec_pages/` を正本として扱います。

重要な参照先:

| API | 仕様ファイル |
| --- | --- |
| Item API 2.0 `items.upsert` | `reference/rakuten_api/spec_pages/01_商品API_2.0（ItemAPI_2.0）/03_items.upsert.md` |
| Item API 2.0 `items.get` | `reference/rakuten_api/spec_pages/01_商品API_2.0（ItemAPI_2.0）/02_items.get.md` |
| Item API 2.0 `items.bulk.get` | `reference/rakuten_api/spec_pages/01_商品API_2.0（ItemAPI_2.0）/09_items.bulk.get.md` |
| Inventory API 2.1 `inventories.variants.upsert` | `reference/rakuten_api/spec_pages/03_在庫API_2.1（InventoryAPI_2.1）/02_inventories.variants.upsert.md` |
| R-Cabinet `cabinet.file.insert` | `reference/rakuten_api/spec_pages/07_R-CabinetAPI（CabinetAPI）/08_cabinet.file.insert.md` |
| Navigation API `genres.attributes.get` | `reference/rakuten_api/spec_pages/05_ジャンル・商品属性情報検索API/03_genres.attributes.get.md` |
| Category API | `reference/rakuten_api/spec_pages/02_カテゴリAPI_2.0（CategoryAPI_2.0）/` |

判断ルール:

- 実装と `rakuten_listing_api_spec.json` と `spec_pages` が食い違う場合、`spec_pages` を優先します。
- RMS画面の挙動と仕様が食い違う場合、実APIレスポンスとRMS画面の実測結果を `docs/` または `output/listing/` に残してから修正します。
- APIエラーを受けた場合は、まず `propertyPath` と送信payloadを確認し、該当APIの `.md` を見ます。

## 5. 旧マスターと役割

| ファイル | 役割 |
| --- | --- |
| `reference/legacy_listing/catlist_rakuten.txt` | Keepa category_id から楽天 genreId への対応。カテゴリ不明時の最初の確認先。 |
| `reference/legacy_listing/属性定義書.txt` | genreIdごとの必須属性・属性仕様の旧定義。 |
| `reference/legacy_listing/shuppinlist_rakuten.txt` | 旧出品済み一覧の保管資料。現行の既出品判定はDBの有効な現在行を使用し、このファイルは読み込まない。 |
| `reference/legacy_listing/blacklist.txt` | 出品除外ASINなど。 |
| `reference/legacy_listing/kakoNG_rakuten.txt` | 過去NG。 |
| `reference/legacy_listing/kinsiword_rakuten.txt` | 禁止語。 |
| `reference/legacy_listing/replacelist_rakuten.txt` | 旧システムの置換ルール。禁止語回避目的と通常整形を混同しない。 |
| `reference/legacy_listing/allowed_phrases_rakuten.json` | 新方式の禁止語許可フレーズ。商品文字列は変更せず、判定用コピーだけマスクする。 |
| `reference/legacy_listing/警告ありメーカ.txt` | メーカー警告マスター。 |

`kinsiword_other.txt` は欠落している環境があります。`--allow-missing-master` の場合はwarningとして継続する仕様です。

### 5.1 現行のDB優先読み込みとバッチ高速判定（2026-09-13）

- 通常の出品準備は `load_active_master_data` から読み込む。DBマスターが有効なら旧TXT/JSONを開かず、欠落ファイル警告も生成しない。DB未移行と明示的に確認できた場合のみ旧ファイルを使う。DB障害時は旧ルールへフォールバックせずエラーで止める。
- 旧ファイルは移行・比較用に残す。`load_master_data` 自体はファイル専用のままなので、移行スクリプトからDBへ循環読み込みしない。
- バッチの最初の段階で、現在の出品済み・過去NG・ブラックリストを除外する。出品済みは `store_products` の有効な現在行を対象ASINごとにまとめて取得（1クエリ最大1,000 ASIN）。過去の実行履歴や `shuppinlist_rakuten.txt` を永久除外の根拠にしない。削除済み・削除待ちなど既存の除外条件を維持する。
- `BatchLocalData` はバッチ/店舗ごとに作り、マスター・初期判定用設定・出品済みデータを実行スレッド間で共有する。30秒経過後の次回利用時に再取得する。期限切れデータでDB障害を隠さない。ASIN固有の許可フレーズ照会は初期除外判定には不要で、通過商品の内容判定だけで使う。
- 初期判定を通過した商品だけKeepaへ進み、Keepaも通過した時点で初めてChromeを起動する。全件が初期判定で落ちればKeepa・Chrome・RMSは呼ばない。
- 実出品直前は共有キャッシュを使わず、最新DBのルール・店舗設定・現在の出品済みを使って再判定する。取得済みAmazon/Keepa情報は再利用する。途中のブラックリスト追加などでNGになった場合、または再判定でDB障害が起きた場合は送信しない。既存の条件無視指定・店舗の過去NG除外設定・既出品更新モードは維持する。
- 対象は `rakuten_listing_batch_dry_run.py` と `rakuten_listing_batch_execute.py`。単品準備もDB優先読み込みになるが、バッチ共有キャッシュは使わない。起動済みワーカーには遡及適用されないため、実行PC側のコード更新後に開始するバッチから有効。DBマイグレーションは不要。
- 模擬テスト: `py -3.12 -m unittest discover -s tests -p "test_listing_batch_*.py"`。実出品や本番DBへの書き込みは行わない。

## 6. 主要CLI

### 条件無視出品の楽天複数店舗確認

- Webの「条件無視ASIN出品」で「必要な別店舗数」を1〜30の整数で指定できる。初期値は従来どおり5店舗。確認チェックを外した場合は楽天複数店舗確認を省略する。
- 指定値はジョブの `minimum_rakuten_shops` として保存され、バッチCLIの `--minimum-rakuten-shops` から準備・実出品直前の再判定まで引き継ぐ。古いジョブなどで値がない場合は5店舗。
- 同じ楽天店舗の複数商品を重複カウントしない。JAN一致優先・高精度文言一致での補完という従来の確認方法は維持する。結果・履歴には設定した基準と確認済み店舗数、省略時には未判定の記録を残す。
- この数値は条件無視出品の確認基準だけに適用する。通常出品の禁止語例外などで使う従来の5件基準は変更しない。
- 反映にはWeb Orchestratorと出品担当PCの `price_system_listing` の両方を更新する。DBマイグレーションや既存の店舗設定変更は不要。起動済み・既に作成済みのジョブ条件は変更しない。

### 6.1 dry-run / offline

#### 楽天市場の商品確認・参考最安値（2026-10-06）

- `scripts/listing/rakuten_search_client.py` が市場検索の共通入口。公式の現行 `20260701` エンドポイント、Application ID＋Access Key、`formatVersion=2`、`sort=standard` を使用する。バックエンド呼び出しにOriginヘッダを追加しない。記事にある `20220601` へは戻さない。
- 商品配列は `items` / `Items`、旧形式の `item` / `Item` ラッパーも正規化する。JANは数字を無条件に連結せず、独立したコードの一致を確認する。
- JANの根拠は商品名・説明・商品コードに加え、`item.rakuten.co.jp/<店舗>/<商品スラッグ>/` の商品スラッグも確認する（2026-10-07）。URLの検索パラメータやフラグメント、別ドメイン、ユーザー情報付きURL、異なる店舗のパスは根拠にしない。テキスト検索結果でもJANが明示された商品はJAN一致側に分類する。警告には「URL内JAN一致」の件数を記録する。
- API拒否・通信失敗・不正な応答は商品NGではなく `system_error`。商品を出品可能にするフォールバックは行わない。IP未許可は `CLIENT_IP_NOT_ALLOWED` と対応先を記録し、重複ログを抑えて登録候補のグローバルIPv4を表示する。キー・リクエストURLは出さない。
- API読み取りはプロセス内で開始間隔1秒以上。HTTP 429は初回に加えて最大5回再試行する（2026-10-07）。待機は2→4→8→16→32秒を基本に0〜1秒のランダムな差を加え、Retry-After（秒数・HTTP日時）やエラー本文にある「Try again in N seconds」が長ければそちらを優先する。1回の再試行待機が60秒を超える／ローカル送信枠の待機と再試行待機の合計が90秒を超える場合は打ち切り、指定より早く再送しない。429を空の商品候補や商品NGに変えない。400・401・403などは自動再試行しない。
- 429の待機期限は同一プロセスのスレッド間で共有する。送信枠の待機中はロックを握り続けず、他スレッドから延長された期限を再確認する。再試行は `RAKUTEN_SEARCH_RETRY` に回数・待機秒数だけを記録し、キーやリクエストURLは記録しない。これは複数PCをまたぐ共有制御ではない。楽天公式の制限は同じアプリID全体で1秒1回以下なので、両店舗・複数PCの同時実行では競合が残る可能性がある。
- 同一商品確認ではJAN一致を優先し、型番・メーカー・商品名による高精度文言一致で補完する。容量・ストレージ容量が違う商品、タイトルでなく説明文にだけ一致容量が列挙されるページ、中古・整備済み・電子書籍は比較候補から除外する。同一店舗は1店舗として数える。
- 店舗数の確認では販売個数・セット数の一致を要求しない（2026-10-07）。同一商品の単品・2個セット・4個セットの出品を店舗根拠にできる。テキスト検索・名称照合からも販売個数表記を外すが、内容量、型番、色、対象年齢、食品ラインは保持する。「食パン2枚焼き」は機能容量のまま。結果・履歴には `pack_count_required=false` と「店舗数確認では個数・セット数不問」を記録する。
- 条件無視出品の店舗数確認では、JAN検索・テキスト検索とも「送料無料のみ」の絞り込みを使わず、送料別の同一商品も数える。在庫あり条件は維持する。結果・履歴には `postage_included_required=false` と「店舗数確認では送料条件不問」を記録する。通常出品の禁止語例外に使う `rakuten_listing_count_for_jan` の送料込み条件は変更しない。
- 検索語と一致判定を分離する。JANで不足する場合、メーカーの二言語表記・法人表記を分けて正規化し、メーカー＋具体的型番、型番単体、詳細商品名、メーカーを必須にしない短い商品名＋容量へ段階的に進む。短い検索では容量より前の商品名を使い、後ろの販促・用途文や「医薬部外品」等の分類表示を必須検索語にしない（2026-10-07）。メーカー内部の数字だけの管理番号は必須検索語にしない。テキスト検索は最大4回、各30件のまま。型番検索が2回あっても短い商品名検索を枠内に残し、必要店舗数に達したら打ち切る。全クエリはUTF-8で128バイト以内にする。
- 名称比較は明確なクーポン・送料無料等の販促表示を除いて行う。既存の全文一致率の基準値は下げず、追加の根拠として「容量より前の商品名中核が完全一致、容量・重量等が完全一致」を使う。中核はメーカー記載があれば8文字以上を必要とする。メーカーが候補に未記載なら、参照商品のメーカー情報があり、12文字以上で2つ以上の具体的な名前要素がある場合だけ補完できる。短い汎用名や容量不明を無条件に通さない。両側に十分な中核名があるのに違う場合は、全文が似ていても型番の一致等の別根拠なしには通さない。
- JAN検索で取得した候補も再利用する。JANが商品名・説明・URLに未記載でも上記の厳しい名称確認に通れば、JAN一致ではなく文言一致の店舗として数える。JAN検索でヒットした事実だけをJANの証拠にしない。結果には「商品名中核一致」の候補件数を残す。付属品・空容器・互換品・別商品とのセット・EX等の版違いは追加の確認対象とし、元商品との矛盾を除外する。元の商品名・説明や禁止語評価は変更しない。
- 同じ店舗にJAN一致と文言一致の両根拠がある場合はJAN一致側に数え、文言一致の表示件数から重複を除く。合計店舗数は引き続き店舗識別子で重複排除する。
- 検索を広げても、別型番・既知の容量・色・対象年齢・食品ラインの矛盾は通さない。内部型番が商品名に出ないときの名称照合は、メーカー一致と強い商品名一致（0.88以上）を必要にする。トースターの「食パン2枚焼き」は機能容量であり、2台セットとは別に扱う。型番が完全一致する場合だけ、機能容量を省略した店舗タイトルも候補にできる。
- `SPF26` / `SPF50+` / `SPF26PA++` は型番として抽出しない（2026-10-07）。SPF・PAは別の性能情報として扱い、双方の商品名に明示されている値が違えば候補から除外する。実際の型番違い（例: `TYU-987` と `TYU-988`）は引き続き除外し、内部品番が省略されている場合だけ既存の厳しい名称照合に進む。名称照合の基準値は下げない。
- 「自然な肌色」「明るい肌色」は別の色として確認する。JAN根拠がなく名称で補完する場合、対象の肌色が候補の商品名に明記されていることを要求する。商品名に複数の肌色が列挙されているだけのページや、肌色が不明なページは名称根拠にしない。JANがあっても明示された肌色・SPF・PAが違うページは除外する。
- 結果の警告・根拠には、検索ごとの「取得件数」「一致候補件数・店舗数」「除外理由」を残す。0店舗でも、検索結果そのものが0なのか、候補から同一と確認できなかったのかを区別できる。複数クエリの同一店舗は重複計上しない。
- 参考最安値は、上の条件で一致し、容量と販売個数・セット数が一致し、在庫あり・送料込・税込で、SKU価格範囲が単一価格と確認できる取得結果だけから計算する。店舗数に含めたセット違いの商品でも、価格比較からは除外し `different_pack_price_items_excluded` に件数を記録する。SKU価格幅がある／片側しかないページや、容量が不明なページを最安値に使わない。検索は各キーワードの上位30件であり、楽天全体の最安値を保証しない。
- 条件無視出品の結果・共有履歴の複数店舗根拠に、`reference_min_price`、対象商品名・URL・店舗・比較範囲・価格比較から除外した件数を記録する。これらは参考情報であり、出品価格、既存商品の目標価格、利益率の計算には入力しない。価格更新本体の比較ロジックは今回変更しない。
- IP許可設定は楽天のアプリ管理で行う。コード更新はIP登録の代わりにはならない。対象PCは登録後に `scripts/diagnose_rakuten_marketplace.py` のHTTP 200を確認する。新コードは更新後に開始する処理から有効。実行中ジョブの停止・再開や過去NGデータの削除は自動では行わない。
- 今回の検証は `py -3.12 tests/run_marketplace_regression.py` を使う。実DB接続とHTTP送信を外側で禁止し、個別の模擬応答だけを許可する。既存の古いE2Eテストには実DBへの自動NG記録経路があるため、通常の `unittest discover` で無防備に実行しない。

読み取りだけで1商品の候補と参考値を確認する例:

```powershell
py -3.12 C:\rakuten\price_system_listing\scripts\rakuten_marketplace_lookup.py --jan 4900000000001 --title "対象商品の正確な名称・容量・個数" --brand "対象ブランド"
```

JAN・商品名・ブランドは実際の対象に置き換える。このCLIは出品・注文・DB更新を行わない。

参照: [楽天の現行公式仕様](https://webservice.rakuten.co.jp/documentation/ichiba-item-search)。参考記事は旧API版や一般化できないキー長の例を含むため、そのまま採用しない。

入口: `scripts/rakuten_listing_prepare.py`

主な引数:

- `--asin`
- `--store`
- `--dry-run`
- `--offline`
- `--store-settings-json`
- `--amazon-result-json`
- `--keepa-result-json`
- `--master-dir`
- `--allow-missing-master`
- `--management-number`
- `--output-json`

`offline` ではDB、Amazon、Keepaへ接続しません。保存済みJSONからpayload生成まで進めます。

PowerShell例:

```powershell
cd C:\price_system_listing

py -u -m scripts.rakuten_listing_prepare `
  --asin B00HLBPOBQ `
  --store rakuten_1 `
  --dry-run `
  --master-dir reference\legacy_listing `
  --allow-missing-master `
  --output-json output\listing\B00HLBPOBQ_dry_run.json
```

### 6.2 preflight

入口: `scripts/rakuten_listing_preflight.py`

```powershell
py -u -m scripts.rakuten_listing_preflight `
  --input-json output\listing\B00HLBPOBQ_dry_run.json `
  --asin B00HLBPOBQ `
  --store rakuten_1 `
  --management-number 20260713214407_187_dab3 `
  --output-json output\listing\B00HLBPOBQ_preflight.json
```

### 6.3 mock execute

入口: `scripts/rakuten_listing_mock_execute.py`

外部通信なしで、実行順序とpayload受け渡しを確認します。

```powershell
py -u -m scripts.rakuten_listing_mock_execute `
  --dry-run-json output\listing\B00HLBPOBQ_dry_run.json `
  --preflight-json output\listing\B00HLBPOBQ_preflight.json `
  --asin B00HLBPOBQ `
  --management-number 20260713214407_187_dab3 `
  --approved `
  --output-json output\listing\B00HLBPOBQ_mock_execute.json
```

failure injection:

- `--fail-step image-download`
- `--fail-step image-validation`
- `--fail-step image-upload`
- `--fail-step item`
- `--fail-step inventory`

### 6.4 real readiness

入口: `scripts/rakuten_listing_real_readiness.py`

```powershell
py -u -m scripts.rakuten_listing_real_readiness `
  --dry-run-json output\listing\B00HLBPOBQ_dry_run.json `
  --preflight-json output\listing\B00HLBPOBQ_preflight.json `
  --mock-result-json output\listing\B00HLBPOBQ_mock_execute.json `
  --asin B00HLBPOBQ `
  --management-number 20260713214407_187_dab3 `
  --store rakuten_1 `
  --output-json output\listing\B00HLBPOBQ_real_readiness.json
```

確認ポイント:

- `readiness_status = ready`
- `ready_for_real_execute = true`
- `blocking_reasons = []`
- `secrets_exposed = false`

### 6.5 real execute plan / real execute

入口: `scripts/rakuten_listing_real_execute.py`

`--execute` がなければ外部処理は行いません。`--execute` があっても、次が揃わなければblockedです。

- `--approved`
- `--confirm-real-api`
- `--allow-live-transport`
- `--confirm-asin`
- `--confirm-management-number`
- `--confirm-store`

plan-only例:

```powershell
py -u -m scripts.rakuten_listing_real_execute `
  --plan-only `
  --approved `
  --confirm-real-api `
  --confirm-asin B00HLBPOBQ `
  --confirm-management-number 20260713214407_187_dab3 `
  --confirm-store rakuten_1 `
  --readiness-json output\listing\B00HLBPOBQ_real_readiness.json `
  --dry-run-json output\listing\B00HLBPOBQ_dry_run.json `
  --preflight-json output\listing\B00HLBPOBQ_preflight.json `
  --mock-result-json output\listing\B00HLBPOBQ_mock_execute.json `
  --asin B00HLBPOBQ `
  --management-number 20260713214407_187_dab3 `
  --store rakuten_1 `
  --output-json output\listing\B00HLBPOBQ_real_execute_plan.json
```

実行時の順序:

1. execution_history start write
2. image upload planned images
3. items.upsert
4. inventory upsert
5. execution_history final write

resume:

- `--resume-after-image-upload`
  - 画像upload済み、item未登録、inventory未登録のときにitem upsertから再開する。
- `--resume-after-item-upsert`
  - item登録済み、inventory未登録のときにinventory upsertから再開する。
- `--manual-image-cleanup-completed`
  - RMS上の画像を手動削除済みと明示するためのガード用。

### 6.6 DB sync

入口:

- CLI: `scripts/rakuten_listing_db_sync.py`
- 本体: `scripts/listing/listing_db_sync.py`

実登録成功後、ローカルDBへ同期します。`--execute` がなければpreviewだけです。

代表画像の実アップロード先は `store_products.rakuten_image_url` / `rakuten_image_path`
へ保存します。画像URLが登録済みの商品は上書きしません。保存先のサブフォルダも保持し、
`rakuten_api_snapshots` の保存期限（30日）を過ぎても注文画面の画像を表示できます。
この保存は `save_snapshot=False` の場合も行います。過去分の補完は Web Orchestrator の
`scripts/repair_product_images.py` を使用します（予定一覧を作成後、明示的に適用）。

```powershell
py -u -m scripts.rakuten_listing_db_sync `
  --result-json output\listing\B00HLBPOBQ_real_execute_result.json `
  --output-json output\listing\B00HLBPOBQ_db_sync_preview.json
```

DB write実行:

```powershell
py -u -m scripts.rakuten_listing_db_sync `
  --execute `
  --result-json output\listing\B00HLBPOBQ_real_execute_result.json `
  --output-json output\listing\B00HLBPOBQ_db_sync_result.json
```

## 7. 主要モジュール

| ファイル | 役割 |
| --- | --- |
| `scripts/listing/models.py` | `AmazonCheckResult`、`KeepaProductData`、`StoreSettings` などのデータ構造。JSON化ヘルパもここ。 |
| `scripts/listing/store_config.py` | 店舗設定読み込み。DB/環境変数/fixtureを扱う。画像数の標準値はここ。 |
| `scripts/listing/master_loader.py` | 旧マスター読み込み。カテゴリ、禁止語、出品済み、属性定義など。 |
| `scripts/listing/amazon_bridge.py` | listing側のAmazon単品確認ブリッジ。`C:\price_system` を直接importしない。 |
| `scripts/listing/keepa_product_client.py` | Keepa Product API取得・パース。画像、offer count、brand/model fallbackなど。 |
| `scripts/listing/listing_evaluator.py` | 出品可否判定。禁止語、過去NG、seller count、必須属性など。 |
| `scripts/listing/common_settings.py` | 全店舗共通設定。`min_avg90_new_offer_count = 3.5` など。 |
| `scripts/listing/attribute_resolver.py` | 楽天属性候補の解決。source/raw_path/evidence/confidenceを保持する。 |
| `scripts/listing/attribute_policy.py` | genre別の属性方針。代表カラーや暫定ジャンル固有ルールをここで閉じる。 |
| `scripts/listing/provisional_genre.py` | category不明時の仮genre候補。間違っても止めにくい近似ジャンルを出す。 |
| `scripts/listing/prohibited_word_masking.py` | 許可フレーズ方式の禁止語判定。元テキストは変更しない。 |
| `scripts/listing/text_sanitizer.py` | Item API用テキストの機種依存文字対策。 |
| `scripts/listing/rakuten_payload_builder.py` | item/inventory payloadの組み立て。 |
| `scripts/listing/image_plan.py` | 画像download/upload計画。標準は1枚。 |
| `scripts/listing/image_downloader.py` | 画像download処理。実行時のみ呼ぶ。 |
| `scripts/listing/image_validator.py` | 画像validation。mockでは実ファイルを見ない構成も可能。 |
| `scripts/listing/rakuten_image_client.py` | R-Cabinet XML/multipart request生成と送信。 |
| `scripts/listing/rakuten_item_client.py` | Item API request生成と送信。send payload sanitizationの最終防衛線。 |
| `scripts/listing/rakuten_inventory_client.py` | Inventory API request生成と送信。 |
| `scripts/listing/rakuten_transport.py` | requests transport、認証ヘッダ、HTTP呼び出し。 |
| `scripts/listing/preflight_service.py` | preflight report生成。 |
| `scripts/listing/mock_execute_service.py` | mock execute report生成。 |
| `scripts/listing/real_readiness_service.py` | 実行準備チェック。認証、API仕様、duplicate guard。 |
| `scripts/listing/real_execute_plan_service.py` | 実API前のplan JSON生成。 |
| `scripts/listing/real_execute_service.py` | ガード付きreal execute本体。execution_historyも扱う。 |
| `scripts/listing/listing_db_sync.py` | 実登録成功後のDB保存。 |

## 8. Item API payloadルール

Item API 2.0 `items.upsert` の送信payloadは、RMS仕様と実APIエラーを踏まえて次を守ります。

- `variants.<variantId>.attributes[]` は `values` 配列を使う。
- `attributes[].value` は送らない。
- `values` は文字列1個でも配列にする。
- `null`、空文字、空配列の属性は送らない。
- 診断用 `resolved_fields` や `resolved_attributes` に `value` が残るのはよいが、送信payloadには出さない。
- `articleNumber.value` にASIN/JAN/EANを安易に入れない。
- 初回パイロットでは `articleNumber.exemptionReason` を送る。
- `articleNumber.value` は送らない。
- `title`、`productDescription.pc`、`productDescription.sp` など送信テキストは機種依存文字をサニタイズする。

サニタイズ例:

| Before | After |
| --- | --- |
| `№` | `No.` |
| `㎝` | `cm` |
| `㎜` | `mm` |
| `㈱` | `株式会社` |
| `①` - `⑩` | `1` - `10` |

代表的なエラーと対応:

| APIエラー | 原因 | 対応 |
| --- | --- | --- |
| `Unrecognized field "value"` | attributesに `value` を送った | `values: [...]` に変換する。 |
| `articleNumber.value or articleNumber.exemptionReason should be mandatory` | articleNumberを完全omitした | `articleNumber.exemptionReason` を送る。 |
| `Machine dependent characters cannot be registered` | `№` などがtitle/descriptionに含まれる | `text_sanitizer.py` で置換する。 |

## 9. Inventory API payloadルール

Inventory APIはSKU管理番号単位で更新します。

確認ポイント:

- variant / SKU管理番号が item payload の variant key と一致する。
- quantity は `max_stock` やstore設定から決まる。標準dry-runでは `4` のケースが多い。
- delivery関連IDは店舗設定で送る/送らないを切り替えられる。
- 実APIでdelivery関連が原因のエラーになった場合は、item payloadとinventory payloadを分けて確認する。

関連ファイル:

- `scripts/listing/rakuten_inventory_client.py`
- `scripts/listing/rakuten_payload_builder.py`
- `reference/rakuten_api/spec_pages/03_在庫API_2.1（InventoryAPI_2.1）/02_inventories.variants.upsert.md`

## 10. R-Cabinet画像ルール

現在の標準運用は「代表画像1枚」です。

- 設定元: `scripts/listing/store_config.py`
- 標準値: `LISTING_IMAGE_LIMIT = 1`
- 店舗別環境変数: `RAKUTEN_1_LISTING_IMAGE_LIMIT`
- listing共通環境変数: `RAKUTEN_LISTING_LISTING_IMAGE_LIMIT`

R-Cabinet送信ルール:

- `fileName` はdestination file nameを使う。
- `filePath` もdestination file nameを使う。
- `fileName == filePath`。
- `.jpg` を含める。
- XML previewにASIN由来名を出さない。
- local cache側のファイル名にASINが残るのは許容。ただし楽天へ送る値には使わない。

一時エラーの再試行（2026-11-19）:

- フォルダ一覧の取得と、同じ保存先への画像上書き送信だけ、HTTP 408・429・500・502・503・504と接続切断・タイムアウトを再試行する。2秒・5秒・10秒待ち、最大3回再試行（初回を含め4回）。成功したらすぐ続行する。
- `Retry-After`があれば指定時間以上待つ。60秒を超える待機指定は短縮して再送せず、その商品の失敗として返す。401・403・証明書エラー、HTTP成功時の業務エラーは再試行しない。
- 画像は毎回ファイルを開き直し、同じフォルダ・ファイル名で`overWrite=true`として送る。商品登録全体のやり直しや新しい画像名の発行はしない。フォルダ新規作成は重複作成を避けるため自動再送しない。
- 各再試行では理由・待機秒数・回数だけ1行記録し、認証情報・送信データはログへ出さない。実装は`scripts/listing/cabinet_retry.py`、検証は`tests/test_cabinet_retry.py`。

例:

```xml
<request>
  <fileInsertRequest>
    <file>
      <fileName>20260713214407_187_1.jpg</fileName>
      <folderId>13584708</folderId>
      <filePath>20260713214407_187_1.jpg</filePath>
      <overWrite>true</overWrite>
    </file>
  </fileInsertRequest>
</request>
```

item payload側のlocation例:

```text
/r_2025042547/listing_test/20260713214407_187_1.jpg
```

full URL例:

```text
https://image.rakuten.co.jp/ecprime500/cabinet/r_2025042547/listing_test/20260713214407_187_1.jpg
```

## 11. Keepaパース仕様

画像:

1. `products[0].images[].l`
2. 各要素で `l` がなければ `m`
3. `images` 全体で有効画像がない場合のみ `imagesCSV`

出力:

- `image_urls`: 採用画像URL。
- `image_source`: `keepa_images` / `keepa_images_csv` / `none`。
- `images_csv`: Keepa rawの `products[0].imagesCSV` の元値。採用URLは入れない。

offer count:

- `current_new_offer_count = products[0].stats.current[11]`
- `avg90_new_offer_count = products[0].stats.avg90[11]`
- `avg90_seller_count` は互換用。厳密なユニーク出品者数ではなく、Keepa `COUNT_NEW` 相当の互換値として扱う。
- `stats.avg90[12]` は中古オファー数なので新品出品者数には使わない。
- `-1`、配列不足、nullは安全にnull扱い。

その他:

- `isAdultProduct` を優先し、旧fixture互換で `isAdult` も見る。
- brand fallback: `brand`、空なら `manufacturer`。
- model fallback: `model`、空なら `partNumber`。
- hazardousMaterials等は診断レポートへ出すが、現時点でNG条件にはしない。

## 12. 出品可否判定

主な判定:

- 旧出品済みなら `already_listed`。
- blacklist / kakoNGは `business_ng`。
- 禁止語一致は `business_ng`。
- Amazon側が `business_ng` / `system_error` の場合、Keepaへ進まない。
- Keepa通信・API・JSON解析などのシステムエラーは `system_error`。
- Keepa正常応答だが商品情報なしは `missing_required_data`。
- `avg90_new_offer_count < 3.5` は `business_ng`。
- `avg90_new_offer_count = null` は即NGにしない。
- 必須属性不足はpayload生成前に止める。

seller count共通設定:

- 正式名: `min_avg90_new_offer_count`
- 定義: `scripts/listing/common_settings.py`
- 標準値: `3.5`
- 旧名互換: `min_avg90_sellers`、`avg90_seller_count`
- 新旧両方ある場合は新名を優先。

## 13. 禁止語と許可フレーズ

旧システムは `クリア -> ク リア` のように空白挿入で禁止語を避けていました。

新システムでは、商品タイトル・説明・属性・payloadの元文字列は変更しません。禁止語判定専用コピーだけで許可フレーズ範囲をマスクします。

関連ファイル:

- `reference/legacy_listing/allowed_phrases_rakuten.json`
- `docs/allowed_phrase_migration_candidates.md`
- `scripts/listing/prohibited_word_masking.py`

診断:

- `allowed_phrase_matches`
- `matched_forbidden_words`
- `matched_separate_check_phrases`
- `required_separate_checks`
- `legacy_spacing_reviews`

重要ルール:

- 許可フレーズに含まれる禁止語だけ無視する。
- 同じ文中の別の禁止語は検出する。
- 長い許可フレーズを優先する。
- payloadへsentinelや空白挿入済み文字列を出さない。
- 未移行の空白挿入ルールがpayloadへ入りそうな場合、本番executeでは止める。dry-runではwarning。

### 2026-09-25: 短いブランド語と効果表現の分離

店舗設定の「禁止語・効果表現の判定方式」で店舗ごとに選択する。初期値は **従来方式** (`legacy`)。未設定・不明な値も従来方式で判定する。試験対象の店舗だけ **新方式** (`contextual_v1`) に切り替え、必要なら従来方式へ戻せる。

保存先は既存の `store_settings.order_fulfillment_settings_json.listing_text_policy_mode`。DBマイグレーションや各PCの `.env` 編集は不要。古いクライアントがこの項目を省略した場合は保存値を維持し、不正な指定値は保存前に拒否する。出品評価は店舗の `StoreSettings` 経由で選択し、判定結果JSONの `store_settings.listing_text_policy_mode` に採用方式を記録する。

**中央Webと全出品担当PCを更新してから試験を始める。** `f48ac80` のみのPCは店舗切替に未対応で新方式を常用する。更新後、店舗1は従来方式のまま、店舗2で新方式を選んで「保存」する。中央Webの反映・再起動は稼働中ジョブを確認して別途行う。既存バッチには最大30秒の店舗設定キャッシュがあるため、比較試験の切替はジョブ停止中に行う。選択を変えるだけでは既存商品や過去NG、ジョブのASIN一覧は変更しない。

以下は **新方式** の仕様。出品時は `scripts/listing/listing_text_policy.py` を経由する。タイトル、PC/SP説明、属性に同じポリシーを適用し、Keepaのブランド欄も確認する。元の商品文言を書き換えて通過させる処理ではない。従来方式は前回変更前の部分一致・効果語判定（属性への必須語追加の有無も含む）を維持する。

- 対象は確認済みの6語 `OU / ＯＲ / イラ / スリー / スキン / スカルプ`。有効な禁止語マスターに含まれる場合だけ、文字列の一部一致ではなく、単語の境界（空白・括弧等）またはブランド欄の単語一致で止める。全角半角と大文字小文字は同一視し、長音符は保持する。
- `Count / Touch / Corn / Performance / ハイライト / スリム / スリーク` 内の部分一致は止めない。日本語の形態素解析やブランドの別名推定は行わない。`OU` 単独、`【イラ】`、ブランド欄の `OR` などは止める。
- `効果 / 効能 / 防ぐ / 改善 / 予防` など単語だけの強制NGを廃止し、治療・消失・効果保証などの表現パターンに分ける。`保湿効果`、`肌の乾燥を防ぐ`、`メイクアップ効果で小ジワを目立たなく見せる`、`乾燥による小ジワを目立たなくする`、`ニキビを防ぐ`、`潤滑効果` はこの表現フィルターでは通過する。
- `ニキビを治す / シミを消す / 病気を治す / 糖尿病を改善 / 絶対に効果がある` などはNG。直後の否定や、限定された見かけ上のメイク効果はその一致箇所に限って扱い、別文のNG表現まで免除しない。その他、既存の生理作用表現（疲労回復、脂肪燃焼等）は引き続き検出する。
- 新しいブランド一致・NG表現は「同一JANが多数出品されている」という理由で免除しない。医薬部外品という区分だけでもNG表現を免除しない。明示的な条件無視出品の選択仕様は変更しない。
- `公式` やその他の禁止語、ブラックリスト、過去NG、販売可能な商品区分・証跡・配送条件等は変更しない。DBの `match_mode` 値自体は変更しない（旧 `contains` の6語を出品評価層で限定解釈）。このポリシーは削除候補の検索には適用しない。

これは運用上の表現フィルターであり、広告の適法性や商品ごとの効能・承認を証明する機能ではない。根拠が必要な表現について根拠を取得したものと扱わない。化粧品の効能範囲や限定条件は[厚生労働省の通知](https://www.mhlw.go.jp/web/t_doc?dataId=00tb7518&dataType=1)および[医薬品等適正広告基準の解説](https://www.mhlw.go.jp/file/06-Seisakujouhou-11120000-Iyakushokuhinkyoku/0000179263.pdf)を参照する。パターン追加時には非医療用途や否定文の誤検知もテストする。

**過去NGは自動解除しない。** 既存のNG記録は初期除外されるため、今回の変更だけでは過去のASINが自動で再出品されることはない。再確認候補の抽出は次の読み取り専用コマンドを使う。

```powershell
py -3.12 C:\rakuten\price_system_listing\scripts\preview_listing_text_policy_past_ng.py --store rakuten_2 --summary-only
py -3.12 C:\rakuten\price_system_listing\scripts\preview_listing_text_policy_past_ng.py --store rakuten_2 --output C:\rakuten\price_system_listing\output\text_policy_past_ng_review.json
```

対象は自動記録のうち、変更した語だけでNGになった旧記録。手動NG・他の禁止語との混在・根拠不足の記録は候補に含めない。候補は「再判定が必要」の意味であり、出品可を意味しない。保存された短い文脈だけで解除せず、別途承認を得て対象を絞り、最新の商品全文と通常の全条件で再判定する。コマンドはDB更新もジョブ作成もせず、既存の出力ファイルも上書きしない。

検証: `py -3.12 -m unittest tests.test_listing_text_policy tests.test_listing_text_policy_modes tests.test_listing_text_policy_past_ng -v`。DB/API送信なしのテストで、実出品による検証ではない。

## 14. 属性解決

属性解決では、payloadへ入れる値だけでなく根拠も保持します。

保持すべき情報:

- `source`
- `raw_path`
- `evidence`
- `confidence`
- `fallback_used`
- `resolution_action`

例:

| 属性 | 方針 |
| --- | --- |
| ブランド名 | `brand` を優先。空なら `manufacturer`。 |
| メーカー型番 | `model` を優先。空なら `partNumber`。EANやASINで代用しない。 |
| 代表カラー | genreごとの方針に従う。ユーザー方針では `-` も許容可能。 |
| シリーズ名 | title/scent/variation等から推定する場合はconfidenceとevidenceを残す。 |
| 原産国／製造国 | `日本製` など明示根拠がある場合のみ自動投入。 |

genre固有ルールは `scripts/listing/attribute_policy.py` に閉じます。他genreへ不用意に波及させないでください。

## 15. 仮ジャンル候補

カテゴリ不明でも止めすぎない方針として、仮genre候補を出せるようにしています。

関連ファイル:

- `scripts/suggest_rakuten_genre_candidates.py`
- `scripts/listing/provisional_genre.py`
- `reference/legacy_listing/catlist_rakuten.txt`
- `reference/rakuten_api/spec_pages/05_ジャンル・商品属性情報検索API/`

方針:

- 正確性より、登録を止めすぎない近似候補を出す。
- confidenceとreasonを必ず残す。
- 仮ジャンルは人間確認対象。
- 間違いが見つかればRMSで編集、またはマスター/ルールへ反映する。

## 16. DB連携

DB接続設定は `scripts/db_config.py` から読みます。

主な環境変数:

- `PRICE_SYSTEM_DB_HOST`
- `PRICE_SYSTEM_DB_PORT`
- `PRICE_SYSTEM_DB_NAME`
- `PRICE_SYSTEM_DB_USER`
- `PRICE_SYSTEM_DB_PASSWORD`
- fallback: `DB_HOST`、`DB_PORT`、`DB_NAME`、`DB_USER`、`DB_PASSWORD`、`PGPASSWORD`

DB syncで扱う主なテーブル:

| テーブル | 内容 |
| --- | --- |
| `amazon_products` | ASIN単位の商品情報、Amazon価格、在庫、配送可否、ギフト可否など。 |
| `store_products` | 店舗別の商品管理番号、SKU、価格、在庫、状態、ASIN紐付け。 |
| `rakuten_api_snapshots` | 実行結果やAPI snapshotの保存。 |
| `stores` | 店舗IDとstore_codeの対応。 |

DB syncの挙動:

- `amazon_products`: `asin` でupsert。
- `store_products`: `store_id + mall_item_code` で既存行を探し、あればupdate、なければinsert。
- `rakuten_api_snapshots`: 実行snapshotをinsert。`--no-snapshot` で抑止可能。
- unique constraint追加などのDB構造変更は勝手に行わない。

## 17. 実績メモ

### B0CN39X1FC

- 初回パイロット候補。
- R-Cabinet画像upload、Item API、Inventory APIの実API検証に使用。
- 代表カラーやItem API payload形式の修正起点になった商品。

主な修正:

- R-Cabinet XMLの `fileName` からASIN由来名を除去。
- Item API attributesを `value` から `values[]` へ修正。
- `articleNumber.exemptionReason` を送る方針へ修正。
- 機種依存文字サニタイズを追加。

### B00HLBPOBQ

- 2件目の成功パイロット。
- management number: `20260713214407_187_dab3`
- genreId: `216102`
- title: `トネ(TONE) 首振クイックラチェットめがねレンチ RMFQ-21 二面幅21mm`
- standardPrice: `3480`
- inventory quantity: `4`
- seller count: `avg90_new_offer_count = 26.0`
- 画像1枚運用で実登録成功。
- DB syncも実行済み。

商品説明はAmazon/Keepa由来のfeatures等を `<br />` 連結したPC/SP説明です。

## 18. よくあるトラブル

| 症状 | 見る場所 | 対応 |
| --- | --- | --- |
| コマンドが止まったように見える | まず単発・短い確認に分解 | preflight、mock、readiness、planを1つずつ実行する。 |
| `No module named scripts` | `scripts/rakuten_listing_prepare.py` | 直接実行時だけrepo rootを `sys.path` に入れる設計。通常は `-m` 推奨。 |
| `Unrecognized field "value"` | item payload / `rakuten_item_client.py` | attributesは `values[]`。 |
| `articleNumber...mandatory` | item payload / spec_pages Item API | `articleNumber.exemptionReason` を送る。 |
| `Machine dependent characters` | `text_sanitizer.py` | title/descriptionの機種依存文字を置換。 |
| R-Cabinet 400 | XML preview / `rakuten_image_client.py` | `fileName == filePath`、folderId、filePath、overWriteを確認。 |
| QPSLimit | image upload loop | retryせず停止。upload間は1.5秒wait。 |
| 画像upload済みでitem失敗 | execution_history | `--resume-after-image-upload` を検討。 |
| item成功でinventory失敗 | execution_history | `--resume-after-item-upsert` を検討。 |
| RMS検索で出ない | RMS反映遅延の可能性 | 少し待って再検索。management numberでも確認。 |
| DB syncしたい | `scripts/rakuten_listing_db_sync.py` | まずpreview、問題なければ `--execute`。 |

## 19. 確認コマンド

短い静的確認:

```powershell
cd C:\price_system_listing

git diff --check
```

AST確認例:

```powershell
@'
import ast
from pathlib import Path

paths = [
    Path("scripts/listing/rakuten_item_client.py"),
    Path("scripts/listing/rakuten_image_client.py"),
    Path("scripts/listing/rakuten_inventory_client.py"),
    Path("scripts/listing/real_execute_service.py"),
    Path("scripts/listing/listing_db_sync.py"),
    Path("scripts/rakuten_listing_db_sync.py"),
]

for path in paths:
    ast.parse(path.read_text(encoding="utf-8-sig"))
    print("AST_OK", path)
'@ | py -
```

対象テスト例:

```powershell
py -B -m unittest tests.test_rakuten_api_transport_payloads -v
```

```powershell
py -B -m unittest tests.test_rakuten_listing_payload -v
```

長い全体テストは必要なタイミングでユーザー側実行にします。

## 20. 迷ったときに見る順番

### API payloadで迷った

1. `reference/rakuten_api/spec_pages/` の該当API `.md`
2. 直近の送信payload JSON
3. `scripts/listing/rakuten_item_client.py` / `rakuten_inventory_client.py` / `rakuten_image_client.py`
4. 実APIエラーの `propertyPath`

### 属性で迷った

1. `reference/legacy_listing/属性定義書.txt`
2. `reference/rakuten_api/spec_pages/05_ジャンル・商品属性情報検索API/03_genres.attributes.get.md`
3. `scripts/listing/attribute_policy.py`
4. `scripts/listing/attribute_resolver.py`
5. 旧登録商品のCSV / RMS export

### カテゴリで迷った

1. `reference/legacy_listing/catlist_rakuten.txt`
2. `scripts/suggest_rakuten_genre_candidates.py`
3. `scripts/listing/provisional_genre.py`
4. Navigation API仕様
5. RMSで人間確認

### 禁止語で迷った

1. `reference/legacy_listing/kinsiword_rakuten.txt`
2. `reference/legacy_listing/allowed_phrases_rakuten.json`
3. `scripts/listing/prohibited_word_masking.py`
4. `docs/allowed_phrase_migration_candidates.md`

### 画像で迷った

1. dry-runの `image_download_plan`
2. real execute planのXML preview
3. `scripts/listing/image_plan.py`
4. `scripts/listing/rakuten_image_client.py`
5. R-Cabinet spec `08_cabinet.file.insert.md`

### 二重実行・再開で迷った

1. `output/listing/execution_history/<management_number>.json`
2. real execute result JSON
3. `scripts/listing/real_execute_service.py`
4. `--resume-after-image-upload` / `--resume-after-item-upsert` の条件

### DB保存で迷った

1. real execute result JSON
2. `scripts/rakuten_listing_db_sync.py`
3. `scripts/listing/listing_db_sync.py`
4. `scripts/db_config.py`
5. `amazon_products`、`store_products`、`rakuten_api_snapshots`

## 21. 今後の運用メモ

- LifeForestの先頭画像ロゴ・送料無料合成は [出品画像加工](listing_image_overlay.md) を参照。実行PCへの依存ライブラリ・画像資産の反映が必要。既存商品の一括更新は行わない。

- 標準画像数は1枚。必要ならstore設定または環境変数で増やす。
- 仮genreは登録を止めないための仕組み。RMS確認後にルールへ反映する。
- 代表カラーは現運用では `-` 許容方針。ただしgenreごとに必要なら見直す。
- 実登録後はRMS目視、必要ならRMSで編集、その結果をルールへ戻す。
- API仕様は `spec_pages` を正とし、実APIで得た差分はこのドキュメントまたは専用docsへ追記する。
- DB syncは実登録成功後の標準後処理候補。まずpreview、次に `--execute`。
