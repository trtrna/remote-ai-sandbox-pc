<#
.SYNOPSIS
    Windowsが起動したことを、Raspberry Piに報告する。

.DESCRIPTION
    OSの起動時刻（UTC）を、Raspberry PiにHTTPで送信する。認証情報は使用しない。
    タスクスケジューラから、標準ユーザー（sbx-reporter）で実行する。
    設定は、同じフォルダーの reporter.psd1 から読み込む。

    Windows PowerShell 5.1とPowerShell 7に対応する。
    終了コード：0 = 送信に成功、1 = 送信に失敗

.PARAMETER ConfigPath
    設定ファイルのパス。省略した場合は、同じフォルダーの reporter.psd1 を使用する。
#>
[CmdletBinding()]
param(
    [string]$ConfigPath = ''
)

Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'

# 設定ファイルの項目（これ以外の項目があればエラーとする）
$script:ConfigKeys = @('PiAddress', 'Port', 'RetrySeconds', 'GiveUpSeconds', 'RequestTimeoutSeconds')

function Format-BootTime {
    <# 起動時刻を、報告に使う形式（UTC、秒単位、末尾にZ）に変換する。 #>
    [CmdletBinding()]
    [OutputType([string])]
    param([Parameter(Mandatory)][datetime]$BootTime)

    $BootTime.ToUniversalTime().ToString(
        "yyyy'-'MM'-'dd'T'HH':'mm':'ss'Z'",
        [Globalization.CultureInfo]::InvariantCulture
    )
}

function ConvertTo-BootReportBody {
    <# 報告の本文を作成する。v と boot_time 以外の項目があると、受信側で拒否される。 #>
    [CmdletBinding()]
    [OutputType([string])]
    param([Parameter(Mandatory)][string]$BootTimeText)

    if ($BootTimeText -cnotmatch '\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\z') {
        throw "boot time has wrong shape: $BootTimeText"
    }
    '{"v":1,"boot_time":"' + $BootTimeText + '"}'
}

function Test-PositiveInt {
    param($Value)
    ($Value -is [int]) -and ($Value -gt 0)
}

function Read-ReporterConfig {
    <# 設定ファイルを読み込む。形式が正しくなければエラーとする。 #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    # Import-PowerShellDataFile は値だけを読み込み、式やコマンドは実行しない
    $data = Import-PowerShellDataFile -LiteralPath $Path

    $keys = @($data.Keys | Sort-Object)
    $expected = @($script:ConfigKeys | Sort-Object)
    if (Compare-Object -ReferenceObject $expected -DifferenceObject $keys -CaseSensitive) {
        throw "config must have exactly these keys: $($script:ConfigKeys -join ', ')"
    }

    $address = $null
    $text = $data['PiAddress']
    if (-not ($text -is [string]) -or
        -not [Net.IPAddress]::TryParse($text, [ref]$address) -or
        $address.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        $address.ToString() -cne $text) {
        throw 'PiAddress must be an IPv4 address such as 192.0.2.10'
    }

    $port = $data['Port']
    if (-not (Test-PositiveInt $port) -or $port -gt 65535) {
        throw 'Port must be a number from 1 to 65535'
    }

    foreach ($key in 'RetrySeconds', 'GiveUpSeconds', 'RequestTimeoutSeconds') {
        if (-not (Test-PositiveInt $data[$key])) {
            throw "$key must be a positive number"
        }
    }
    if ($data['GiveUpSeconds'] -lt $data['RetrySeconds']) {
        throw 'GiveUpSeconds must not be shorter than RetrySeconds'
    }

    [pscustomobject]@{
        Uri                   = "http://${text}:$port/boot"
        RetrySeconds          = $data['RetrySeconds']
        GiveUpSeconds         = $data['GiveUpSeconds']
        RequestTimeoutSeconds = $data['RequestTimeoutSeconds']
    }
}

function Invoke-BootPost {
    <# 報告を1回送信し、HTTPのステータスコードを返す。接続できない場合は例外を発生させる。 #>
    [CmdletBinding()]
    [OutputType([int])]
    param(
        [Parameter(Mandatory)][string]$Uri,
        [Parameter(Mandatory)][string]$Body,
        [Parameter(Mandatory)][int]$TimeoutSeconds
    )

    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    # 家庭内LANのRaspberry Piに直接送信する（プロキシとリダイレクトは使用しない）
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $client = [Net.Http.HttpClient]::new($handler)
    try {
        $client.Timeout = [TimeSpan]::FromSeconds($TimeoutSeconds)
        $content = [Net.Http.StringContent]::new($Body, [Text.UTF8Encoding]::new($false), 'application/json')
        $response = $client.PostAsync($Uri, $content).GetAwaiter().GetResult()
        try {
            [int]$response.StatusCode
        } finally {
            $response.Dispose()
        }
    } finally {
        $client.Dispose()
    }
}

function Send-BootReport {
    <#
    204が返るまで RetrySeconds の間隔で再試行し、GiveUpSeconds を過ぎたら終了する。
    成功したら $true、失敗したら $false を返す。通信、時刻、待機の処理は、テスト用に引数で受け取る。
    #>
    [CmdletBinding()]
    [OutputType([bool])]
    param(
        [Parameter(Mandatory)][string]$Uri,
        [Parameter(Mandatory)][string]$Body,
        [Parameter(Mandatory)][int]$RetrySeconds,
        [Parameter(Mandatory)][int]$GiveUpSeconds,
        [Parameter(Mandatory)][int]$RequestTimeoutSeconds,
        [Parameter(Mandatory)][scriptblock]$Post,
        [Parameter(Mandatory)][scriptblock]$Now,
        [Parameter(Mandatory)][scriptblock]$Sleep
    )

    $deadline = (& $Now).AddSeconds($GiveUpSeconds)
    $attempt = 0
    while ($true) {
        $attempt++
        try {
            $status = & $Post $Uri $Body $RequestTimeoutSeconds
            if ($status -eq 204) {
                return $true
            }
            Write-Warning "attempt ${attempt}: the Pi answered $status"
        } catch {
            Write-Warning "attempt ${attempt}: $($_.Exception.Message)"
        }
        if ((& $Now).AddSeconds($RetrySeconds) -gt $deadline) {
            return $false
        }
        & $Sleep $RetrySeconds
    }
}

function Invoke-Main {
    <# 設定を読み込み、起動時刻を報告して、終了コードを返す。 #>
    [CmdletBinding()]
    [OutputType([int])]
    param([Parameter(Mandatory)][string]$ConfigPath)

    try {
        $config = Read-ReporterConfig -Path $ConfigPath
        $bootTime = (Get-CimInstance -ClassName Win32_OperatingSystem).LastBootUpTime
        $body = ConvertTo-BootReportBody -BootTimeText (Format-BootTime -BootTime $bootTime)
        $sent = Send-BootReport `
            -Uri $config.Uri `
            -Body $body `
            -RetrySeconds $config.RetrySeconds `
            -GiveUpSeconds $config.GiveUpSeconds `
            -RequestTimeoutSeconds $config.RequestTimeoutSeconds `
            -Post { param($Uri, $Body, $TimeoutSeconds) Invoke-BootPost -Uri $Uri -Body $Body -TimeoutSeconds $TimeoutSeconds } `
            -Now { [datetime]::UtcNow } `
            -Sleep { param($Seconds) Start-Sleep -Seconds $Seconds }
    } catch {
        Write-Error -ErrorAction Continue "boot report failed: $($_.Exception.Message)"
        return 1
    }
    if ($sent) {
        return 0
    }
    Write-Error -ErrorAction Continue 'boot report gave up: the Pi did not answer'
    1
}

# テストで読み込まれた場合（ドットソース）は、何も実行しない
if ($MyInvocation.InvocationName -ne '.') {
    # Windows PowerShell 5.1では、param の既定値で $PSScriptRoot が空になるため、ここで設定する
    if (-not $ConfigPath) {
        $ConfigPath = Join-Path $PSScriptRoot 'reporter.psd1'
    }
    exit (Invoke-Main -ConfigPath $ConfigPath)
}
