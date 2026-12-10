<#
.SYNOPSIS
  Start Vertex Docs: Ollama, the IndicTrans2 service (WSL), the backend and the frontend.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start.ps1
  powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Only indictrans
#>
param(
    [ValidateSet('all', 'ollama', 'indictrans', 'backend', 'frontend')]
    [string]$Only = 'all'
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$Frontend = Join-Path $Root 'frontend'
$envFile = Join-Path $Backend '.env'
. (Join-Path $PSScriptRoot 'common.ps1')

function Want([string]$part) { return ($Only -eq 'all' -or $Only -eq $part) }

if (Want 'ollama') {
    Write-Step 'Ollama (Qwen 2.5 3B + BGE-M3)'
    Start-OllamaIfNeeded
    if (Test-Url 'http://127.0.0.1:11434/api/tags') { Write-Ok 'Ollama is running on http://127.0.0.1:11434' }
}

if (Want 'indictrans') {
    Write-Step 'IndicTrans2 translation service'
    $port = 7861
    if (Test-Url "http://127.0.0.1:$port/health") {
        Write-Ok "Already running on http://127.0.0.1:$port"
    } else {
        $distro = Resolve-WslDistro '' $envFile
        if (-not $distro) {
            Write-Warn 'WSL is not set up, so Indian-language translation will use the local Qwen model (lower quality). See README: scripts\setup.ps1 -WithIndicTrans2'
        } else {
            $launcher = ConvertTo-WslPath $distro (Join-Path $Backend 'services\run_indictrans2.sh')
            Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $distro, '--', 'bash', "`"$launcher`"")
            Write-Ok "Starting in WSL '$distro' (first load takes ~30 s) -> http://127.0.0.1:$port"
        }
    }
}

if (Want 'backend') {
    Write-Step 'Backend (FastAPI on http://127.0.0.1:8000)'
    $py = Join-Path $Backend '.venv\Scripts\python.exe'
    if (-not (Test-Path $py)) { throw 'backend\.venv is missing. Run scripts\setup.ps1 first.' }
    Start-Process -FilePath 'powershell.exe' -WorkingDirectory $Backend -ArgumentList @(
        '-NoExit', '-Command', "`$host.UI.RawUI.WindowTitle='Vertex Docs - Backend'; & '$py' -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload --reload-dir app")
}

if (Want 'frontend') {
    Write-Step 'Frontend (Vite on http://localhost:5173)'
    if (-not (Test-Path (Join-Path $Frontend 'node_modules'))) { throw 'frontend\node_modules is missing. Run scripts\setup.ps1 first.' }
    Start-Process -FilePath 'powershell.exe' -WorkingDirectory $Frontend -ArgumentList @(
        '-NoExit', '-Command', "`$host.UI.RawUI.WindowTitle='Vertex Docs - Frontend'; npm run dev")
}

if ($Only -eq 'all') {
    Write-Step 'Open http://localhost:5173  (model status: http://127.0.0.1:8000/api/models/health)'
}
