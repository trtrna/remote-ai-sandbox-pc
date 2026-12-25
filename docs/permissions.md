# 権限と安全対策

AIと各プログラムに何を許可し、何を防ぐのかをまとめています。この構成を採用した理由は、[設計方針と技術選定](design.md)を参照してください。

## 基本方針

1. **AIに渡す認証情報は、Claudeのトークンだけにする。** DiscordとGoogle Driveの認証情報は、管理プログラム（`supervisor`）だけが使います。
2. **認証情報ごとに、使えるプログラムを1つに限定する。** 同じ認証情報を複数の場所に置きません。
3. **PCの操作は、決められた経路からだけ受け付ける。** 許可された利用者の指示を `dispatch` が送ったときだけ実行します。AIからは操作できません。

## 想定するリスク

| 区分 | 内容 |
| --- | --- |
| 対象 | AIの誤操作、指示の範囲を超えた操作、AIが変更した設定の次の作業への影響、認証情報の漏えいによる被害の拡大 |
| 対象外 | 外部からの標的型攻撃、家庭内LANからの偽の起動報告 |

## 利用者の権限

操作できる利用者は、Raspberry Pi上の設定ファイル（`people.toml`）で管理します。登録されていない利用者からの操作には、応答しません。この設定はDiscordからは変更できません。

権限は2種類です。`admin` はすべての操作を、`viewer` は `/status` だけを実行できます。

| 操作 | コマンド | 確認ボタン |
| --- | --- | --- |
| 状態を見る | `/status` | 不要 |
| 作業を予約する | `/task` | 不要 |
| PCを起動する | `/start` | 不要 |
| 開始前の作業を取り消す | `/cancel` | 不要 |
| Windowsで起動する | `/windows` | 必要 |
| 電源を切る | `/shutdown` | 必要 |

確認ボタンは、指示した利用者が2分以内に押した場合だけ有効で、1回しか使えません。

## 実行前チェック

PCで作業や操作を実行するのは、次の7つの条件をすべて満たした場合だけです。

| # | 項目 | 確認するプログラム | 条件 |
| --- | --- | --- | --- |
| 1 | 利用者 | `dispatch` | 登録された利用者で、操作に必要な権限がある |
| 2 | 確認ボタン | `dispatch` | Windowsでの起動と電源オフでは、指示した利用者が2分以内に確認ボタンを押した |
| 3 | 送信元 | `supervisor` | 連絡用チャンネルに、`dispatch` のBotが投稿した。人やWebhookの投稿は受け付けない |
| 4 | 宛先、形式、期限 | `supervisor` | 作業用Linux宛てで、作業IDの形式が正しく、期限内である（時計のずれは2分まで許容） |
| 5 | 重複 | `supervisor` | 処理済みの作業ではない |
| 6 | 操作の内容 | `supervisor` | 許可された操作である。AIの作業では、モデルとファイルの保存場所も許可されている。Windowsでの起動では、起動先が正しい |
| 7 | 実行できる状態 | `supervisor` | ほかの作業を実行中でない。AIの作業では、空き容量が足りていて、指示と仕様をGoogle Driveから読み込める |

電源オフは作業中でも実行できるように、7の対象から外しています。

### 条件を満たさない場合

| 条件 | 応答 | 再送 |
| --- | --- | --- |
| 形式が壊れている、送信元や宛先が違う | 応答しない（ログにだけ残す） | しない |
| 期限切れ、作業中、容量不足、Google Driveの通信エラー | 一時的な拒否として応答する | 後で再送し、設定した回数（初期値は3回）拒否されたら取り消す |
| 処理済みの作業 | 保存済みの応答を再送する | しない |
| 許可されていない操作、モデル、保存場所 | 拒否として応答する | しない。作業を取り消して利用者に知らせる |

## プログラムごとの権限

外部と通信するプログラムごとに、専用のOSユーザーを用意しています。

### Raspberry Pi

| ユーザー | 役割 | 許可すること | 許可しないこと |
| --- | --- | --- | --- |
| `frontend` | 利用者とのやり取り | 自分のBotのトークンを読む。コマンドを `dispatch` に渡す | 連絡用チャンネルに投稿する。作業の状態を直接変更する |
| `dispatch` | 作業の順番と状態の管理 | 自分のBotのトークンを読む。利用者の権限を確認する。PCに指示を送り、起動する | 利用者の登録を変更する |
| 管理者 | 保守 | `sudo`、設定とトークンの変更 | — |

### 作業用Linux

| ユーザー | 役割 | 許可すること | 許可しないこと |
| --- | --- | --- | --- |
| `supervisor` | AIの起動、成果物の検査、電源の操作 | 自分のBotのトークンとGoogle Driveの認証情報を読む。polkitで許可した操作を行う | `sudo` を使う。`/home` を読む。自分のプログラムを変更する |
| `ai` | AIの作業 | 指示を読む。作業ごとのホームディレクトリと、成果物用のディレクトリに書き込む。HTTPSで通信する | `sudo` を使う。Claudeのトークン以外の認証情報を読む。ディスクなどの機器に直接アクセスする。Claude Codeの本体と管理設定を変更する |
| `admin` | 保守 | `sudo`、更新、トークンの変更 | 自動ログイン |

polkitで `supervisor` に許可しているのは、次の操作だけです。

- `ai-task.service`（AIの作業）と `sbx-boot-windows.service`（起動先の変更）の起動
- 電源オフと再起動

`sbx-boot-windows.service` は、起動先がWindowsであることを確認してから、次回の起動先を変更します。確認できない場合は、何も変更しません。設定は [`50-sbx-supervisor.stage3.rules`](../deploy/linux/polkit/50-sbx-supervisor.stage3.rules) にあります。

### Windows

| ユーザー | 役割 | 許可すること | 許可しないこと |
| --- | --- | --- | --- |
| `sbx-reporter` | Windowsが起動したことの報告 | Raspberry Piに起動時刻を送る | 管理者の操作。普段使いのユーザーのファイルを読む |

`dispatch` は、次の条件をすべて満たす報告だけを受け付けます。

- 登録されたWindowsのIPアドレスから届いた
- Windowsの起動を待っている状態である
- 起動時刻が、待ち始めた時刻より後である

## AIの実行環境

| 対策 | 内容 |
| --- | --- |
| 書き込みの制限 | 書き込めるのは、`/home/ai`、成果物用のディレクトリ、作業専用の一時領域だけ |
| 権限の追加の禁止 | 起動後に新しい権限を得られない（`NoNewPrivileges`） |
| 機器へのアクセスの制限 | ディスクやGPUなどの機器を利用できない（`PrivateDevices`） |
| 時間の制限 | 30分で強制終了する |
| 設定の分離 | 作業ごとに空のホームディレクトリを作成する |
| 起動前の確認 | ファイアウォールが有効でなければ起動しない |
| 成果物の検査 | 認証情報と思われる内容を含むファイルは、Google Driveに保存せず、利用者に知らせる |

設定は [`ai-task.service`](../deploy/linux/systemd/ai-task.service) にあります。

## 認証情報

| 認証情報 | 使うプログラム | 漏えいした場合の影響 | 無効化する方法 |
| --- | --- | --- | --- |
| `frontend` のBotのトークン | `frontend` | 偽の通知を送られる。PCには指示できない | Discordで再発行する |
| `dispatch` のBotのトークン | `dispatch` | **PCに指示できる** | Discordで再発行する |
| `supervisor` のBotのトークン | `supervisor` | 偽の報告を送られる。PCには指示できない | Discordで再発行する |
| GoogleのOAuthクライアント | `supervisor` | 単体ではほぼ影響がない | Google Cloudで再発行する |
| Google Driveの更新トークン | `supervisor` | サブのアカウントのファイルと、共有した指示を読まれる。このアプリが作成したファイルは変更される可能性がある | サブのアカウントで連携を解除する |
| Claude Codeの長期トークン | `ai`（作業中だけ） | 契約の利用枠を使われる | トークンを無効化する |

Google Driveの更新トークン以外は、管理者だけが読めるファイルに保存し、systemdの `LoadCredential` で必要なサービスにだけ渡します。更新トークンは書き換わることがあるため、`supervisor` だけが読み書きできる場所に保存します。

## 外部サービスの設定

### Discord

| 対象 | 設定 |
| --- | --- |
| サーバー | 非公開にし、利用者と3つのBotだけを参加させる |
| 連絡用チャンネル | `dispatch` と `supervisor` のBotだけに投稿を許可する。`frontend` のBotには見せない |
| Botの権限 | 管理者、サーバー・チャンネル・ロール・Webhookの管理、全員へのメンションを許可しない |
| Message Content Intent | `dispatch` と `supervisor` のBotだけ有効にする |
| AIが作成した文章 | 文字数を制限し、メンションとリンクを無効にして投稿する |

サーバーの所有者の投稿は、チャンネルの権限では禁止できません。連絡用チャンネルに投稿しても、実行前チェックの3で拒否されます。

### Google Drive

メインのアカウントとは別に、サブのアカウントを使います。

| ファイル | 保存先 | `supervisor` の権限 |
| --- | --- | --- |
| 指示と仕様 | メインのアカウント（サブのアカウントに閲覧だけを許可） | 読み取り |
| 作業の報告と成果物 | サブのアカウント | 自分で作成したファイルの読み書き |

AIはGoogle Driveに直接アクセスできません。指示の読み込みと成果物の保存は、`supervisor` が行います。

## ネットワーク

### 作業用Linux

送信はユーザーごとに制限し、許可していない通信はすべて拒否します。

| 宛先 | `supervisor` | `ai` | 管理者と更新用のユーザー |
| --- | --- | --- | --- |
| DNS（指定したサーバー） | 可 | 可 | 可 |
| HTTPS | 可 | 可 | 可 |
| 家庭内LANなどのプライベートアドレス | 不可 | 不可 | 不可 |
| そのほか | 不可 | 不可 | 不可 |

- 時刻の同期とDHCPは、それぞれ専用のユーザーと `root` にだけ許可します。
- 外部からの接続は受け付けません。
- 有線LANとIPv6の通信は、すべて拒否します。

設定は [`nftables.conf`](../deploy/linux/nftables.conf) にあります。

### Raspberry Pi

| 方向 | 相手 | 用途 |
| --- | --- | --- |
| 受信 | 登録されたWindowsのIPアドレス | 起動の報告 |
| 受信 | 家庭内LAN | SSH（公開鍵認証だけ） |
| 送信 | インターネット（HTTPS） | Discord |
| 送信 | DNS、NTP、DHCP | 名前解決、時刻の同期、アドレスの取得 |
| 送信 | 家庭内LANのブロードキャスト | PCの起動（`dispatch` だけ） |
| 送信 | インターネット（HTTP） | OSの更新（更新用のユーザーだけ） |

これ以外の通信は拒否します。

## ファイルとディレクトリ

プログラムと設定の所有者は `root` にし、実行するユーザーからは変更できないようにしています。

### 作業用Linux

| パス | 所有者:グループ | 権限 | 内容 |
| --- | --- | --- | --- |
| `/opt/supervisor/` | `root:root` | `0755` | 管理プログラムの本体 |
| `/etc/supervisor/` | `root:supervisor` | `0750`（ファイルは `0640`） | 管理プログラムの設定 |
| `/etc/supervisor/credentials/` | `root:root` | `0700`（ファイルは `0600`） | BotのトークンとGoogleのOAuthクライアント |
| `/var/lib/supervisor/` | `supervisor:supervisor` | `0700` | 作業の記録、検査中の成果物、Google Driveの更新トークン |
| `/srv/ai-inbox/` | `supervisor:ai` | `2750`（ファイルは `0640`） | AIに渡す指示と仕様 |
| `/srv/ai-outbox/` | `ai:supervisor` | `2750`（ファイルは `0640`） | AIの報告と成果物 |
| `/home/ai/` | `ai:ai` | `0700` | AIの作業領域 |
| `/home/ai/runs/<task_id>/` | `ai:ai` | `0700` | 作業ごとのホームと作業場所。新しいものから3つ（初期値）を残す |
| `/etc/ai-task/` | `root:root` | `0755` | AIの実行に使う設定 |
| `/etc/ai-task/credentials/` | `root:root` | `0700`（ファイルは `0600`） | Claude Codeの長期トークン |
| `/etc/claude-code/` | `root:root` | `0755` | Claude Codeの管理設定の保存場所 |
| `/etc/claude-code/managed-settings.json` | `root:root` | `0644` | 権限の確認をすべて省略するモードの禁止など |
| `/usr/local/lib/ai-task/` | `root:root` | `0755` | AIの起動、ファイアウォールの確認、古い作業の削除を行うスクリプト |
| `/usr/local/lib/sbx/boot-windows.sh` | `root:root` | `0755` | 次回の起動先をWindowsに変更するスクリプト |
| `/etc/polkit-1/rules.d/50-sbx-supervisor.rules` | `root:root` | `0644` | `supervisor` に許可する操作 |

### Raspberry Pi

| パス | 所有者:グループ | 権限 | 内容 |
| --- | --- | --- | --- |
| `/opt/sbx/` | `root:root` | `0755` | `frontend` と `dispatch` の本体 |
| `/etc/sbx/` | `root:root` | `0755` | 設定の保存場所 |
| `/etc/sbx/people.toml` | `root:dispatch` | `0640` | 利用者の登録 |
| `/etc/sbx/dispatch.toml` | `root:dispatch` | `0640` | `dispatch` の設定 |
| `/etc/sbx/frontend.toml` | `root:frontend` | `0640` | `frontend` の設定 |
| `/etc/sbx/credentials/` | `root:root` | `0700`（ファイルは `0600`） | Botのトークン |
| `/etc/sbx/credentials/discord-board-pi-token` | `root:root` | `0600` | `dispatch` のBotのトークン |
| `/etc/sbx/credentials/discord-frontend-token` | `root:root` | `0600` | `frontend` のBotのトークン |
| `/var/lib/sbx/` | `dispatch:dispatch` | `0700` | 作業の状態と履歴のデータベース |
| `/var/lib/sbx-frontend/` | `frontend:frontend` | `0700` | 状態表示に使う情報 |
| `/run/sbx/` | `dispatch:frontend` | `2750` | ソケットの保存場所 |
| `/run/sbx/dispatch.sock` | `dispatch:frontend` | `0660` | `frontend` から `dispatch` への接続口 |

### Windows

| パス | アクセスできるユーザー | 内容 |
| --- | --- | --- |
| `C:\ProgramData\sbx\reporter\` | `SYSTEM`、Administrators、`sbx-reporter`（読み取りと実行だけ） | 起動を報告するスクリプトと設定。認証情報は含まない |

## 残存リスク

次のリスクは、現在の設計では防げません。

| リスク | 影響と対応 |
| --- | --- |
| AIのHTTPSの接続先を制限していない | AIが読める指示、仕様、Claudeのトークンを外部に送信できる。指示と仕様に機密情報を書かない |
| 作業中のAIがClaudeのトークンを読める | 契約の利用枠を使われる可能性がある。漏えいした場合は無効化する |
| `dispatch` のBotのトークンの漏えい | PCに指示できる。操作の結果はDiscordに投稿されるため、覚えのない操作があれば再発行する |
| `frontend` のプログラムの乗っ取り | 利用者になりすまして `dispatch` に指示できる |
| Raspberry Pi本体の乗っ取り | 指示に使うBotも操作できるため、PCに指示できる |
| 家庭内LANからの偽の起動報告 | Windowsが起動したと誤って記録される可能性がある |
| 起動先の変更後、再起動前の異常終了 | 次の再起動で、一度だけWindowsが起動する |
