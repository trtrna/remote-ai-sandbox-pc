# 構築手順

同様の環境を構築するための要件、配置するファイル、動作の確認方法をまとめています。

LinuxとWindowsの基本操作ができることを前提とし、OSのインストールや一般的な設定の手順は省略しています。

## 要件

### PC

| 項目 | 要件 |
| --- | --- |
| ディスク | WindowsとLinuxを、別々のSSDにインストールする |
| 有線LAN | 電源オフの状態から、Wake-on-LANで起動できる |
| Wi-Fi | 作業用Linuxから、家庭内LANとは別の回線に接続できる |
| 起動順 | 作業用Linuxを常に最優先にする |
| 起動時の入力 | BIOSのパスワードやBitLockerのPINなど、起動を止める入力を求めない |

Windows Updateで起動順が変わることがあります。Windowsの起動時に、起動順を戻すタスクを登録しておくと確実です。

### 作業用Linux

| 項目 | 要件 |
| --- | --- |
| OS | Arch系のLinux（CachyOSで動作を確認） |
| ソフトウェア | systemd、polkit、nftables、efibootmgr、NetworkManager、Python 3.11以上、Claude Code |
| 有線LAN | IPアドレスを割り当てず、Wake-on-LANを有効にする |
| Wi-Fi | ログイン前に自動で接続する。DNSサーバーは `1.1.1.1` と `1.0.0.1` に固定する |
| IPv6 | 無効にする |
| 空き容量 | 50GB以上（初期値） |

ufwなど、ほかのファイアウォールは無効にします。

### Raspberry Pi

| 項目 | 要件 |
| --- | --- |
| OS | Raspberry Pi OS Lite |
| ソフトウェア | nftables、Python 3.11以上 |
| ネットワーク | 家庭内LANに有線で接続し、IPアドレスを固定する |
| SSH | 公開鍵認証だけを許可する |

### Windows

| 項目 | 要件 |
| --- | --- |
| 暗号化 | BitLockerを有効にし、回復キーを別の場所に保管する |
| ネットワーク | 家庭内LANに接続し、IPアドレスを固定する |
| 時刻 | PCの内蔵時計をUTCとして扱う（Linuxと時刻がずれるのを防ぐため） |
| 高速スタートアップ | 無効にする |

## 外部サービスの準備

### Discord

1. 非公開のサーバーと、操作用、状態表示用、連絡用の3つのチャンネルを作成する
2. `frontend`、`dispatch`、`supervisor` のBotを、それぞれ別のアプリケーションとして作成する
3. [Discordの設定](permissions.md#discord)に従って、Botとチャンネルの権限を設定する

`frontend` のBotには、メッセージをピン留めする権限も必要です。スラッシュコマンドは、`frontend` の起動時に自動で登録されます。

### Google Drive

1. メインのアカウントとは別に、サブのアカウントを作成する
2. Google CloudでGoogle Drive APIを有効にし、デスクトップアプリ用のOAuthクライアントを作成する
3. サブのアカウントをテストユーザーに追加する
4. メインのアカウントに、指示用と仕様用のフォルダーを作成し、サブのアカウントに閲覧だけを許可する

指示と仕様は、Markdownなどのテキストファイルで作成します。Googleドキュメントの形式には対応していません。

OAuthアプリの公開ステータスが「テスト中」の場合、認証は7日で切れます。

### Claude

`claude setup-token` を実行し、長期トークンを発行します。

## 作業用Linuxの構築

### ユーザー

| ユーザー | 条件 |
| --- | --- |
| `supervisor` | システムユーザー。ホームは `/var/lib/supervisor` とし、ログインを禁止する |
| `ai` | 通常のユーザー。パスワードでのログインを禁止し、`wheel` などの特別なグループに追加しない。lingerを無効にする |
| `admin` | 保守に使う、`sudo` を実行できるユーザー |

ファイアウォールの設定は、これらのユーザーがすべて存在しないと読み込めません。先にユーザーを作成します。

### プログラム

```bash
sudo python -m venv /opt/supervisor/venv
sudo /opt/supervisor/venv/bin/pip install ".[linux]"
```

`/opt/supervisor/venv/bin/sbx-supervisor` と `/opt/supervisor/venv/bin/sbx-drive-login` がインストールされます。

### 配置するファイル

| リポジトリのファイル | 配置先 | 所有者:グループ | 権限 |
| --- | --- | --- | --- |
| `deploy/linux/nftables.conf` | `/etc/nftables.conf` | `root:root` | `0644` |
| `config/supervisor.example.toml` | `/etc/supervisor/config.toml` | `root:supervisor` | `0640` |
| `deploy/linux/systemd/supervisor.service` | `/etc/systemd/system/supervisor.service` | `root:root` | `0644` |
| `deploy/linux/systemd/ai-task.service` | `/etc/systemd/system/ai-task.service` | `root:root` | `0644` |
| `deploy/linux/systemd/sbx-boot-windows.service` | `/etc/systemd/system/sbx-boot-windows.service` | `root:root` | `0644` |
| `deploy/linux/systemd/sbx-wol-link.service` | `/etc/systemd/system/sbx-wol-link.service` | `root:root` | `0644` |
| `deploy/linux/ai-task/run.sh` | `/usr/local/lib/ai-task/run.sh` | `root:root` | `0755` |
| `deploy/linux/ai-task/check-firewall.sh` | `/usr/local/lib/ai-task/check-firewall.sh` | `root:root` | `0755` |
| `deploy/linux/ai-task/cleanup.sh` | `/usr/local/lib/ai-task/cleanup.sh` | `root:root` | `0755` |
| `deploy/linux/sbx/boot-windows.sh` | `/usr/local/lib/sbx/boot-windows.sh` | `root:root` | `0755` |
| `deploy/linux/claude-code/managed-settings.json` | `/etc/claude-code/managed-settings.json` | `root:root` | `0644` |
| `deploy/linux/polkit/50-sbx-supervisor.stage1.rules` | `/etc/polkit-1/rules.d/50-sbx-supervisor.rules` | `root:root` | `0644` |
| `deploy/linux/polkit/50-sbx-supervisor.stage2.rules` | `/etc/polkit-1/rules.d/50-sbx-supervisor.rules` | `root:root` | `0644` |
| `deploy/linux/polkit/50-sbx-supervisor.stage3.rules` | `/etc/polkit-1/rules.d/50-sbx-supervisor.rules` | `root:root` | `0644` |

polkitの規則は、3つのうち1つだけを配置します。次の順に置き換えると、許可する操作を少しずつ増やしながら確認できます。

1. `stage1`：電源オフ
2. `stage2`：電源オフ、AIの作業
3. `stage3`：電源オフ、AIの作業、Windowsでの起動

ディレクトリの所有者と権限は、[ファイルとディレクトリ](permissions.md#ファイルとディレクトリ)に従います。

### 認証情報

| 配置先 | 所有者:グループ | 権限 | 内容 |
| --- | --- | --- | --- |
| `/etc/supervisor/credentials/discord-board-linux-token` | `root:root` | `0600` | `supervisor` のBotのトークン |
| `/etc/supervisor/credentials/google-oauth-client` | `root:root` | `0600` | OAuthクライアントのJSONファイル |
| `/etc/ai-task/credentials/claude-oauth-token` | `root:root` | `0600` | Claude Codeの長期トークン |

Google Driveの認証は、次のコマンドで行います。表示されたURLを同じPCのブラウザで開き、サブのアカウントで許可します。認証が切れた場合も、同じコマンドを実行します。

```bash
sudo systemd-run --pty --wait --collect --uid=supervisor \
    -p LoadCredential=google-oauth-client:/etc/supervisor/credentials/google-oauth-client \
    /opt/supervisor/venv/bin/sbx-drive-login
```

### 環境に合わせて変更する値

| 対象 | 変更する値 |
| --- | --- |
| `/etc/supervisor/config.toml` | `<...>` の値、指示用と仕様用のフォルダーのID、使用するモデル |
| `/etc/nftables.conf`、`sbx-wol-link.service` | 有線LANの名前（`enp5s0`） |
| `/etc/nftables.conf` | 保守用のユーザー（`admin`）、パッケージ管理用のユーザー（`alpm`）、DNSサーバー |
| `/usr/local/lib/sbx/boot-windows.sh` | Windowsの起動番号（`0001`）。`efibootmgr -v` で確認する |
| `/etc/systemd/system/ai-task.service.d/claude-bin.conf` | Claude Codeが `/usr/bin/claude` にない場合、環境変数 `CLAUDE_BIN` に絶対パスを指定する |

### 自動起動

`nftables.service`、`systemd-time-wait-sync.service`、`sbx-wol-link.service`、`supervisor.service` を有効にします。

`ai-task.service` と `sbx-boot-windows.service` は、必要なときに `supervisor` が起動するため、有効にしません。

**注意：** `supervisor.service` は、指示がなければ約5分でPCの電源を切ります。Raspberry Piの構築を終えてから有効にしてください。

## Raspberry Piの構築

### ユーザー

ログインできないシステムユーザーとして、`frontend` と `dispatch` を作成します。`dispatch` を `frontend` のグループに追加しないでください。

### プログラム

```bash
sudo python3 -m venv /opt/sbx/venv
sudo /opt/sbx/venv/bin/pip install ".[pi]"
```

`/opt/sbx/venv/bin/sbx-frontend` と `/opt/sbx/venv/bin/sbx-dispatch` がインストールされます。

### 配置するファイル

| リポジトリのファイル | 配置先 | 所有者:グループ | 権限 |
| --- | --- | --- | --- |
| `deploy/pi/nftables.conf` | `/etc/nftables.conf` | `root:root` | `0644` |
| `deploy/pi/sbx-local.example.nft` | `/etc/nftables.d/sbx-local.nft` | `root:root` | `0644` |
| `deploy/pi/tmpfiles.d/sbx.conf` | `/etc/tmpfiles.d/sbx.conf` | `root:root` | `0644` |
| `config/people.example.toml` | `/etc/sbx/people.toml` | `root:dispatch` | `0640` |
| `config/dispatch.example.toml` | `/etc/sbx/dispatch.toml` | `root:dispatch` | `0640` |
| `config/frontend.example.toml` | `/etc/sbx/frontend.toml` | `root:frontend` | `0640` |
| `deploy/pi/systemd/dispatch.service` | `/etc/systemd/system/dispatch.service` | `root:root` | `0644` |
| `deploy/pi/systemd/frontend.service` | `/etc/systemd/system/frontend.service` | `root:root` | `0644` |

### 認証情報

| 配置先 | 所有者:グループ | 権限 | 内容 |
| --- | --- | --- | --- |
| `/etc/sbx/credentials/discord-board-pi-token` | `root:root` | `0600` | `dispatch` のBotのトークン |
| `/etc/sbx/credentials/discord-frontend-token` | `root:root` | `0600` | `frontend` のBotのトークン |

### 環境に合わせて変更する値

| 対象 | 変更する値 |
| --- | --- |
| `/etc/nftables.d/sbx-local.nft` | 家庭内LANのアドレス範囲、WindowsのIPアドレス |
| `/etc/sbx/people.toml` | 利用者のDiscordのユーザーID |
| `/etc/sbx/dispatch.toml` | チャンネルとBotのID、PCの有線LANのMACアドレス、WindowsのIPアドレス |
| `/etc/sbx/frontend.toml` | サーバーとチャンネルのID、使用するモデル |

使用するモデルは、`supervisor` の設定と一致させます。

### 自動起動

`nftables.service`、`systemd-time-wait-sync.service`、`dispatch.service`、`frontend.service` を有効にします。

## Windowsの構築

Windowsの起動をRaspberry Piに報告するため、専用のユーザーとタスクを登録します。

1. 標準ユーザー `sbx-reporter` を作成し、「バッチ ジョブとしてログオン」の権限を与える
2. `C:\ProgramData\sbx\reporter\` を作成し、アクセス権の継承を無効にする。`SYSTEM` とAdministratorsにフルコントロール、`sbx-reporter` に読み取りと実行だけを許可する
3. 次のファイルを配置する

| リポジトリのファイル | 配置先 |
| --- | --- |
| `deploy/windows/reporter/Send-BootReport.ps1` | `C:\ProgramData\sbx\reporter\Send-BootReport.ps1` |
| `config/reporter.example.psd1` | `C:\ProgramData\sbx\reporter\reporter.psd1` |
| `deploy/windows/SbxBootReport.xml` | タスクスケジューラに登録する |

4. `reporter.psd1` に、Raspberry PiのIPアドレスを設定する。ファイルはBOM付きUTF-8で保存する
5. 管理者のPowerShellでタスクを登録する。`$pw` には `sbx-reporter` のパスワードを設定する。パスワードは登録時にだけ使われ、タスクには保存されない

```powershell
$s = New-Object -ComObject Schedule.Service; $s.Connect()
$xml = Get-Content -Raw -Encoding UTF8 -LiteralPath .\deploy\windows\SbxBootReport.xml
$s.GetFolder('\').RegisterTask('SbxBootReport', $xml, 6, "$env:COMPUTERNAME\sbx-reporter", $pw, 2) | Select-Object Name, Enabled
```

## 動作の確認

ファイアウォールは、`sudo nft -c -f <ファイル>` で確認してから適用します。Raspberry PiにSSHで接続している場合は、接続を閉じる前に、別の画面から新しく接続できることを確認します。

| 確認すること | 期待する結果 |
| --- | --- |
| `/status` を実行する | 現在の状態が表示される |
| PCの電源を切り、`/start` を実行する | 作業用Linuxが起動し、指示がなければ自動で電源が切れる |
| 作業用Linuxの `ai` から、家庭内LANの機器に接続する | 接続できない |
| 作業用Linuxの `ai` から、Windowsのディスクを読む | 読めない |
| 作業用Linuxの `supervisor` から、許可していないサービスを起動する | 拒否される |
| `/task` を実行し、`/start` で起動する | 成果物がGoogle Driveに保存され、結果が通知される |
| 許可していないフォルダーのファイルを `/task` に指定する | 実行されず、拒否された理由が通知される |
| `/windows` を実行し、確認ボタンを押す | Windowsが起動し、完了が通知される |
| `/shutdown` を実行し、確認ボタンを押す | 作業用Linuxの電源が切れる |

電源を切った直後は、遠隔で起動しないことがあります。その場合は、しばらく待ってから再実行してください。
