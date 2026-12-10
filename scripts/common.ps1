# Shared helpers for setup.ps1 and start.ps1 (Windows PowerShell 5.1 compatible).

function Write-Step([string]$text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Write-Ok([string]$text) { Write-Host "    $text" -ForegroundColor Green }
function Write-Warn([string]$text) { Write-Host "    $text" -ForegroundColor Yellow }

function Write-TextNoBom([string]$file, [string[]]$lines) {
    # .env files must not start with a UTF-8 BOM (it would corrupt the first variable name).
    [System.IO.File]::WriteAllLines($file, $lines, (New-Object System.Text.UTF8Encoding($false)))
}

function Find-Python {
    # Returns the command line as a string, e.g. 'py -3.11' or 'python'.
    $ErrorActionPreference = 'Continue'
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in @('3.11', '3.12', '3.10')) {
            & py "-$v" -c "import sys" 2>$null
            if ($LASTEXITCODE -eq 0) { return "py -$v" }
        }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $ver = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($ver -in @('3.10', '3.11', '3.12')) { return 'python' }
    }
    return $null
}

function Get-DotEnv([string]$file, [string]$name, [string]$default = '') {
    if (Test-Path $file) {
        foreach ($line in Get-Content $file) {
            if ($line -match "^\s*$([regex]::Escape($name))\s*=\s*(.*)$") {
                $value = $Matches[1].Trim().Trim('"').Trim("'")
                if ($value) { return $value }
            }
        }
    }
    return $default
}

function Set-DotEnv([string]$file, [string]$name, [string]$value) {
    $lines = @()
    if (Test-Path $file) { $lines = @(Get-Content $file) }
    $found = $false
    $lines = $lines | ForEach-Object {
        if ($_ -match "^\s*$([regex]::Escape($name))\s*=") { $found = $true; "$name=$value" } else { $_ }
    }
    if (-not $found) { $lines += "$name=$value" }
    Write-TextNoBom $file ([string[]]$lines)
}

function Find-Tesseract {
    $cmd = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @((Join-Path $env:ProgramFiles 'Tesseract-OCR\tesseract.exe'),
                     (Join-Path ${env:ProgramFiles(x86)} 'Tesseract-OCR\tesseract.exe'),
                     (Join-Path $env:LOCALAPPDATA 'Programs\Tesseract-OCR\tesseract.exe'))) {
        if ($p -and (Test-Path $p)) { return $p }
    }
    return $null
}

function Test-Url([string]$url) {
    try { Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true } catch { return $false }
}

function Start-OllamaIfNeeded {
    if (Test-Url 'http://127.0.0.1:11434/api/tags') { return }
    if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) { Write-Warn 'Ollama is not installed (https://ollama.com/download).'; return }
    Write-Ok 'Starting Ollama...'
    Start-Process -FilePath 'ollama' -ArgumentList 'serve' -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) { if (Test-Url 'http://127.0.0.1:11434/api/tags') { return }; Start-Sleep -Seconds 1 }
    Write-Warn 'Ollama did not answer on port 11434.'
}

function Get-WslDistros {
    $ErrorActionPreference = 'Continue'
    if (-not (Get-Command wsl -ErrorAction SilentlyContinue)) { return @() }
    # wsl.exe prints UTF-16; strip the NUL characters PowerShell 5.1 leaves behind.
    $names = & wsl -l -q 2>$null | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_ -and $_ -notlike 'docker-desktop*' }
    return @($names)
}

function Resolve-WslDistro([string]$requested, [string]$envFile) {
    if ($requested) { return $requested }
    $configured = Get-DotEnv $envFile 'INDICTRANS2_WSL_DISTRO' ''
    if ($configured) { return $configured }
    $all = @(Get-WslDistros)
    if ($all.Count -gt 0) { return $all[0] }
    return $null
}

function ConvertTo-WslPath([string]$distro, [string]$windowsPath) {
    $ErrorActionPreference = 'Continue'
    $p = (& wsl -d $distro -- wslpath -a ($windowsPath -replace '\\', '/')) | Select-Object -First 1
    return ($p -replace "`0", '').Trim()
}
