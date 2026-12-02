param(
    [string]$File = ""
)

# 读取本地密钥文件，把其中的 NAME=VALUE 加载成环境变量。
#
# 为什么需要这个脚本：代码只从环境变量读配置，而"每次开新终端都要重新 set"很容易漏，
# 漏了以后表现是 /health 里 llm_enabled=false、判别悄悄退回规则链路——看起来能用，
# 其实模型没生效。这个脚本让"加载密钥"变成一条命令。
#
# 用法：
#   powershell -File scripts/load-env.ps1              # 读仓库根目录的 env.local
#   powershell -File scripts/load-env.ps1 -File x.txt
# 说明：只影响当前进程与它的子进程，不写系统环境变量。
# 纪律：密钥文件一律不加版本控制（.gitignore 已排除 .env 与 .env.*）。

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

if (-not $File) {
    foreach ($candidate in @((Join-Path $root '.env'), (Join-Path $root 'env.local'))) {
        if (Test-Path $candidate) { $File = $candidate; break }
    }
}

if (-not $File -or -not (Test-Path $File)) {
    Write-Host '没找到密钥文件（.env 或 env.local）。' -ForegroundColor Yellow
    Write-Host '先复制 env.example 成 .env，再填 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL。'
    Write-Host '不填也能跑：没配模型时判别走规则链路，页面会显示"模型未启用"。'
    exit 1
}

$loaded = 0
foreach ($line in Get-Content -LiteralPath $File) {
    $trimmed = $line.Trim()
    if (-not $trimmed) { continue }
    if ($trimmed.StartsWith('#')) { continue }
    $idx = $trimmed.IndexOf('=')
    if ($idx -lt 1) { continue }
    $name = $trimmed.Substring(0, $idx).Trim()
    $value = $trimmed.Substring($idx + 1).Trim()
    if (-not $name) { continue }
    Set-Item -Path "Env:$name" -Value $value
    $loaded++
}

Write-Host "已从 $File 加载 $loaded 个变量（不打印取值）。" -ForegroundColor Green
Write-Host '接下来：powershell -File scripts/start.ps1 -Port 8000'
