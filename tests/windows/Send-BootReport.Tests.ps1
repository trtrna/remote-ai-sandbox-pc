# Windowsの起動報告（deploy/windows/reporter/Send-BootReport.ps1）のテスト（Pester 5）
# 通信と待機の処理をモックに置き換え、実際のネットワークには接続しない。

BeforeAll {
    . (Join-Path $PSScriptRoot '../../deploy/windows/reporter/Send-BootReport.ps1')

    function Write-TestConfig {
        param([hashtable]$Values)
        $path = Join-Path $TestDrive 'reporter.psd1'
        $lines = foreach ($key in $Values.Keys) {
            $value = $Values[$key]
            if ($value -is [string]) { "    $key = '$value'" } else { "    $key = $value" }
        }
        Set-Content -LiteralPath $path -Value (@('@{') + $lines + @('}')) -Encoding UTF8
        $path
    }

    function Get-GoodConfig {
        @{
            PiAddress             = '192.0.2.10'
            Port                  = 8080
            RetrySeconds          = 10
            GiveUpSeconds         = 600
            RequestTimeoutSeconds = 5
        }
    }
}

Describe 'Format-BootTime' {
    It 'writes the boot time in UTC with seconds and Z' {
        $time = [datetime]::new(2026, 12, 6, 10, 0, 7, 950, [DateTimeKind]::Utc)
        Format-BootTime -BootTime $time | Should -BeExactly '2026-12-06T10:00:07Z'
    }

    It 'converts a local boot time to UTC' {
        $utc = [datetime]::new(2026, 12, 6, 1, 2, 3, [DateTimeKind]::Utc)
        Format-BootTime -BootTime $utc.ToLocalTime() | Should -BeExactly '2026-12-06T01:02:03Z'
    }

    It 'does not depend on the culture of the machine' {
        $saved = [Threading.Thread]::CurrentThread.CurrentCulture
        try {
            [Threading.Thread]::CurrentThread.CurrentCulture = [Globalization.CultureInfo]::new('ar-SA')
            $time = [datetime]::new(2026, 12, 6, 10, 0, 0, [DateTimeKind]::Utc)
            Format-BootTime -BootTime $time | Should -BeExactly '2026-12-06T10:00:00Z'
        } finally {
            [Threading.Thread]::CurrentThread.CurrentCulture = $saved
        }
    }
}

Describe 'ConvertTo-BootReportBody' {
    It 'has only v and boot_time, as the Pi expects' {
        ConvertTo-BootReportBody -BootTimeText '2026-12-06T10:00:00Z' |
            Should -BeExactly '{"v":1,"boot_time":"2026-12-06T10:00:00Z"}'
    }

    It 'refuses a boot time of another shape' {
        { ConvertTo-BootReportBody -BootTimeText '2026-12-06 10:00:00' } | Should -Throw
        { ConvertTo-BootReportBody -BootTimeText '2026-12-06T10:00:00Z","v":2' } | Should -Throw
    }
}

Describe 'Read-ReporterConfig' {
    It 'builds the URL of POST /boot from the address and the port' {
        $config = Read-ReporterConfig -Path (Write-TestConfig (Get-GoodConfig))
        $config.Uri | Should -BeExactly 'http://192.0.2.10:8080/boot'
        $config.RetrySeconds | Should -Be 10
        $config.GiveUpSeconds | Should -Be 600
        $config.RequestTimeoutSeconds | Should -Be 5
    }

    It 'refuses a missing key' {
        $values = Get-GoodConfig
        $values.Remove('Port')
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses an unknown key' {
        $values = Get-GoodConfig
        $values['Proxy'] = 'http://192.0.2.1:3128'
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses an address that is not a plain IPv4 address (<_>)' -ForEach @(
        '<PiのIP>', 'pi.local', '1', '192.0.2.10:8080', '::1', '192.0.2.256'
    ) {
        $values = Get-GoodConfig
        $values['PiAddress'] = $_
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses a port out of range (<_>)' -ForEach @(0, 65536, -1) {
        $values = Get-GoodConfig
        $values['Port'] = $_
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses a number written as a string' {
        $values = Get-GoodConfig
        $values['RetrySeconds'] = '10'
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses a time that is not positive (<_>)' -ForEach @(
        'RetrySeconds', 'GiveUpSeconds', 'RequestTimeoutSeconds'
    ) {
        $values = Get-GoodConfig
        $values[$_] = 0
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses a give-up time shorter than the retry interval' {
        $values = Get-GoodConfig
        $values['GiveUpSeconds'] = 5
        { Read-ReporterConfig -Path (Write-TestConfig $values) } | Should -Throw
    }

    It 'refuses code in the config file' {
        $path = Join-Path $TestDrive 'reporter.psd1'
        Set-Content -LiteralPath $path -Encoding UTF8 -Value @(
            '@{', "    PiAddress = (Get-Date).ToString()", '    Port = 8080',
            '    RetrySeconds = 10', '    GiveUpSeconds = 600', '    RequestTimeoutSeconds = 5', '}'
        )
        { Read-ReporterConfig -Path $path } | Should -Throw
    }
}

Describe 'Send-BootReport' {
    BeforeEach {
        # 時計のモック：Sleep で時刻を進める
        $script:clock = [datetime]::new(2026, 12, 6, 10, 0, 0, [DateTimeKind]::Utc)
        $script:sleeps = [Collections.Generic.List[int]]::new()
        $script:posts = [Collections.Generic.List[object]]::new()
        $script:now = { $script:clock }
        $script:sleep = {
            param([int]$Seconds)
            $script:sleeps.Add($Seconds)
            $script:clock = $script:clock.AddSeconds($Seconds)
        }
        $script:common = @{
            Uri                   = 'http://192.0.2.10:8080/boot'
            Body                  = '{"v":1,"boot_time":"2026-12-06T09:59:30Z"}'
            RetrySeconds          = 10
            GiveUpSeconds         = 600
            RequestTimeoutSeconds = 5
            Now                   = $script:now
            Sleep                 = $script:sleep
        }
    }

    It 'sends once and stops when the Pi answers 204' {
        $post = {
            param($Uri, $Body, $TimeoutSeconds)
            $script:posts.Add(@($Uri, $Body, $TimeoutSeconds))
            204
        }
        Send-BootReport @script:common -Post $post 3>$null | Should -BeTrue
        $script:posts.Count | Should -Be 1
        $script:posts[0][0] | Should -BeExactly 'http://192.0.2.10:8080/boot'
        $script:posts[0][1] | Should -BeExactly '{"v":1,"boot_time":"2026-12-06T09:59:30Z"}'
        $script:posts[0][2] | Should -Be 5
        $script:sleeps.Count | Should -Be 0
    }

    It 'retries every 10 seconds while the network is not up' {
        $post = {
            param($Uri)
            $script:posts.Add($Uri)
            if ($script:posts.Count -lt 4) { throw 'network is unreachable' }
            204
        }
        Send-BootReport @script:common -Post $post 3>$null | Should -BeTrue
        $script:posts.Count | Should -Be 4
        $script:sleeps | Should -Be @(10, 10, 10)
    }

    It 'treats an answer other than 204 as not sent' {
        $post = {
            param($Uri)
            $script:posts.Add($Uri)
            if ($script:posts.Count -eq 1) { 200 } else { 204 }
        }
        Send-BootReport @script:common -Post $post 3>$null | Should -BeTrue
        $script:posts.Count | Should -Be 2
    }

    It 'gives up after 10 minutes' {
        $post = {
            param($Uri)
            $script:posts.Add($Uri)
            throw 'network is unreachable'
        }
        Send-BootReport @script:common -Post $post 3>$null | Should -BeFalse
        # 0 秒、10 秒、…、600 秒の 61 回。600 秒を過ぎてからは送らない
        $script:posts.Count | Should -Be 61
        ($script:clock - [datetime]::new(2026, 12, 6, 10, 0, 0, [DateTimeKind]::Utc)).TotalSeconds |
            Should -Be 600
    }

    It 'counts the time spent waiting for an answer' {
        $post = {
            param($Uri)
            $script:posts.Add($Uri)
            # 毎回、応答を待って 5 秒（RequestTimeoutSeconds。3 つめの引数）かかってから失敗する
            $script:clock = $script:clock.AddSeconds($args[1])
            throw 'timed out'
        }
        Send-BootReport @script:common -Post $post 3>$null | Should -BeFalse
        # 1 回に 15 秒（5 秒待って失敗、10 秒休む）。600 秒の中で 41 回
        $script:posts.Count | Should -Be 41
    }
}

Describe 'Invoke-Main' {
    It 'returns 1 when the config file is missing, without sending' {
        Invoke-Main -ConfigPath (Join-Path $TestDrive 'missing.psd1') 2>$null | Should -Be 1
    }
}

Describe 'the script file' {
    BeforeAll {
        $script:path = Join-Path $PSScriptRoot '../../deploy/windows/reporter/Send-BootReport.ps1'
    }

    It 'does nothing when it is dot-sourced' {
        # このファイルの BeforeAll で読み込んだときに、送ったり exit したりしていない
        Get-Command Invoke-Main -CommandType Function | Should -Not -BeNullOrEmpty
    }

    It 'starts with a BOM so that Windows PowerShell 5.1 reads it as UTF-8' {
        $bytes = [IO.File]::ReadAllBytes((Resolve-Path $script:path))
        $bytes[0..2] | Should -Be @(0xEF, 0xBB, 0xBF)
    }

    It 'does not use $PSScriptRoot in the default value of a parameter' {
        # Windows PowerShell 5.1 を -File で動かすと、param の既定値の中では $PSScriptRoot が空になり、
        # 送る前に終わる
        $ast = [Management.Automation.Language.Parser]::ParseFile((Resolve-Path $script:path), [ref]$null, [ref]$null)
        $ast.ParamBlock.Extent.Text | Should -Not -Match 'PSScriptRoot'
    }

    It 'reads reporter.psd1 next to the script when run by Windows PowerShell without arguments' -Skip:(-not (Get-Command powershell.exe -ErrorAction SilentlyContinue)) {
        Copy-Item -LiteralPath $script:path -Destination $TestDrive
        $copy = Join-Path $TestDrive 'Send-BootReport.ps1'
        $output = powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $copy 2>&1 | Out-String
        $LASTEXITCODE | Should -Be 1
        # 設定がないので失敗するが、探した場所はスクリプトの隣
        $output -replace '\s', '' | Should -Match 'bootreportfailed:.*reporter\.psd1'
    }

    It 'never calls Invoke-Expression or starts other programs' {
        $text = Get-Content -LiteralPath $script:path -Raw
        $text | Should -Not -Match 'Invoke-Expression|\biex\b|Start-Process|\[scriptblock\]::Create'
    }
}
