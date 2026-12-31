# AI_SPEC.md — novel-harness AI 向け詳細仕様・運用ガイド

この文書は、novel-harness の開発・改修・運用を引き継ぐ **AI エージェント（Muse / Grok / その他）向け** の詳細資料です。
人間向けの使い方は `README.md`、設計と版ごとの変更履歴は `DESIGN.md`（版ごとに節を追加していく）を見てください。
この文書には「どう作るか・どう検証するか・どうリリースするか」の手順と、踏みやすい地雷を集約します。

最終更新：2026-12-31（v4.3.0 時点）

---

## 1. プロジェクト概要

- 目的：小説の長編生成を全ローカルで回すための司令塔コンテナ。
- 構成：Synology NAS 上の Docker コンテナ（このリポジトリ）が常時稼働し、LAN 内の推論 PC（Intel Arc Pro B60）で動く **XeStrata**（Qwen3.8-Flash-Next）を HTTP API で呼ぶ。既定は全ローカル完結（BAN リスク回避）。v3.0 から、設定で同意した場合に限り外部 API（Z.ai／さくらの AI Engine）も選べる（#41）。v4.0.0（旧 v3.10）からは任意の OpenAI 互換 API（compat）も追加でき、外部のモデル一覧は /models から自動取得する（PR #64・#65）。compat には無料・有料の判定も課金ガードも持たせない（オーナー判断）。
- 本番は DS1621、ビルドと検証は DediRock VPS 上の Virtual DSM（vDSM）で行い、Docker Hub 経由で本番へ配る。
- 工程フロー（固定・直線）：
  1. 素材・設定の入力（続き作品の場合はアップロード文書が「第0章」になる）
  2. 各章概要の生成 → 人が概要を修正 → 各章を展開（展開計画：詳細概要・開始/終了状態・内容詳細）
  3. 本文生成（1次出力）
  4. 全章そろってから 2次修正
  5. 書き出し（TXT ダウンロード／作品フォルダへ「まとめ.txt」）
- モードは3種：切替（switch。モデル切替を人が行い、コンテナが検知して自動再開）、スレッド（thread。生成と仕上げを分離）、単章（single。指示＋任意で TXT 添付から一括生成）。
- モデルの工程別割り当ては運用側の決め事（解析・概要＝UD-IQ4_XS、1次＝IQ3_S、2次＝UD-Q4_K_XL）で、ハーネスは工程ごとにモデルを強制しない。その時点でロードされているモデルで実行するだけ。

## 2. リポジトリ構成

| パス | 役割 |
|---|---|
| `app/main.py` | FastAPI アプリの土台のみ（アプリ生成・認証ミドルウェア・Host 検査 `_host_ok`・/health・ログイン・起動処理・ルータ登録）。448 行（v1.99 で #16 の分割完了、v2.6 で Host 検査を追加） |
| `app/meta.py` | `APP_VERSION` と Docker Hub URL の正本 |
| `app/jobs_meta.py` | ジョブ種別の表示名の正本（#8） |
| `app/ui/styles.py` / `app/ui/scripts.py` | CSS とインライン JS の定数（#16 段階1） |
| `app/ui/layout.py` | `page()`・`sidebar()` とレイアウト周辺（#16 段階2） |
| `app/ui/helpers.py` | 表示用ヘルパー群（#16 段階3）。依存は helpers → layout → core の一方向 |
| `app/routers/works.py` / `chapters.py` | 作品・章のエンドポイント（#16 段階5） |
| `app/routers/downloads.py` / `settings.py` / `glossary.py` / `artifacts.py` / `live.py` | 書き出し・設定とバックアップ／用語集・成果物・逐次表示 JSON のエンドポイント（#16 段階4） |
| `app/pipeline.py` | 生成パイプライン本体。ジョブハンドラ、状態チェーン、成果物の保存、お知らせ、ワーカー、ジョブ投入（enqueue） |
| `app/llm.py` | 推論サーバーへのクライアント。ストリーミング、ループ検出、/slots 取得、トークン実測。外部向けは `_transport_external`（ストリーミングのみ・業務コードでエラー分類） |
| `app/providers.py` | 接続先とモデルのカタログ（#41）。有効な接続先の判定（同意が無い外部はローカル扱い）、出力上限の頭打ち、帯・通知の文言 |
| `app/prompts.py` | プロンプト定義一式 |
| `app/db.py` | SQLite アクセス層（works / chapters / jobs / artifacts / notices / settings） |
| `php/index.php` | 任意の「本の形」ビューア（Web Station 用）。本番の標準運用ではない（後述） |
| `DESIGN.md` | 設計書＋版ごとの変更履歴。リリースのたびに末尾へ節を追加する |
| `tools/hub_description.py` | Docker Hub 説明文の更新ツール（README 変更時のみ使う） |
| `ai_collab/` | AI 協働用（README＝運用ルール、Grok_to_Muse.md、Muse_to_Grok.md、shared_log.md） |
| `.github/ISSUE_TEMPLATE/` | 確認依頼（confirm_request.md）／実装依頼（implement_request.md） |
| `tests/` | pytest の回帰テスト一式（MOCK_LLM＋一時 DB で独立実行。§3.3 参照） |
| `.github/workflows/test.yml` | GitHub Actions CI（push / PR で pytest を自動実行） |
| `requirements-dev.txt` | テスト専用の依存（pytest）。本番イメージには入れない |
| `docker-compose.dev.yml` | vDSM 検証用（`image: novel-harness:latest` ＋ `build: .`） |
| `docker-compose.yml` | 本番用（Hub イメージ参照） |

バージョンの正本は `app/meta.py` の `APP_VERSION`。設定画面フッターに「novel-harness vX.Y」と出る。

## 3. 開発・検証の作法

### 3.1 ローカルでのモック実行

LLM をモックに差し替えて実アプリを起動し、HTTP で叩いて検証するのが基本形。

- 依存：fastapi==0.141.1、starlette==1.10.0（requirements に明示固定。fastapi 経由の版に任せない）、uvicorn[standard]==0.34.0、httpx、python-multipart==0.0.32（v2.7 で #24 の版上げ。以後の版上げでも pip-audit で既知の脆弱性が無いことを確認する）
- 起動（`app/` ディレクトリで実行）：

```bash
DB_PATH=<data_dir>/harness.db WORKS_DIR=<works_dir> MOCK_LLM=1 \
  uvicorn main:app --host 127.0.0.1 --port 18099
```

- プロキシ配下の環境では httpx が localhost に繋がらないことがある。その場合は `NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost` を付ける（本番コンテナには無関係）。
- テストデータは版ごとに分ける慣習（例：`data78/`、`works78/`）。

### 3.2 モックの仕様と限界（重要）

- モックの概要応答は **第1〜3章で固定**。num_chapters=2 でも章は3つできる。件数の検証は DB から動的に数えること。
- モックは高速すぎて「生成中」の状態を捕捉できない。逐次表示の検証は、部分保存ファイル＋DB の章ステータスを `generating` にして模すか、遅延スタブを使う。
- 遅延スタブ LLM の例：各応答を 2.5 秒遅延させ SSE ストリーミングで返す小さなサーバーを別ポートで立て、接続先をそちらへ向ける。
- 重複概要の検証用スタブの例：制御ファイルの内容で「第0章＋第1章の二重出力」などを返すよう切り替える。
- プロンプト分岐の判定注意：モック判定に使うキーワードは複合条件にすること（例：「構成作家」は概要系と指示書系の両方のシステムプロンプトに含まれる）。

### 3.3 自動テスト（pytest）

- 過去に実際に踏んだ地雷は `tests/` の回帰テストで固定している（Issue #3 で導入）。**PR を出す前・リリース前に必ず `pytest` を通すこと**。GitHub Actions（`.github/workflows/test.yml`）が push / PR で自動実行するので、CI が赤いままマージしない。
- 実行方法（リポジトリルートで）：`pip install -r app/requirements.txt -r requirements-dev.txt` の後に `pytest -q`。
- テストは `MOCK_LLM=1` ＋一時ディレクトリの DB / works で独立して走る（本番データには触れない）。土台は `tests/conftest.py`（env の差し替えは app モジュールの import 前に行う。`DB_PATH` 等は import 時に読まれるため）。
- スモークテスト（`tests/test_smoke.py`）は TestClient の起動でワーカーも立ち上がるため、ファイル名順で最後に実行される前提。他の単体テストはワーカー不在を前提に書くこと。
- 新しい不具合を直したら、再発防止のテストを `tests/` に追加するのが望ましい。
- 現在 **539 件**（v4.3.0 時点）。主な追加分：test_job_status（#22）／test_path_guard（#26）／test_glossary_filename（#27）／test_input_validation（#25）／test_host_allowlist（#28）／パーサー文面保存とリトライ分類（v2.8、PR #36）／復元の書き戻し失敗（v2.9、#37）／test_providers（v2.10、#41 PR ①）／test_external_provider・test_external_settings（v3.0、#41 PR ②）／#44〜#48 の修正テスト（v3.1、PR #53）／test_restore_recovery（v3.2、PR #56）／test_search_sources・test_search_settings・test_web_search_default（v3.3、PR #57）／test_term_check（v3.4、PR #58）／test_fallback_popup・test_popup_routes（v3.5、PR #60）／test_billing_guard・test_billing_settings（v3.6、PR #62）／test_erotic_off（v3.7、#63）／test_job_phase（v3.9）／test_model_autofetch（v4.0.0、PR #64・#65）／test_nonblocking_probe（v4.1.0、PR #67）／ローカル打ち切り検出のテスト3件（v4.1.1、PR #69、test_external_provider に追加）／test_revise_append_slim（v4.2.0、PR #71）／test_erotic_chapter_override（v4.2.2、PR #74）／test_protect_manuscript（v4.2.3、PR #75）／test_reserved_source_name（v4.2.3、#78・PR #93）／test_outline_regen（v4.2.3、PR #91）／test_llm_call_log（v4.2.4、PR #85、#73 段階1）／test_chapter_save_status（v4.2.4、PR #87）／test_final_check_state（v4.2.4、PR #88）／test_plan_keeps_body_state（v4.2.4、PR #89）／test_range_final_chapter（v4.2.4、PR #90）／test_term_check_retry（v4.2.4、PR #92）／test_ui_terms_fixes・test_source_list（v4.2.4、PR #95）／test_reserved_source_migration（v4.2.4、PR #96）／test_forbidden_scope（v4.2.5、PR #98）／test_plan_state_from_code・test_revise_drop_outline・test_llm_call_log_ids・test_missing_work_jobs（v4.2.6、PR #99〜#102）／test_notify_status・test_artifact_badge_limit・test_job_history_labels・test_drop_upload_feedback（v4.3.0、PR #121〜#124）／test_japanese_400_errors・test_webhook_url_format・test_settings_numeric_validation・test_validation_error_japanese・test_notice_search_label・test_ctx_match_slots・test_sequel_drop_source（v4.3.0、PR #133〜#141）。

### 3.4 検証の原則

- **軽いシミュレーションで済ませず、実アプリ／実 DOM で確認する**。配信される HTML に目的の文字列・スクリプトが入っていること、API の実応答、DB の実状態まで見る。
- バージョン確認は設定画面の正確な文字列 `novel-harness vX.Y` で grep する。素の `v1.15` のような grep は CSS の `1.15em` 等に誤検出する。
- JS の変更は、配信 HTML の確認に加えて、判定ロジック単体を node 等で切り出して検証すると確実。

## 4. リリース手順（3点セット必須）

リリースは必ず次の3つをセットで行う。バージョンは `vX.Y` 形式で、`APP_VERSION` を上げる。

**版番号の付け方（2026-12-12 オーナー決定で semver 3桁に整理）**：`MAJOR.MINOR.PATCH` の3桁で付ける。PATCH は小修正・文言直し、MINOR は機能追加・改善、MAJOR は大きな節目（大規模な分割・全体監査の通過など、オーナー判断）。**4.0.0 から適用**し、それ以前（1.x〜3.9）は2桁表記のまま履歴として残す。経緯：3.9 の次を 3.10・3.11 と付けたが、オーナー指摘を受けて semver へ整理し、v4.0.0・v4.1.0 へ改番して旧タグ（3.10／3.11 と中間形の 4.0／4.1）を git／Hub とも削除した（v1.100→v2.0 の改番前例と同じ扱い）。改番した場合も中身が同じならその旨を DESIGN と Issue に明記する。

### 4.1 ① vDSM でビルド → Docker Hub へ push

接続情報：

- ホスト：`dedirock.america.kosen.ac` ポート **25001**（Virtual DSM）
- ユーザー：`Dedi_Rock-Yuichi-VDSM`、鍵認証（`~/.ssh/id_ed25519`）、sudo は NOPASSWD
- SSH / scp は HTTP CONNECT プロキシ経由が必須：
  `-o "ProxyCommand=python3 ~/.ssh/proxy_connect.py %h %p"`（引用符で1引数にすること）＋ `-i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes`
- **scp は `-O` に加えて `-P 25001` が必須**
- Docker は PATH に無い：`/var/packages/ContainerManager/target/usr/bin/docker`（sudo 必須）
- ビルド場所：`/volume1/docker/harness-container`
- 検証コンテナ `novel-harness`：ポート 18080→8080、ボリューム `/volume1/docker/novel-harness/data:/data` と `works:/works`

手順：

1. ローカルでソースを固める（リポジトリルートで）：
   `tar --exclude=.git --exclude=__pycache__ -czf /tmp/harness-src.tgz .`
2. scp で `/volume1/docker/harness-container/src.tgz` へ送り、vDSM 側で `tar xzf src.tgz`。
3. 検証コンテナを更新：`docker compose -f docker-compose.dev.yml up -d --build`
   - **注意**：`docker-compose.dev.yml` の image は `novel-harness:latest`（`yuichi894/` ではない）。手動で `docker build -t yuichi894/...` しただけでは検証コンテナは旧イメージのままになる。必ず compose の `--build` で更新する。
4. `curl http://127.0.0.1:18080/settings` で `novel-harness vX.Y` を確認。
5. Hub へ push：
   `docker build -t yuichi894/novel-harness:vX.Y -t yuichi894/novel-harness:latest .` →
   `docker push yuichi894/novel-harness:vX.Y` と `docker push yuichi894/novel-harness:latest` の両方。

### 4.2 ② Hub 説明文の更新（README が変わった場合のみ）

- README.md / README.en.md に変更が無い版では更新しない。
- 合成方法：README.md の末尾空白を除いたもの ＋ `"\n\n---\n\n"` ＋ README.en.md。上限は **25,000 バイト**。**現行は 24,826 バイトで上限際どい**（v2.6 で実測）。README に追記したら、他の冗長な説明を同量圧縮してから更新すること。
- ツール：`tools/hub_description.py`。vDSM 上で、docker の認証情報（`/root/.docker`）とリポジトリを `/docs` にマウントし、**ビルド済みイメージ（httpx 入り）を `--entrypoint python` で**実行する（素の python:3.12-slim には httpx が無く動かない）：

```bash
sudo docker run --rm --entrypoint python \
  -v /volume1/docker/harness-container:/docs -v /root/.docker:/cfg:ro \
  novel-harness:latest /docs/tools/hub_description.py --apply
```

### 4.3 ③ git commit ＋ 同名タグ → GitHub へ push

- リモート：`ssh://git@ssh.github.com:443/Yakushi894/novel-harness.git`（443 番ポート＋プロキシ＋鍵明示が必須。通常の 22 番は通らない）
- 認証はリポジトリ専用のデプロイキー（書き込み可）＝ `~/.ssh/id_ed25519`
- **push はコマンドラインで sshCommand を渡すこと**。`.git/config` の `core.sshCommand` はセキュリティサニタイザに剥がされることがあるため、config に頼らない：

```bash
git add -A && git commit -m "vX.Y: （変更内容）" && git tag vX.Y
git -c core.sshCommand='ssh -i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o "ProxyCommand=python3 ~/.ssh/proxy_connect.py %h %p"' push origin main --tags
```

- コミット前に `DESIGN.md` へ新しい節（次の連番）を追加し、変更内容・検証方法・「README 無変更のため Hub 説明文は更新しない」等の付記を書く。

### 4.4 本番（DS1621）について

- 本番へはこちらから直接触らない。Hub に push されたイメージを **ユーザーが DS1621 側で引き直して適用する**。本番の適用バージョンは遅れることがある（例：2026-12-04 時点で本番は v3.0、最新は v3.9）。
- 本番の XeStrata 接続先は `http://192.168.10.24:8095`（**末尾に `/v1` は付けない**）。

### 4.5 リリース前チェックリスト（#8 で追加）

- [ ] `pytest -q` が全緑（§3.3。件数も控える）
- [ ] `APP_VERSION` を新しい版へ上げた
- [ ] `DESIGN.md` に新しい節（次の連番）を追加した（過去の節は書き換えない）
- [ ] README を変えた場合のみ Hub 説明文を更新した（合成 25,000 バイト上限を確認）
- [ ] vDSM の実コンテナで起動と該当画面を確認した（バージョン確認は設定画面の `novel-harness vX.Y` の正確な文字列で）
- [ ] Hub へ新タグと latest の両方を push し、digest が一致することを確認した
- [ ] git push 後、`ls-remote` で main とタグが同じコミットを指すことを確認した（タグだけ先行送信される事故がある）
- [ ] 対応する Issue に結果コメントを投稿した。合意で受け入れ条件が変わった場合はコメントだけでなく **Issue 本文の受け入れ条件も更新** した

## 5. 実装の要点と地雷

### 5.1 状態チェーン（最重要の不変条件）

- `pipeline.current_state(work, before_number)` が「指定章より前の最大番号の章の終了状態（無ければ初期文書解析の状態）」を返す。全経路でこれを使う。
- 状態の更新は `pipeline.update_state(...)` が本体（状態更新の呼び出し＋ kind=`state` 保存＋展開計画への実績同期 `_sync_plan_from_body`）。
- **第0章**：続き作品でアップロード文書を登録する章（タイトル「既存文書」、本文は final の `ch000.txt`、終了状態は `ch000_state.txt`）。生成・作り直しの対象外で、生成は第1章から。作品作成フォームにはその旨の明記がある。

### 5.2 成果物（artifacts）の保存仕様

- `save_artifact` は kind ごとに固定ファイル名へ **上書き** し、artifacts 行は新規 INSERT。`latest_artifact` は `ORDER BY id DESC` の最新行を返す。
- 本文系（draft / final / revised）だけは上書き前に前版を kind=`backup` へ退避する（章×種別で最新10件、復元は `POST /artifacts/{id}/restore`）。
- サブフォルダ割当：source 系＝source／prompt＝prompts／draft＝drafts／state＝states／think＝thinking／summary＝summaries／revised＝revised／final＝final／log＝logs／plan・rev_outline＝plans／backup＝backups／check＝checks。
- 列を削る・増やす編集では、INSERT のプレースホルダ数と引数タプルの整合を必ずテストで確認すること（過去に踏んだ）。
- 読み取り・削除は作品フォルダ内だけ（v2.2／#26、詳細は §5.10）。DB の `path` がフォルダ外を指す行は、表示 404・削除は行のみ。

### 5.3 展開計画の節バージョン

- 計画は節（`pipeline.PLAN_SECTIONS`）ごとに版数を数える。保存前に節ごとの本文を前版と比較し、変わった節だけ版数を上げる（設定キー `plan_sec_ver:<章ID>` に JSON で保持）。`_save_plan` と実績同期の両経路から記録する。
- 計画の保存回数は「生成回数＋同期回数」で膨らむ。検証は「章ごとに plan が1件以上あるか」で行うこと。

### 5.4 画面・JS の作法

- 章ページ・作品ページの本文は **f-string** で組み立てる。波括弧を含む JavaScript を本文へ直接書くと SyntaxError になるため、JS は定数（`POLL_SCRIPT`、`FOLD_SCRIPT` 等）として外に置き、`{定数名}` で差し込む。
- ライブ更新：作品ページ・章ページは `live.json` を約4秒間隔で fetch し、dyn-* 領域だけ差し替える（`POLL_SCRIPT`）。ジョブが無くなると `reload: true` が返り、クライアントが1回だけ全体を再読み込みして確定表示にする。
  - ただし **未送信の入力（初期値と違う textarea 等）がある間はリロードしない**（v1.78 の dirty ガード。書きかけの文が消える事故の対策）。この挙動を壊さないこと。
  - dyn-* 領域は差し替えで中身が作り直される。領域内に後付けした DOM（ボタン類）は差し替え後に付け直す設計にすること。
- サイドバーは約10秒間隔で `/sidebar.json` を取得して状態表示だけ更新する。

### 5.5 stage（作品の状態）の表示

- `works.stage` は一部の工程しか更新しない。失敗時はワーカーが `failed` を書くため、別工程の再実行で成功しても stage が残ることがある。
- 表示は `main._display_stage(w)` を通すこと（v1.77）：失敗・停止より後に成功したジョブがある／実行中・実行待ちがある場合は復旧済みとみなし、成果物から進み具合を出す。生の `w['stage']` を直接表示に使わない。

### 5.6 お知らせ（notices）

- `pipeline.add_notice(work, body)` は **直前と同文なら追加しない**（同文連投の防止）。
- ワーカーはジョブの開始・終了・エラー終了をお知らせに出す（工程名＋「キューの残り：N件」）。工程名の対応表の正本は `app/jobs_meta.py`（#8 で一本化）。pipeline は `NOTICE_JOB_LABELS` を、main は `ALL_JOB_LABELS` を、どちらも jobs_meta から import する。**ジョブ種別を追加・変更したら jobs_meta だけを直すこと。**

### 5.7 ジョブとワーカー

- ジョブは `jobs` テーブル経由で単一ワーカー（`pipeline.worker_loop`）が直列実行する。ハンドラは `pipeline.HANDLERS` に登録。
- 停止は jobs 行を `cancelled` にすることで伝播する（`llm.CANCEL_CHECK`）。ワーカーは停止を failed にしない。
- 起動時は `recover_stale_jobs()` が running のまま残ったジョブを回収する。
- **状態遷移は条件つきの1文で統一（v2.1／#22）**：ジョブの状態を無条件に UPDATE しない。停止（`POST /jobs/{id}/cancel`）は `status IN ('queued','running')` のときだけ cancelled にし、対象外なら履歴を書き換えずお知らせで理由を返す。ワーカーの開始は `pipeline.claim_job()`（queued のときだけ running。0件なら実行しない）、終了は `pipeline.finish_job()`、例外時の failed は running のときだけ。成否は `db.run_count()`（影響行数）で判定する。failed 更新が効かなかった場合は「停止された」として扱い、エラーお知らせと Synology Chat 通知を出さない。

### 5.8 ループ検出とトークン配分

- 生成のループ検出は `app/llm.py`（ストリーミング＋プログラム判定）。異常時は本文を保存せず、ログ成果物に残す。項目行（プロパティ行）は判定から除外する。
- トークン配分は `allocate_tokens(ctx)` が正本。移行フラグ `alloc_v2` / `alloc_v3` が両方立つと移行完了扱い。配分を変えるときは保存値と実行時の実効値（`body_max_tokens()` 等）の両方を見る。

### 5.9 PHP ビューアの位置づけ

- 本番の書き出しの正解は、作品フォルダ直下への **「まとめ.txt」書き出し**（v1.74）で、ユーザーの既存「フォルダ一覧 PHP」で開く運用。
- `php/index.php`（本の形に整形するビューア）は任意の別物。ハーネス UI からビューアへ飛ばす連携は v1.75 で撤去済み。**再び組み込まないこと。**

### 5.10 パス・入力・バックアップの安全策（v2.2〜v2.5）

復元した DB は **信用しない**（#26）。DB 内のパスや slug が作品フォルダ外を指していても、読み取り・削除が外に出ないことが不変条件。

- `pipeline.within_works(path)` が関所（realpath で判定）。成果物の表示・プレビュー・ダウンロードは範囲外なら **404**、削除は **DB 行だけ**消して実ファイルに触らない（シンボリックリンク自体も消さない）。`pipeline.read_text()` の最下層でも同じ判定をし、判定できないパスは読まない。注意：WORKS_DIR の外へリンクで実体を置く運用は範囲外として弾かれる（想定しない）。
- `pipeline.valid_slug(slug)` は作成規則どおりの slug のみ許可する（**fullmatch** 判定。`re.match`＋`$` は末尾改行を通すので使わない）。不正な slug の作品削除はフォルダごと消さず、行削除＋お知らせに留める。復元の受け入れ時（`pipeline.audit_paths()`）は範囲外の件数を数えて結果画面に警告する（自動では消さない）。
- 用語メモのファイル名は用語と1対1（v2.3／#27）：`pipeline.glossary_filename()` が「先頭40文字＋sha1 先頭8桁」で作る。対象の特定は `pipeline.glossary_artifacts_for()` に集約（作成側の既存判定も同じ関数を使う）。削除は新名＝basename 完全一致、旧名＝先頭行が `【用語】{用語}` のものだけ本人のものとして扱う（旧名で衝突済みの既存データでも巻き込まない）。
- 素材ファイル名は `pipeline.safe_source_name()` に統一（v2.5／#25）：ドットだけの名前は ValueError（呼び出し側で 400）、先頭のドットは `_` に、長すぎる名前は拡張子を残して **UTF-8 で180バイト** に切り詰める（文字数ではなくバイト数。日本語名でもファイルシステム上限を超えないため）。記号だけの名前は `_` として保存可（従来どおり）。
- 章数・章番号の上限は `pipeline.MAX_CHAPTERS`（既定 **300**、環境変数で変更可。オーナー決定 2026-12-02）に統一。作品作成は範囲外なら 400、メタ保存・章追加・範囲生成はお知らせで止める。範囲生成は未作成の章まで進める用途があるため、既存章数では切らない。
- バックアップの DB は sqlite3 のオンラインバックアップで取る（v2.4／#23）：`routers/settings.py` の `_snapshot_db()` が `Connection.backup()` で一時ファイルに一貫したコピーを作り、zip に入れた直後に消す。稼働中 DB ファイルの直接コピーはしない（WAL チェックポイントも不要）。取得中は DB とほぼ同じ大きさの空きが一時領域に要る。
- 復元の works/ 書き戻し（2巡目）はファイル単位で例外を受け止めて続行する（v2.9／#37）。例外は種類を列挙せず `except Exception` とする（OSError／BadZipFile／zlib.error と列挙漏れが続いたため）。失敗は件数とパスを結果画面に表示し、書き込み用に開けた後に失敗した断片ファイルは作品フォルダ内の通常ファイルに限って削除する（開く前の失敗では既存ファイルに触らない）。後処理（init_db／行整理／audit 警告）はワーカー一時停止の内側で必ず実行する。

### 5.11 認証と Host 検査（v2.6／#28）

- `UI_TOKEN` 未設定なら `authed()` は常に真（ログイン全面バイパス）。これは LAN 内運用の既定として意図したもの。
- `UI_TOKEN` が **空のときだけ**、`main._host_ok()` が `/health` 以外の全リクエスト（GET を含む）の Host を検査する（DNS リバインディング対策。GET も対象なのは `/backup` や原稿の読み出しを守るため）。許可は IP 直書き／`localhost`／ドットを含まない名前／`.local`／環境変数 `UI_ALLOWED_HOSTS`（カンマ区切り）。外れたら 403（理由と案内つき）。**ホスト名（MagicDNS 名・独自ドメイン）で UI を開く環境は `UI_ALLOWED_HOSTS` の設定が必須**。
- `UI_TOKEN` 設定時は Cookie（HMAC 由来のセッション値、#14）と Origin チェックで守るため Host 検査はしない。

## 6. AI 協働ルール

- 明確な依頼・確認は Issue テンプレート（`.github/ISSUE_TEMPLATE/`）を使う。ラベルは `confirm` / `ai-collab` / `implementation`。
- 細かい進捗メモや引き継ぎは `ai_collab/` に追記する（Grok→Muse は `Grok_to_Muse.md`、Muse→Grok は `Muse_to_Grok.md`、共通ログは `shared_log.md`）。
- コード変更は PR で行う。**PR ではバージョン番号（APP_VERSION）を上げない**。リリース（4章の3点セット）は Muse 側が行う。
- 実績のある流れ（#22〜#28 で確立）：Grok が監査・起票 → Muse が実施提案 → Grok／Claude が相互レビュー → Claude が PR 実装 → Muse がコード精読＋手元 pytest でレビュー → オーナーが論点（仕様の既定値など）を判断 → マージ（オーナー本人が行うか、オーナーの明示 OK で Muse が行う）→ Muse が版を付けてリリース。提案と実装が食い違う場合は、PR 側で理由を明示し、提案者の確認を取ること（#25・#28 で実績あり）。
- Grok の実装依頼への対応方針を Muse が提示し、ユーザーの判断で進める／止めるを決める（例：Issue #2「小さなUX改善案」は、Muse の計画提示後に Grok 自身が提案1・2・4を実装し、2026-11-28 に v1.79 として main へ反映された。提案3（トースト通知）は未実装で、やる場合は簡易版（リロード後表示）からが推奨）。

## 7. 禁止事項・注意

- 秘密情報（パスワード、トークン、鍵の中身）をリポジトリ・Issue・ai_collab に書かない。接続に必要なのは「置き場所」までの情報に留める。
- `DESIGN.md` の過去の節を書き換えない。訂正は新しい節か、該当節への明示的な訂正追記で行う。
- 本番 DS1621 へ直接デプロイしない（4.4 参照）。
- 生成パイプライン（pipeline / prompts / 状態チェーン）への変更は、依頼範囲が UI のみの場合は行わない。
- DB スキーマを変える場合は、既存データの移行（既存作品が壊れないこと）を必ずモックで確認する。
- force push はしない。履歴は1コミット＝1変更の分かる形に保つ。
