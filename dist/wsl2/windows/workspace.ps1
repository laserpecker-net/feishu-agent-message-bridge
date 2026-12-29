param([string]$Distro = 'Ubuntu')
$ErrorActionPreference = 'Stop'

if ($Distro -cnotmatch '^(?!-)(?!\.{1,2}\z)[A-Za-z0-9._-]{1,64}\z') {
    Write-Host '发行版名称无效。仅允许 1-64 位 ASCII 字母、数字、点、下划线和连字符，不能包含路径、以连字符开头或是 . 或 ..。请更正后重试。'
    exit 2
}

try {
    $entry = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'workspace_entry.py') -ErrorAction Stop
    function Invoke-Entry([string]$Action) {
        $wslArgs = @('-d', $Distro, '--exec', '/usr/bin/python3', '-I', '-', $Action)
        $lines = @($entry | & wsl.exe @wslArgs 2>$null)
        if ($LASTEXITCODE -ne 0) { throw 'entry failed' }
        $line = $lines -join "`n"
        if ($line -match '[\r\n]') { throw 'invalid output' }
        return $line
    }

    $result = Invoke-Entry 'check'
    if ($result -ceq 'CONFIRM') {
        Write-Host '首次使用需要启用或修复本机工作台。'
        Write-Host '将短暂重启原用户服务；原有设置、自动发送和管理员授权均保持不变。'
        if ((Read-Host '确认启用请输入 Y') -cne 'Y') {
            Write-Host '已取消，未做任何更改。'
            exit 2
        }
        $result = Invoke-Entry 'enable'
    }

    if ($result -cmatch '^READY ([A-Za-z_][A-Za-z0-9._-]{0,31})\z') {
        $user = $Matches[1]
    } else {
        throw 'not ready'
    }

    $page = "\\wsl.localhost\$Distro\home\$user\.feishu-personal-agent\workspace.html"
    if (-not (Test-Path -LiteralPath $page -PathType Leaf)) { throw 'page missing' }
    Start-Process -FilePath $page
} catch {
    Write-Host '操作失败。请确认 WSL 与所选发行版可用、工作台已正确初始化，然后重试。'
    exit 1
}
exit 0
