param(
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'config.json'),
    [int]$PingTimeoutMs = 1500,
    [int]$TcpTimeoutMs = 5000,
    [string]$OutputDirectory = $PSScriptRoot
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "找不到配置文件：$ConfigPath。请把本脚本放在项目目录中，或使用 -ConfigPath 指定文件。"
}

$config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$timestamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$computer = $env:COMPUTERNAME
$results = [System.Collections.Generic.List[object]]::new()
$pingTargets = [ordered]@{}
$tcpTargets = [ordered]@{}

function Add-PingTarget {
    param([string]$IP, [string]$Category, [string]$Name)
    if (-not $IP) { return }
    if (-not $pingTargets.Contains($IP)) {
        $pingTargets[$IP] = [System.Collections.Generic.List[string]]::new()
    }
    $pingTargets[$IP].Add("$Category/$Name")
}

function Add-TcpTarget {
    param([string]$IP, [int]$Port, [string]$Category, [string]$Name)
    if (-not $IP -or $Port -lt 1 -or $Port -gt 65535) { return }
    $key = "$IP`:$Port"
    if (-not $tcpTargets.Contains($key)) {
        $tcpTargets[$key] = [pscustomobject]@{
            IP = $IP
            Port = $Port
            Labels = [System.Collections.Generic.List[string]]::new()
        }
    }
    $tcpTargets[$key].Labels.Add("$Category/$Name")
}

if ($config.mqtt.host) {
    Add-PingTarget $config.mqtt.host '服务' 'MQTT Broker'
    Add-TcpTarget $config.mqtt.host ([int]$config.mqtt.port) '服务' 'MQTT Broker'
}

if ($config.service_watchdog.api_url) {
    try {
        $apiUri = [uri]$config.service_watchdog.api_url
        $apiPort = if ($apiUri.IsDefaultPort) {
            if ($apiUri.Scheme -eq 'https') { 443 } else { 80 }
        } else { $apiUri.Port }
        Add-PingTarget $apiUri.Host '服务' '试剂柜 API'
        Add-TcpTarget $apiUri.Host $apiPort '服务' '试剂柜 API'
    } catch {
        Write-Warning "试剂柜 API URL 无法解析：$($config.service_watchdog.api_url)"
    }
}

foreach ($room in @($config.rooms)) {
    Add-PingTarget $room.controller_ip '中控' $room.name
    Add-PingTarget $room.ssh_host '交换机入口' $room.name
    foreach ($switch in @($room.switches)) {
        Add-TcpTarget $room.ssh_host ([int]$switch.port) 'SSH映射' "$($room.name)/$($switch.name)"
    }
}

Write-Host ""
Write-Host "PoE Guard 网络检查" -ForegroundColor Cyan
Write-Host "电脑：$computer"
Write-Host "配置：$ConfigPath"
Write-Host "Ping 目标：$($pingTargets.Count)，TCP 目标：$($tcpTargets.Count)"
Write-Host ""

# 并行发送全部 ICMP，避免不可达地址逐个等待。
$pingJobs = foreach ($entry in $pingTargets.GetEnumerator()) {
    $ping = [System.Net.NetworkInformation.Ping]::new()
    [pscustomobject]@{
        IP = $entry.Key
        Labels = $entry.Value
        Ping = $ping
        Task = $ping.SendPingAsync($entry.Key, $PingTimeoutMs)
    }
}

foreach ($job in $pingJobs) {
    $reachable = $false
    $detail = ''
    try {
        $reply = $job.Task.GetAwaiter().GetResult()
        $reachable = $reply.Status -eq [System.Net.NetworkInformation.IPStatus]::Success
        $detail = if ($reachable) { "$($reply.RoundtripTime) ms" } else { $reply.Status.ToString() }
    } catch {
        $detail = $_.Exception.GetBaseException().Message
    } finally {
        $job.Ping.Dispose()
    }
    $results.Add([pscustomobject]@{
        Timestamp = (Get-Date).ToString('s')
        ComputerName = $computer
        Category = 'Ping'
        Name = ($job.Labels -join '; ')
        IP = $job.IP
        Port = ''
        Protocol = 'ICMP'
        Reachable = $reachable
        Detail = $detail
    })
}

# 并行建立 TCP 连接；仅握手，不发送认证或设备命令。
$tcpJobs = foreach ($entry in $tcpTargets.GetEnumerator()) {
    $client = [System.Net.Sockets.TcpClient]::new()
    [pscustomobject]@{
        IP = $entry.Value.IP
        Port = $entry.Value.Port
        Labels = $entry.Value.Labels
        Client = $client
        Task = $client.ConnectAsync($entry.Value.IP, $entry.Value.Port)
    }
}

$tcpDeadline = [DateTime]::UtcNow.AddMilliseconds($TcpTimeoutMs)
while ([DateTime]::UtcNow -lt $tcpDeadline -and @($tcpJobs | Where-Object { -not $_.Task.IsCompleted }).Count -gt 0) {
    Start-Sleep -Milliseconds 100
}

foreach ($job in $tcpJobs) {
    $reachable = $job.Client.Connected
    if ($reachable) {
        $detail = 'TCP 连接成功'
    } elseif ($job.Task.IsFaulted) {
        $detail = $job.Task.Exception.GetBaseException().Message
    } else {
        $detail = "$TcpTimeoutMs ms 内无响应"
    }
    $results.Add([pscustomobject]@{
        Timestamp = (Get-Date).ToString('s')
        ComputerName = $computer
        Category = '端口'
        Name = ($job.Labels -join '; ')
        IP = $job.IP
        Port = $job.Port
        Protocol = 'TCP'
        Reachable = $reachable
        Detail = $detail
    })
    $job.Client.Dispose()
}

if (-not (Test-Path -LiteralPath $OutputDirectory)) {
    New-Item -ItemType Directory -Path $OutputDirectory | Out-Null
}
$csvPath = Join-Path $OutputDirectory "network-check-$computer-$timestamp.csv"
$results | Sort-Object Category, IP, Port | Export-Csv -LiteralPath $csvPath -NoTypeInformation -Encoding UTF8

$failed = @($results | Where-Object { -not $_.Reachable })
$passed = @($results | Where-Object { $_.Reachable })

Write-Host "检查完成：成功 $($passed.Count)，失败 $($failed.Count)" -ForegroundColor Cyan
Write-Host "结果文件：$csvPath"
Write-Host ""

if ($failed.Count) {
    Write-Host "以下项目不通：" -ForegroundColor Yellow
    $failed |
        Select-Object Category, Name, IP, Port, Protocol, Detail |
        Format-Table -AutoSize -Wrap
} else {
    Write-Host "全部检测项目均可达。" -ForegroundColor Green
}

Write-Host "提示：Ping 失败但 TCP 成功时，通常只是目标设备禁用了 ICMP，不代表服务不可访问。"
