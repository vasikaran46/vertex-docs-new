$ErrorActionPreference = 'Stop'

$languages = @('eng', 'tam', 'hin', 'mal', 'tel', 'kan', 'ben', 'mar', 'guj', 'pan', 'ori', 'asm', 'san', 'fra', 'deu', 'spa', 'jpn')
$tessdata = Join-Path $env:LOCALAPPDATA 'VertexOCR\tessdata'
$tesseractCommand = Get-Command tesseract -ErrorAction SilentlyContinue
$tesseract = if ($tesseractCommand) { $tesseractCommand.Source } else { $null }

if (-not $tesseract) {
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Tesseract-OCR\tesseract.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Tesseract-OCR\tesseract.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Tesseract-OCR\tesseract.exe')
    )
    $tesseract = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

if (-not $tesseract) {
    throw "Tesseract was not found. Install it first with: winget install UB-Mannheim.TesseractOCR"
}

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
New-Item -ItemType Directory -Force -Path $tessdata | Out-Null

foreach ($language in $languages) {
    $target = Join-Path $tessdata "$language.traineddata"
    $download = "$target.download"
    try {
        Invoke-WebRequest -Uri "https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/$language.traineddata" -OutFile $download -UseBasicParsing
        if ((Get-Item -LiteralPath $download).Length -lt 100000) {
            throw "Downloaded language data for $language is incomplete."
        }
        Move-Item -LiteralPath $download -Destination $target -Force
        Write-Output "Installed $language"
    }
    finally {
        if (Test-Path -LiteralPath $download) {
            Remove-Item -LiteralPath $download -Force
        }
    }
}

$available = & $tesseract --tessdata-dir $tessdata --list-langs
if ($LASTEXITCODE -ne 0) {
    throw "Tesseract could not validate the installed language data at $tessdata."
}

$missing = @($languages | Where-Object { $available -notcontains $_ })
if ($missing.Count -gt 0) {
    throw "Tesseract is missing language data: $($missing -join ', ')."
}

Write-Output "All 12 Vertex Docs OCR languages are installed in $tessdata."
