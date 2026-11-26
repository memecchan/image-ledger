# 作家向け：生成画像レビューの使い方

画像台帳と一緒に配布する、ブラウザで使うローカルのレビューツールです。コマを選ぶと候補が並び、クリックすると原寸で見られます。依頼ごとの予定枚数・回収数・不足も確認できます。写植やコマ枠を編集する制作レビューとは別のツールです。

## まずサンプルを見る

`image-ledger/` を開き、Python 3.10以上で実行します。以下はWindows PowerShell用。macOS/Linuxでは `python3` に読み替え、試験DBには `mktemp -d` で作った新規フォルダを使ってください。

```powershell
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ("image-ledger-review-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $testRoot | Out-Null
$db = Join-Path $testRoot "demo.sqlite3"
python -B demo.py --db "$db"
python -B review.py --db "$db" --project demo --allow-adopt
```

起動時に表示される `http://127.0.0.1:8765/` を**同じPC**のブラウザで開きます。P01-01には候補2枚、P01-02には1枚（不足1）。「この候補を採用」で選んだ画像に「採用中」が付きます。別の画像への変更もできます。 `--allow-adopt` を付けなければ閲覧専用です。

## 実作品の台帳とつなぐ

つなぎ先はURLや画像のアップロードではなく、**台帳のDBファイルと作品ID**です。架空デモとは別の、設定済みの実作品DBを使います。下のパスと作品IDは例なので、[現地AI向け導入手順](AGENT-SETUP.md)で決めた値に置き換えてください。

```powershell
$db = "D:/Manga/my-manga-ledger.sqlite3"
$project = "my-manga"
python -B review.py --db "$db" --project "$project" --allow-adopt
```

- 生成の受け取りを自動にする場合は、別ターミナルで同じ `--db` と作品IDを使い、`python -B ledger.py --db "$db" watch-archives "$project" "D:/Manga/review-inbox"` を起動します。受け取り先は実際のフォルダを指定してください。
- キュー登録や受け取り側で登録が済んだら、レビュー画面を再読み込みします。候補を追加しても採用は上書きされません。ブラウザで採用すると同じDBに保存され、CLIの `candidates` や読み取りMCPからも確認できます。
- 終了は起動したターミナルで Ctrl+C。再開は同じコマンドです。ポートが使用中なら `--port 8766` を追加し、ターミナルに出たURLを使ってください。

## データと操作の範囲

- 画像はブラウザに外部送信せず、同じPCの台帳から表示します。原稿編集・候補削除・画像生成はできません。
- `--allow-adopt` は作家の手動利用向けで、アカウント認証ではありません。同じPCで動く他のアプリへの権限分離が必要なら閲覧専用で使ってください。MCPに採用機能はありません。
- iPadや他のPC、ホストされたSiteからはこのローカルURLを開けません。DBには原寸画像があるので、ポート転送・トンネル・Git・公開フォルダで共有しないでください。

[Optional: export a native .clip on page confirmation](CLIP-SETUP.md) (local template and Pillow / NumPy required).
