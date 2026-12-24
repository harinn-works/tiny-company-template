# Codex見張りランナー（任意装備）

部下が Codex など PC 上のエージェントの場合の起動経路。部長（ChatGPT等）が仕事Issueへ書いた依頼コメントを PC 側でポーリング検知し、着手宣言を投稿してから Codex CLI を起動／再開し、結果を報告コメントとして同じIssueへ投稿する。PC が起動している間だけ動く（常時稼働・PC遠隔起動・外部公開はしない）。

## 流れ

1. 部長が人間に実装許可を求め、人間が承認する。部長は承認した計画（目的・対象・変更可能範囲・変更禁止・マイルストーン・受入条件）をIssueに記録する。この承認記録コメントには末尾に承認マーカーを付ける（型）：
   `<!-- tc-approval plan=<計画版> approvedBy=human -->`
2. 部長が依頼コメントを書く。本文に `approvalRef=<承認記録コメントのID>` を含め、末尾にメタデータを付ける
   `<!-- tc-request kind=request fromSeat=<部長席> toSeat=<Codex席> rootRequestId=<起点ID> phase=recognition -->`
   ランナーは approvalRef のコメントが同じIssue内に実在し、tc-approval マーカー付きの承認記録であることを照合する。抽出できない・実在しない・承認記録でない依頼は実行せず human_wait を残す
3. ランナーが検知し、着手宣言（依頼ID＋作業中の状態宣言）を投稿してから、読み取り専用サンドボックスで認識確認ターンを実行する。Codex は編集せず、変更対象・手順・受入テスト・質問・逸脱の有無を報告する
4. 部長が報告を承認済み計画と照合する。合致すれば `phase=implementation` の実装依頼を発行し、不一致なら修正依頼（`kind=revision_request`）を送る。部長の「承認」は人間が認めた計画範囲への合致判定であり、範囲拡大・本番・マージ・権限変更は人間へ戻す
5. 実装フェーズは保存済み session ID で `codex exec resume` する。マイルストーン到達で止まり、差分・テスト・verified/unmet/next を報告する。部長が照合して人間へまとめる。次の工程へは人間の承認前に自動進行しない

往復上限は作法どおり（認識確認は完了報告だけ数えて最大3往復、レビュー最大2ラウンド）。上限・human_wait・final で自動往復を止める。これは部長の作法だけでなく、ランナー側でも強制する：同一 rootRequestId の完了報告（kind=report、phase別）を数えて上限に達した依頼、同一rootで human_wait／final が依頼より後に記録された依頼は、実行せず human_wait を残す。

認識確認フェーズは初回・再開とも読み取り専用サンドボックスで実行する（`codex exec resume` には `--sandbox` が無いため、再開時は `-c sandbox_mode="read-only"` で指定する）。実装フェーズは `workspace-write` を明示する。

モデルは config の任意項目 `model` で明示できる。文字列を設定すると、初回・再開とも `codex exec --model <model>` として渡す。未設定または `null` の場合は Codex CLI の既定モデルに任せる。会社アカウントで既定モデルが利用できず HTTP 400 等になる場合は、そのアカウントで利用可能なモデル名を `model` に設定すること。

## 安全側の既定

- 承認参照を照合できない依頼は実行せず、human_wait 報告を残す（`require_approval_ref`）。照合は approvalRef のコメント実在＋tc-approval マーカーまで行い、文字列の有無では通さない
- 同じ依頼IDは二度処理しない。同一席の並行起動はロックで防ぐ
- Codex 起動に失敗したら human_wait を残し、自動再試行しない（状態不明のまま再実装しない）
- session ID は初回実行の JSONL `thread.started` から取得して保存する。`--last` は使わない
- トークンは設定ファイルに書かない。鍵ファイル（`token_file`）か環境変数 `TC_GITHUB_TOKEN` から読む。会社ごとに鍵を分け、対象repoだけの最小権限にする
- 実行時ファイル（config・state・ログ）は PC 上の会社専用ディレクトリに置き、リポジトリに入れない

## 設置（PC側）

1. このフォルダを PC の会社専用ディレクトリへコピーする（例：`C:\Users\<user>\tinycompany\<会社名>\codex-runner\`）
2. `config.example.json` を `config.json` にコピーし、repo・見張るIssue・Codex席番号・承認済み作業ディレクトリ・鍵ファイルのパスを書く。CLIの既定モデルがそのアカウントで使えない場合は、利用可能なモデル名を任意項目 `model` に書く（未設定・`null` なら既定に任せる）。最初は1部屋・部長1席・Codex1席・仕事Issue1件に固定する
3. 動作確認：`python runner.py --config config.json --once --dry-run`
4. 常駐は Windows スケジュールタスクでログオン時に起動する（対話セッション実行が要る環境では `/IT`）。例：
   `schtasks /Create /TN tinycompany-codex-runner /SC ONLOGON /IT /TR "python C:\path\to\runner.py --config C:\path\to\config.json"`
5. Codex の実行経路がラッパースクリプト経由の環境では、`codex_command` にそのラッパーを指定する（引数として `exec ...` 以降が渡る）

PC 停止中は依頼がIssueに残るだけ（Issueがキューの正本）。起動後に失効・重複を検査して有効な依頼だけ処理する。着手が一定時間確認できなければ、部長が未応答として人間へ伝える（作法「着手宣言と未応答検知」）。

## 既知の限界

- 部長と Codex が同一 GitHub アカウントを共有する場合、コメントの名前や fromSeat では本人確認できない。承認参照と計画記録への紐づけで担保し、必要なら送信主体を分ける
- 配送成功・着手・完了は別物。ランナーの報告投稿をもって完了とみなさず、部長が証拠（差分・SHA・テスト）を照合する
