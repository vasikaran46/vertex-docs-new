<#
.SYNOPSIS
  One-time setup of Vertex Docs on a Windows machine (safe to run again).

.DESCRIPTION
  - backend\.venv with requirements.txt, backend\.env (random SECRET_KEY) from .env.example
  - frontend node_modules and frontend\.env from .env.example
  - Ollama models qwen2.5:3b and bge-m3 (pulled only if missing)
  Optional (large downloads, run once):
  -WithIndicTrans2  IndicTrans2 translation service inside WSL (~2 GB incl. torch CPU)
  -WithSpeech       offline voice input: faster-whisper + Whisper model (~500 MB)
  -WithOcrLanguages Tesseract language data for all supported Indian languages

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -WithIndicTrans2 -WithOcrLanguages
#>
param(
    [switch]$WithIndicTrans2,
    [switch]$WithSpeech,
    [switch]$WithOcrLanguages,
    [string]$WslDistro = ''
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$Frontend = Join-Path $Root 'frontend'
. (Join-Path $PSScriptRoot 'common.ps1')

Write-Step 'Checking prerequisites'
$python = Find-Python
if (-not $python) { throw 'Python 3.10-3.12 not found. Install Python 3.11 from python.org (tick "Add to PATH") and run again.' }
Write-Ok "Python: $python"
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { throw 'Node.js (npm) not found. Install Node.js 20 LTS from nodejs.org and run again.' }
Write-Ok "Node: $(node --version)"
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollama) { Write-Warn 'Ollama not found. Install it from https://ollama.com/download, then run this script again.' }

# ---------------------------------------------------------------- backend
Write-Step 'Backend Python environment'
$venvPython = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    $pyParts = @($python -split ' ')
    $pyArgs = @($pyParts | Select-Object -Skip 1)
    & $pyParts[0] @pyArgs -m venv (Join-Path $Backend '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create backend\.venv' }
}
& $venvPython -m pip install --upgrade pip --quiet
& $venvPython -m pip install -r (Join-Path $Backend 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'pip install failed for backend\requirements.txt' }

$envFile = Join-Path $Backend '.env'
if (-not (Test-Path $envFile)) {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $secret = ($bytes | ForEach-Object { $_.ToString('x2') }) -join ''
    $lines = @(Get-Content (Join-Path $Backend '.env.example')) | ForEach-Object { $_ -replace '^SECRET_KEY=change-me$', "SECRET_KEY=$secret" }
    Write-TextNoBom $envFile ([string[]]$lines)
    Write-Ok 'Created backend\.env with a new random SECRET_KEY'
} else {
    Write-Ok 'backend\.env already exists (left unchanged)'
}

# ---------------------------------------------------------------- frontend
Write-Step 'Frontend packages'
Push-Location $Frontend
try {
    npm install
    if ($LASTEXITCODE -ne 0) { throw 'npm install failed' }
} finally { Pop-Location }
$feEnv = Join-Path $Frontend '.env'
if (-not (Test-Path $feEnv)) {
    Copy-Item (Join-Path $Frontend '.env.example') $feEnv
    Write-Ok 'Created frontend\.env'
}

# ---------------------------------------------------------------- Ollama models
if ($ollama) {
    Write-Step 'Ollama models'
    Start-OllamaIfNeeded
    $installed = (& ollama list) -join "`n"
    foreach ($model in @((Get-DotEnv $envFile 'OLLAMA_MODEL' 'qwen2.5:3b'), (Get-DotEnv $envFile 'OLLAMA_EMBEDDING_MODEL' 'bge-m3:latest'))) {
        $bare = $model -replace ':latest$', ''
        if ($installed -match [regex]::Escape($bare)) { Write-Ok "$model already installed" }
        else { & ollama pull $model; if ($LASTEXITCODE -ne 0) { throw "ollama pull $model failed" } }
    }
}

# ---------------------------------------------------------------- Tesseract OCR
Write-Step 'OCR (Tesseract)'
if (Find-Tesseract) {
    Write-Ok "Tesseract: $(Find-Tesseract)"
    if ($WithOcrLanguages) { & (Join-Path $Backend 'scripts\install_ocr_languages.ps1') }
} else {
    Write-Warn 'Tesseract not found (needed for scanned PDFs and images). Install: winget install UB-Mannheim.TesseractOCR  then run with -WithOcrLanguages'
}

# ---------------------------------------------------------------- IndicTrans2 (WSL)
if ($WithIndicTrans2) {
    Write-Step 'IndicTrans2 translation service (WSL)'
    $distro = Resolve-WslDistro $WslDistro $envFile
    if (-not $distro) { throw 'No WSL Linux distribution found. Install one with: wsl --install -d Ubuntu-22.04  (then reboot and run again).' }
    Set-DotEnv $envFile 'INDICTRANS2_WSL_DISTRO' $distro
    $script = ConvertTo-WslPath $distro (Join-Path $Backend 'services\setup_indictrans2.sh')
    & wsl -d $distro -- bash "$script"
    if ($LASTEXITCODE -ne 0) { throw 'IndicTrans2 setup failed inside WSL (see messages above).' }
    Write-Ok "IndicTrans2 ready in WSL distro '$distro'"
}

# ---------------------------------------------------------------- Offline speech
if ($WithSpeech) {
    Write-Step 'Offline voice input (faster-whisper)'
    & $venvPython -m pip install -r (Join-Path $Backend 'requirements-speech.txt')
    if ($LASTEXITCODE -ne 0) { throw 'pip install faster-whisper failed' }
    $model = Get-DotEnv $envFile 'WHISPER_MODEL' 'small'
    $dir = Join-Path $Backend 'models\whisper'
    & $venvPython -c "from faster_whisper import WhisperModel; WhisperModel('$model', device='cpu', compute_type='int8', download_root=r'$dir'); print('Whisper model ready')"
    if ($LASTEXITCODE -ne 0) { throw 'Whisper model download failed' }
}

Write-Step 'Done'
Write-Host 'Start everything with:  powershell -ExecutionPolicy Bypass -File scripts\start.ps1   (or double-click run-all.bat)'
