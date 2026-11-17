$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root ".venv\Scripts\python.exe"
$ui = Join-Path $root "desktop_ui"

if (-not (Test-Path $python)) {
    throw "Missing .venv. Run: python -m venv .venv; .venv\Scripts\python.exe -m pip install -r requirements-dev.txt"
}
if (-not (Test-Path (Join-Path $ui "bubble.html"))) {
    throw "Missing desktop_ui\bubble.html"
}
if (-not (Test-Path (Join-Path $ui "chat.html"))) {
    throw "Missing desktop_ui\chat.html"
}

Push-Location $root
try {
    & $python preflight.py
    if ($LASTEXITCODE -ne 0) {
        throw "Preflight failed. Fix the reported configuration before packaging."
    }

    & $python -m PyInstaller `
        --noconfirm `
        --clean `
        --onedir `
        --name DEXPulse `
        --add-data "desktop_ui;desktop_ui" `
        desktop.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed."
    }

    Write-Output "Build complete: $(Join-Path $root 'dist\DEXPulse\DEXPulse.exe')"
}
finally {
    Pop-Location
}
