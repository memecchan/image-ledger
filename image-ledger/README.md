# 生成画像台帳 / Image Ledger

同じPCの作家とAIが使う、ローカルの候補台帳です。AIを一度も呼ばなくても、依頼IDにひもづいた画像の回収・整合確認・重複排除・進捗集計が動きます。Python 3.10以上、標準ライブラリのみ。クラウド連携・生成サービスへの送信・課金はしません。

## 手持ちのAIに導入を頼む

[現地AI向けの導入・運用指示](AGENT-SETUP.md)の冒頭を、リポジトリや配布フォルダと一緒に渡してください。既存環境の確認、架空データでの試運転、キュー・画像保存先への接続、引き継ぎまでを順に案内しています。

## 作家がブラウザでレビューする

[レビュー画面の起動・台帳への接続](REVIEW-SETUP.md)に、作家向けの操作手順があります。レビュー画面は同梱の `review.py` で起動します。台帳と同じDBと作品IDを指定すれば画像をアップロードする必要はありません。

## すぐ試す（Windows PowerShell）

このフォルダで実行します。DBはリポジトリ外の既存の書き込み可能な場所に置いてください。

```powershell
$db = Join-Path $HOME 'image-ledger-demo.sqlite3'
python demo.py --db "$db"
python ledger.py --db "$db" status demo
python review.py --db "$db" --project demo
```

ターミナルに出る `http://127.0.0.1:8765/` を同じPCで開き、コマを選ぶと画像が並びます。サンプルは架空の2コマで、一方が2/2枚、もう一方が1/2枚です。レビュー画面は既定で閲覧専用です。作家がブラウザで採用するには `--allow-adopt` を付けて起動します。CLIの `adopt` も使えます。DBは元画像を含むので、Gitや公開共有フォルダには置かないでください。同じOSアカウントで動くAIとの境界は権限分離ではなく運用上の境界です。AI向けには `register`、`ingest`、`status`、`candidates` のみに絞って渡し、他を任せないでください。

## 通常運転

1. `python ledger.py --db "$db" register demo P02-01 local task-001 4` で入稿先と予定枚数を固定。出力された `job` を保存します。登録ID・生成ID・seedは文字列のまま扱います。
2. 手動で `python ledger.py --db "$db" ingest JOB_ID output-01 PATH_TO_IMAGE --seed 0001` と渡すか、下記の受け取り形式で自動投入します。紐づけ不明の画像は `inbox-add PATH_TO_IMAGE` で隔離できます。
3. `status demo` が予定／回収／不足／候補の枚数、`candidates demo P02-01` が候補と来歴を返します。同じ返り値の再送は無変更。同じ出力IDに異なる画像が来たら止めます。同じ画像のバイト列は候補一覧で一つにまとめますが、別の出力IDなら来歴と回収枚数に残します。
4. 作家が `adopt demo P02-01 JOB_ID output-01` で採用。新規候補の入庫で採用は変わりません。`extract SHA256 OUTPUT_FILE` は原寸画像を新規ファイルに書き出します。原稿、写植、配置は台帳の対象外です。

各コマンドは `python ledger.py --db "$db"` に続けて使います。AIに渡す指示例：「このフォルダで unittest とデモを実行し、demoの不足コマをJSONから報告してください。生成・採用・原稿変更はしないでください。」

## 同じPCのAIをつなぐ（MCP）

MCPの **stdio** に対応したクライアントから、次のようにローカルで起動します。先に上のデモでDBを作り、`python` がクライアントの環境から見えない場合は Python 実行ファイルの絶対パスを指定します。下は `mcpServers` 形式を採用するクライアントの記入例です。設定名はクライアントによって異なります。

```json
{
  "mcpServers": {
    "image-ledger": {
      "command": "python",
      "args": ["-B", "D:/Tools/image-ledger/ledger_mcp.py",
               "--db", "D:/Projects/image-ledger-demo.sqlite3",
               "--project", "demo"]
    }
  }
}
```

- 初期状態は読み取り専用。`ledger_status` で回収状況、`ledger_candidates` で選んだコマの候補一覧を読めます。
- 候補を追加したい場合だけ、既に作った専用の受け取りフォルダを `"--inbox", "D:/Projects/image-staging"` として引数に足します。`ledger_receive` に登録済みのジョブID、出力ID、画像のファイル名だけを渡します。受け取りフォルダの外や別作品のジョブはツールから使えません。同じ入力は再送しても増えません。
- 採用・削除・生成・外部送信はMCPに公開しません。クラウドだけで動くクライアントからはこのローカル版に接続できません。受け取りフォルダは信頼できるローカルの書き込み元だけにし、MCPの制限はクライアントが独自に持つファイルアクセス権まで制限するものではありません。
- 自動取り込みだけならMCPは不要です。次の `watch-archives` はエージェントを起動せずに動きます。

## プロンプトキューと紐づける

生成する前に、キューからコマ番号と依頼IDを台帳へ渡します。最低限のJSON例：

```json
{
  "schema": "image-ledger-queue/1",
  "project": "demo",
  "items": [
    {"request_id": "job-001-r01", "panel": "P17-03", "source": "local", "expected": 4}
  ]
}
```

```powershell
python queue_import.py --db "$db" prompt-queue.json
```

プロンプト本文は台帳へコピーせず、4項目だけ使います。`request_id` は生成サービスが結果を返す前に、キュー側で決める文字列です。旧キューのようにコマ番号・アイテムID・版が分かれている場合は、アイテムIDと版から固定の依頼IDを作ってください。同じ依頼の再登録は無変更。コマ番号や予定枚数を変えた別の依頼には別IDを振ります。矛盾のある一括登録は全体を取り消します。

生成スクリプトにはこの依頼IDを渡したままにし、画像を書き終えたら次のコマンドを実行します。サービス側の出力IDがあれば各画像にそのIDを使えます。次の `--task` はサービスから後で返るジョブIDではなく、上の `request_id` と同じ値です。

```powershell
python drop.py --root "D:/Projects/ledger-inbox" --project demo --panel P17-03 --source local --task job-001-r01 --image out-001 "D:/Results/output.png" --seed out-001 0007
```

`--image ID PATH` は繰り返し指定できます。seedが不明なら `--seed` は省略。結果票を手書きする必要はありません。コピーを完全に用意してから一括で監視フォルダへ出し、同じ一式の再送は同じ箱を使います。watcher を動かすと画像が候補欄に入ります。元画像は変更しません。接続先によるダウンロード方法は範囲外です。

## フォルダから自動受け取り

`python ledger.py --db "$db" watch-archives demo DIRECTORY` で、その直下にある各バッチフォルダの `receipt.json` を監視します。画像を最後まで保存してから、JSONを一時名からリネームして完了を通知してください。各画像は同じフォルダの `<id>.png` または `<id>.webp`。未登録のジョブや不一致は保留になり、後から直せます。小分けの返却は別バッチフォルダに追加するか、JSONを置き換えます。失敗したバッチの一部分だけを登録することはありません。

```text
schema = image-ledger-receipts/1
source = registerで指定した生成元
taskId = registerで指定した生成ID、または台帳に登録したキューのrequest_id
panelId = registerで指定したコマID
receipts = [{id, format, width, height, sha256, bytes, seed?}, ...]
```

手動取り込みは `import-archive demo PATH_TO_MANIFEST`。予定枚数が記録されていない旧データは、事前登録するか、明示的に `--expected N` を指定します。ファイル名や見た目からコマを推測しません。チェックはSHA-256、実バイト数、コンテナ、寸法まで。全画素のデコード検査や目視QAではありません。現版はPNG/WebPのみ。公式生成先の自動取り込み、複数人認証、公開ホスティングは未実装です。

## 前身との互換性

Windowsの前身で使っていた `contest-original-archive/1` と `archive-observation.json` をそのまま読めます。旧記録の絶対パスやURLはたどらず、同じフォルダにある対応画像だけを照合します。取り込めるのは確認できる事実だけで、旧データの採用や生成完了レシートを推測しません。旧処理からは、コマ／生成／出力IDの分離、バイト列照合、採用と回収を別状態で扱う約束を継承しました。機種や作品に固定されたWindowsパス、画像、認証情報は入っていません。

検証: `python -B -m unittest -v`。Windowsの実データでも原寸4枚の照合・登録と再投入0件を確認しました。実データと検証DBはこのリポジトリに含めません。デモと実検証は別です。

[Optional: export a native .clip on page confirmation](CLIP-SETUP.md) (local template and Pillow / NumPy required).
