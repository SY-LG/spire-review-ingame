# 尖塔复盘一键安装。复盘内复制的命令指定已检查的标签，避免安装时切换版本。
# 用法（Win+R）：powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://github.com/hjhxe/spire-review-ingame/releases/latest/download/install.ps1 | iex"
param([string]$Tag = '')

$ErrorActionPreference = 'Stop'
try { & "$env:SystemRoot\System32\chcp.com" 65001 | Out-Null } catch { }
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }

$repo = 'hjhxe/spire-review-ingame'
$headers = @{ 'User-Agent' = 'SpireReviewInstaller' }
$doctor = $null
$previousSource = $env:SPIRE_REVIEW_INSTALL_SOURCE
function Write-InstallStep([string]$Step, [string]$Status = 'running') {
    $script:installStep = $Step
    try {
        $dir = Join-Path $env:LOCALAPPDATA 'SpireReview\diagnostics'
        [void][IO.Directory]::CreateDirectory($dir)
        $safeTag = if ($Tag -cmatch '\Av[0-9]+\.[0-9]+\.[0-9]+\z') { $Tag } else { '' }
        [IO.File]::WriteAllText((Join-Path $dir 'install.txt'), "$Step|$Status||online|$safeTag")
    } catch { }
}

function Find-Python {
    if ($env:SPIRE_REVIEW_PYTHON) {
        return @{ exe = $env:SPIRE_REVIEW_PYTHON; args = @() }
    }
    foreach ($candidate in @(@{ exe = 'python'; args = @() }, @{ exe = 'py'; args = @('-3.11') })) {
        if (-not (Get-Command $candidate.exe -ErrorAction SilentlyContinue)) { continue }
        & $candidate.exe @($candidate.args) -c "import sys, numpy, torch; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { return $candidate }
    }
    throw '没有找到带 numpy 和 torch 的 Python 3.11+。请先安装，或设置环境变量 SPIRE_REVIEW_PYTHON 指向 python.exe。'
}

try {
    Write-InstallStep release
    $api = "https://api.github.com/repos/$repo"
    $stable = '\Av(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\z'
    if ($Tag -and $Tag -cnotmatch $stable) { throw '更新标签无效。' }
    $path = if ($Tag) { "tags/$Tag" } else { 'latest' }
    $release = Invoke-RestMethod -Uri "$api/releases/$path" -Headers $headers
    if ($release.tag_name -cnotmatch $stable -or ($Tag -and $release.tag_name -cne $Tag) -or
        $release.draft -ne $false -or $release.prerelease -ne $false -or -not $release.published_at) {
        throw '无法核实指定的正式版。'
    }
    $Tag = $release.tag_name
    $compare = Invoke-RestMethod -Uri "$api/compare/$Tag...main?per_page=1" -Headers $headers
    $sha = $compare.base_commit.sha
    if ($sha -cnotmatch '\A[0-9a-f]{40}\z' -or $compare.merge_base_commit.sha -cne $sha -or
        $compare.status -cnotin @('identical', 'ahead') -or $release.target_commitish -cnotin @('main', $sha)) {
        throw "无法确认 $Tag 来自 main 分支。"
    }
    $zipName = "SpireReview-InGame-$Tag.zip"
    $files = @($release.assets | Where-Object { $_.state -eq 'uploaded' } | ForEach-Object { $_.name })
    if ($zipName -cnotin $files -or "$zipName.sha256" -cnotin $files) { throw "$Tag 缺少安装包或校验文件。" }

    $work = Join-Path $env:TEMP ("SpireReview-$Tag-" + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $work | Out-Null
    $zip = Join-Path $work $zipName
    $url = "https://github.com/$repo/releases/download/$Tag/$zipName"
    Write-InstallStep download
    Write-Host "正在下载 $zipName…"
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
    $raw = Invoke-WebRequest -Uri "$url.sha256" -UseBasicParsing
    $text = if ($raw.Content -is [byte[]]) { [Text.Encoding]::ASCII.GetString($raw.Content) } else { [string]$raw.Content }
    Write-InstallStep checksum
    $expected = $text.Trim().Split()[0].ToLower()
    $actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    if ($actual -ne $expected) { throw "安装包校验失败：期望 $expected，实际 $actual。" }
    Write-Host '安装包校验通过。'

    Write-InstallStep extract
    $extract = Join-Path $work 'package'
    Expand-Archive -Path $zip -DestinationPath $extract -Force
    $packageRoot = Join-Path $extract 'SpireReviewInGame'
    if (-not (Test-Path (Join-Path $packageRoot 'install.py'))) { throw '安装包结构不正确：缺少 install.py。' }

    Write-InstallStep manifest
    $manifest = Get-Content -LiteralPath (Join-Path $packageRoot 'SpireReviewInGame\SpireReviewInGame.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.id -cne 'SpireReviewInGame' -or "v$($manifest.version)" -cne $Tag) { throw "安装包版本与 $Tag 不符。" }

    $doctor = Join-Path $packageRoot '尖塔复盘自检.exe'
    Write-InstallStep python
    $python = Find-Python
    Write-InstallStep begin
    $env:SPIRE_REVIEW_INSTALL_SOURCE = 'online'
    Write-Host ("开始安装 {0}（请确认游戏已完全退出）…" -f $tag)
    Push-Location $packageRoot
    try {
        & $python.exe @($python.args) -B install.py
        $code = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if ($code -ne 0) { throw "安装没有完成（退出码 $code），请按上面的提示处理后重试。" }
    Write-Host ''
    Write-Host ("安装完成：{0}" -f $tag) -ForegroundColor Green
} catch {
    Write-Host ''
    Write-Host ('安装失败：' + $_.Exception.Message) -ForegroundColor Red
    if ($script:installStep -ne 'begin') { Write-InstallStep $script:installStep failed }
    if ($doctor -and (Test-Path -LiteralPath $doctor -PathType Leaf)) {
        try { Start-Process -FilePath $doctor -ArgumentList '--from','online','trace' -WindowStyle Normal }
        catch { Write-Host '请手动打开下载页提供的尖塔复盘自检程序。' }
    } else {
        Write-Host '可单独下载「尖塔复盘自检.exe」，打开后把诊断图片发给作者。'
    }
} finally {
    $env:SPIRE_REVIEW_INSTALL_SOURCE = $previousSource
    Write-Host ''
    Read-Host '按回车关闭窗口'
}
