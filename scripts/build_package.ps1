# Build AI Switch for Windows (PowerShell)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$Version = (Get-Content VERSION -Raw).Trim()
Write-Host "==> Building AI Switch v$Version for windows-amd64"

$Python = "python"
$PythonArgs = @()
try { & $Python -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' 2>$null }
catch { $LASTEXITCODE = 1 }
if ($LASTEXITCODE -ne 0) {
    $Python = ""
    foreach ($Minor in @(13, 12, 11, 10)) {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            & py "-3.$Minor" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' 2>$null
            if ($LASTEXITCODE -eq 0) { $Python = "py"; $PythonArgs = @("-3.$Minor"); break }
        }
    }
}
if (-not $Python) { throw "Python 3.10 or newer is required (install it or set up the py launcher)." }

& $Python @PythonArgs -m pip install -q -r requirements.txt "pyinstaller>=6.0"
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed" }
if (Test-Path build) { Remove-Item -Recurse -Force build }
if (Test-Path dist) { Remove-Item -Recurse -Force dist }

& $Python @PythonArgs -m PyInstaller --noconfirm --clean --distpath dist --workpath build/pyinstaller packaging/ai-switch.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$OutDir = "dist/packages"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$Asset = "ai-switch-$Version-windows-amd64"
$Stage = Join-Path $OutDir $Asset
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force -Path $Stage | Out-Null

Copy-Item dist/ai-switch.exe $Stage/
Copy-Item README.md,LICENSE,VERSION $Stage/ -ErrorAction SilentlyContinue
& $Python @PythonArgs scripts/copy_package_docs.py $Stage
if ($LASTEXITCODE -ne 0) { throw "Public documentation copy failed" }
Copy-Item -Recurse browser-extension $Stage/
@"
@echo off
cd /d %~dp0
ai-switch.exe
"@ | Set-Content -Path (Join-Path $Stage "start.bat") -Encoding ASCII

$Zip = Join-Path $OutDir "$Asset.zip"
if (Test-Path $Zip) { Remove-Item -Force $Zip }
Compress-Archive -Path $Stage -DestinationPath $Zip
Write-Host "✅ Package ready: $Zip"
Get-Item $Zip | Format-List FullName,Length
