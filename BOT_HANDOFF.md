# GameBot 引き継ぎメモ

## 共通の正本

- GitHub: `https://github.com/lemon013/discordbot`
- 共有するコードは GitHub の `main` を正本とする。
- メインPC・サブPCとも、更新はブランチ → PR → `main` の順で反映する。

## データと秘密情報

- ジュエル、ギフトコード、受取記録などのプレイヤーデータはサブPCで稼働するBotのSQLite DBを正本とする。
- それらのDBは既存のプレイヤーバックアップに含める。
- Botトークンなどの `.env` と、DB・ログ・仮想環境はGitHubへコミットしない。

## 配布

- サブPCのBotは、このリポジトリをGitクローンしたフォルダから起動する。
- `main` が更新された後、サブPCの自動更新処理がGitHubから取得してBotを再起動する。
- 自動更新は未追跡の生成ファイル（Pythonキャッシュ・Bunロック）を理由に止まらない。追跡済みソースの変更や履歴の分岐は安全のため更新を止める。
- 自動更新が機能するには、サブPCの実際の起動フォルダと起動方法の確認が必要。

## 直近の機能

- 管理者: `/admin jewel giftcode` でギフトコードを作成。
- 管理者: `/admin jewel giftlist` で一覧・無効化。
- ユーザー: `/user jewel code` で受取。
- コマンド構文は `/<実行権限> <カテゴリー> <詳細>`。Minecraft・ミニゲーム・VC操作は `/user mc`、`/user game`、`/user vc` 配下に整理する。
- 勉強記録: `/user study start`、`board`、`stop`、`finish`、`rank`。VC退出で自動保存します。学習記録はジュエルと同じSQLite DBに保存され、既存のプレイヤーバックアップに含まれます。
- Botバージョン: `v2.0.0`。

## ChatGPT間の引き継ぎ

会話本文・各PCのローカル作業状態は自動共有されない。新しいChatGPTチャットでは、最初にこのファイルとGitHubの最新PR・コミットを確認する。
