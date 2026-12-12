$ErrorActionPreference = "Stop"

$appRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $appRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
        throw "Python launcher (py) не найден. Установите Python 3.15 с python.org и повторите сборку."
    }
    py -3.15 -m venv (Join-Path $appRoot ".venv")
    if ($LASTEXITCODE -ne 0) {
        throw "Не удалось создать .venv на Python 3.15. Установите Python 3.15 с python.org."
    }
}

# A venv created by uv has no pip, so bootstrap it before the install lines below.
& $python -m ensurepip --upgrade
& $python -m pip install --upgrade pip
& $python -m pip install -r (Join-Path $appRoot "requirements.txt") pyinstaller

& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "Universal Video Downloader" `
    --collect-all yt_dlp `
    --collect-all imageio_ffmpeg `
    --distpath (Join-Path $appRoot "dist") `
    --workpath (Join-Path $appRoot "build") `
    --specpath $appRoot `
    (Join-Path $appRoot "app.py")

Write-Host ""
Write-Host "Готово: $(Join-Path $appRoot 'dist\Universal Video Downloader.exe')"
