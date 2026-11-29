# Baut fotocull fuer Windows x64 und packt den Ordner in ein zip.
#
# Aufruf (PowerShell, im Projekt): packaging\build-windows.ps1
# Ergebnis: packaging\dist\fotocull-<version>-windows-x64.zip
#
# fotocull.exe ist die Oberflaeche (WebView2 des Systems), fotocull-cli.exe die
# Konsolen-Exe fuer Kommandozeile und MCP-Server: die GUI-Exe hat keine brauchbare
# Standardein- und -ausgabe. Signiert wird nicht (SmartScreen warnt beim ersten Start).
$ErrorActionPreference = "Stop"

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $Here
$Py = if ($env:PYTHON) { $env:PYTHON } else { Join-Path $Root ".venv\Scripts\python.exe" }

# Der Pfad geht als Argument hinein, nicht in den Python-Text: ein Apostroph im Pfad bricht ihn nicht.
$Version = & $Py -c "import sys; sys.path.insert(0, sys.argv[1]); import fotocull; print(fotocull.__version__)" $Root |
    Select-Object -Last 1
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($Version)) {
    throw "Die Version von fotocull laesst sich nicht lesen (Python: $Py)."
}
$Version = "$Version".Trim()
$Zip = Join-Path $Here "dist\fotocull-$Version-windows-x64.zip"

$Html = Get-Item (Join-Path $Root "fotocull\static\index.html")
$Css = Get-Item (Join-Path $Root "fotocull\static\app.css")
if ($Html.LastWriteTime -gt $Css.LastWriteTime) {
    Write-Error "app.css ist aelter als index.html. Erst 'npm run css' laufen lassen."
}

Write-Host "==> Bundle bauen"
foreach ($d in "dist", "build") {
    $p = Join-Path $Here $d
    if (Test-Path $p) { Remove-Item -Recurse -Force $p }
}
& $Py -m PyInstaller --noconfirm --clean --distpath (Join-Path $Here "dist") `
    --workpath (Join-Path $Here "build") (Join-Path $Here "fotocull.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller ist fehlgeschlagen" }

Write-Host "==> zip schreiben"
Copy-Item (Join-Path $Root "README.md") (Join-Path $Here "dist\fotocull\LIESMICH.md")
Copy-Item (Join-Path $Here "LIESMICH-Windows.txt") (Join-Path $Here "dist\fotocull\LIESMICH-Windows.txt")
if (Test-Path $Zip) { Remove-Item -Force $Zip }
Compress-Archive -Path (Join-Path $Here "dist\fotocull") -DestinationPath $Zip

$Size = "{0:N0} MB" -f ((Get-Item $Zip).Length / 1MB)
Write-Host "==> fertig: $Zip ($Size)"
