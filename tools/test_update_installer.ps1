# Invoked in an isolated directory by test_updates_cs.py. No network or game installation.
$ErrorActionPreference = 'Stop'
$command = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'command.txt'))
if ($command -notmatch '^powershell -NoProfile -Command "([^"]+)"$') { throw 'Invalid Run command' }
$run = [scriptblock]::Create($Matches[1])
$installer = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'install.ps1'))
$fixtureTag = 'v0.15.1'
$fixtureName = "SpireReview-InGame-$fixtureTag.zip"
$site = 'https://github.com/hjhxe/spire-review-ingame/releases/download/v0.15.1'
$fixtureApi = 'https://api.github.com/repos/hjhxe/spire-review-ingame'
$fixtureSha = '1' * 40

function Invoke-TestReleaseApi($Uri, $Headers) {
    $script:requests += $Uri
    if ($Uri -eq "$fixtureApi/releases/tags/$fixtureTag" -or ($scenario -eq 'legacy' -and $Uri -eq "$fixtureApi/releases/latest")) {
        $assets = @($fixtureName, "$fixtureName.sha256", 'install.ps1')
        if ($scenario -eq 'missing') { $assets = @($fixtureName) }
        return @{
            tag_name = if ($scenario -eq 'changed') { 'v0.15.2' } else { $fixtureTag }
            target_commitish = if ($scenario -eq 'branch') { 'dev' } else { 'main' }
            published_at = '2026-01-01'
            draft = $false
            prerelease = ($scenario -eq 'preview')
            assets = @($assets | ForEach-Object { @{name = $_; state = 'uploaded'} })
        }
    }
    if ($Uri -ne "$fixtureApi/compare/$fixtureTag...main?per_page=1") { throw "Unexpected API call $Uri" }
    return @{status='ahead'; base_commit=@{sha=$fixtureSha}; merge_base_commit=@{sha=if ($scenario -eq 'diverged') { '2' * 40 } else { $fixtureSha }}}
}

function Invoke-TestAssetTransfer($Uri, [switch]$UseBasicParsing, $OutFile) {
    $script:requests += $Uri
    if ($Uri -eq "$site/install.ps1") { return @{RawContentStream = [IO.MemoryStream]::new($installer)} }
    if ($Uri -eq "$site/$fixtureName") { Copy-Item -LiteralPath $fixture -Destination $OutFile; return }
    if ($Uri -ne "$site/$fixtureName.sha256") { throw "Unexpected download $Uri" }
    $digest = if ($scenario -eq 'hash') { '0' * 64 } else { (Get-FileHash -LiteralPath $fixture).Hash }
    return @{Content=[Text.Encoding]::ASCII.GetBytes("$digest  $fixtureName")}
}

function Read-TestPause($Prompt) {}
Set-Alias -Name Invoke-RestMethod -Value Invoke-TestReleaseApi -Scope Script
Set-Alias -Name Invoke-WebRequest -Value Invoke-TestAssetTransfer -Scope Script
Set-Alias -Name Read-Host -Value Read-TestPause -Scope Script
foreach ($scenario in 'ok','legacy','changed','branch','preview','diverged','missing','hash','manifest') {
    $script:requests = @()
    $fixture = Join-Path $PSScriptRoot $(if ($scenario -eq 'manifest') { 'wrong.zip' } else { 'good.zip' })
    $env:TEMP = Join-Path $PSScriptRoot $scenario
    New-Item -ItemType Directory -Path $env:TEMP | Out-Null
    $env:TEST_INSTALL_MARKER = Join-Path $env:TEMP 'installed.txt'
    if ($scenario -eq 'legacy') { & ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($installer))) }
    else { & $run }
    if ((Test-Path -LiteralPath $env:TEST_INSTALL_MARKER) -ne ($scenario -in @('ok','legacy'))) {
        throw "Unexpected installation status for $scenario"
    }
    if ($scenario -ne 'legacy' -and ($requests[0] -ne "$site/install.ps1" -or $requests[1] -ne "$fixtureApi/releases/tags/$fixtureTag" -or $requests -match 'latest')) {
        throw "Incorrect release selection for $scenario"
    }
    if ($scenario -in @('branch','preview','diverged','changed','missing') -and $requests -contains "$site/$fixtureName") {
        throw "Unexpected download for $scenario"
    }
    Write-Output "PASS installer $scenario"
}
