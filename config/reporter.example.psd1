# Windowsの起動を報告するスクリプトの設定
# C:\ProgramData\sbx\reporter\reporter.psd1 に配置し、<...> の値を置き換える。
# 値だけを記載する（式やコマンドは使用できない）。
@{
    PiAddress             = '<Raspberry PiのIPアドレス>'
    Port                  = 8080    # dispatch.toml の boot_report_port と一致させる
    RetrySeconds          = 10      # 再試行の間隔
    GiveUpSeconds         = 600     # 再試行を終了するまでの時間
    RequestTimeoutSeconds = 5       # 1回の通信の制限時間
}
