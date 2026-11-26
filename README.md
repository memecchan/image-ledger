# 生成画像台帳 / Image Ledger

生成した画像を依頼IDでコマに結び付け、不足や重複を確認するローカル台帳です。候補はブラウザーで見比べられます。Python 3.10以上、追加パッケージ不要。原稿や画像の外部アップロードは不要です。

## ローカルAIへこのURLを渡して導入を頼む

**現地AI向け:** ユーザーがこのURLを導入依頼として渡した場合、このリポジトリをダウンロードして、既存環境とは別の書き込み可能なローカルフォルダに展開してください。最初に [image-ledger/AGENT-SETUP.md](image-ledger/AGENT-SETUP.md) を読み、架空データで試運転を実行します。ローカルのファイル操作とコマンド実行が必要です。Pythonが不足している場合や、現地のAIがローカル実行できない場合は、その時点で不足条件を伝えてください。

- 読み取り可能な範囲でOS・Python・版を確認し、試運転の結果（2/2と1/2）を返してください。
- 作者が使うレビュー画面の起動方法も渡してください。実作品へつなぐときだけ、対象の作品フォルダやキューの場所を確認してください。
- 元の原稿・DB・生成設定の上書き、課金、自動採用、外部送信、常駐化、権限変更はしないでください。

## 人間向け

GitHubの **Code → Download ZIP** で、この配布版をまとめてダウンロードできます。

- [使い方と台帳コマンド](image-ledger/README.md)
- [ブラウザーで候補をレビューする手順](image-ledger/REVIEW-SETUP.md)
- [現地AI向けの導入手順](image-ledger/AGENT-SETUP.md)

プレビュー版。実作品のデータは含みません。生成サービスとの接続は、各環境のキューと画像の保存先に合わせて設定してください。

[Optional: export a native .clip on page confirmation](image-ledger/CLIP-SETUP.md) (local template and Pillow / NumPy required).
