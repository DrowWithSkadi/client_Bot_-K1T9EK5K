# Первый запуск: скачивает портативный Python с python.org в папку .python
# и ставит библиотеки. В систему ничего не устанавливается.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # иначе загрузка в PowerShell 5 очень медленная
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$py  = Join-Path $dir '.python'
$ver = '3.12.10'
$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }

try {
    Write-Host ''
    Write-Host 'Первый запуск: скачиваю портативный Python с python.org (~10 МБ)...' -ForegroundColor Cyan
    if (Test-Path $py) { Remove-Item $py -Recurse -Force }
    $zip = Join-Path $env:TEMP "channelcleaner-python-$ver.zip"
    Invoke-WebRequest "https://www.python.org/ftp/python/$ver/python-$ver-embed-$arch.zip" -OutFile $zip -UseBasicParsing
    Expand-Archive $zip $py -Force
    Remove-Item $zip -Force

    # Разрешаем site-packages и импорт файлов бота из папки выше (..)
    $pth = Get-ChildItem $py -Filter 'python*._pth' | Select-Object -First 1
    $stdlib = (Get-ChildItem $py -Filter 'python3*.zip' | Select-Object -First 1).Name
    Set-Content $pth.FullName "$stdlib`r`n.`r`n..`r`nimport site" -Encoding Ascii

    Write-Host 'Устанавливаю pip...' -ForegroundColor Cyan
    Invoke-WebRequest 'https://bootstrap.pypa.io/get-pip.py' -OutFile (Join-Path $py 'get-pip.py') -UseBasicParsing
    & (Join-Path $py 'python.exe') (Join-Path $py 'get-pip.py') -q --no-warn-script-location
    if ($LASTEXITCODE -ne 0) { throw 'не удалось установить pip' }

    Write-Host 'Устанавливаю библиотеки бота (1-2 минуты)...' -ForegroundColor Cyan
    # Портативный Python игнорирует PYTHONPATH, поэтому обычная изолированная сборка
    # пакетов (нужна для pyaes из Telethon) не работает — ставим setuptools заранее
    & (Join-Path $py 'python.exe') -m pip install -q --no-warn-script-location setuptools wheel
    if ($LASTEXITCODE -ne 0) { throw 'не удалось установить setuptools' }
    & (Join-Path $py 'python.exe') -m pip install -q --no-warn-script-location --no-build-isolation -r (Join-Path $dir 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'не удалось установить библиотеки' }

    New-Item (Join-Path $py '.ready') -ItemType File -Force | Out-Null
    Write-Host 'Готово! Запускаю бота.' -ForegroundColor Green
    Write-Host ''
    exit 0
}
catch {
    Write-Host ''
    Write-Host "Ошибка установки: $_" -ForegroundColor Red
    Write-Host 'Проверь интернет и запусти start.bat ещё раз.'
    if (Test-Path $py) { Remove-Item $py -Recurse -Force -ErrorAction SilentlyContinue }
    exit 1
}
