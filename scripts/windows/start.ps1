# 파일 정리 비서 실행: Docker Desktop 켜기 → 서비스 켜기 → 브라우저 열기
# 바탕화면 아이콘이 이 파일을 실행한다 (아이콘 만들기: install-shortcut.ps1)
$ErrorActionPreference = 'Continue'
$Host.UI.RawUI.WindowTitle = '파일 정리 비서'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$url = 'http://localhost:8501'

# 화면이 응답하는지 확인한다. 프록시를 거치지 않고, IPv4(127.0.0.1)부터 시도한다
# (서비스는 127.0.0.1에만 열려 있어 'localhost'가 IPv6로 가면 응답이 없을 수 있음)
function Test-Web {
    foreach ($name in @('127.0.0.1', 'localhost')) {
        try {
            $request = [System.Net.HttpWebRequest]::Create("http://${name}:8501/_stcore/health")
            $request.Proxy = $null
            $request.Timeout = 3000
            $response = $request.GetResponse()
            $ok = [int]$response.StatusCode -eq 200
            $response.Close()
            if ($ok) { return $true }
        } catch { }
    }
    return $false
}
function Stop-WithError($message) {
    Write-Host ''
    Write-Host $message -ForegroundColor Red
    Read-Host '엔터를 누르면 창을 닫습니다'
    exit 1
}

# Docker Desktop 실행 파일 찾기: 설치 위치가 PC마다 달라서 여러 곳을 차례로 본다
function Find-DockerDesktop {
    $candidates = @()
    # 1) docker 명령이 있는 곳에서 거슬러 올라가기 (...\Docker\resources\bin\docker.exe → ...\Docker\Docker Desktop.exe)
    $cli = Get-Command docker -ErrorAction SilentlyContinue
    if ($cli -and $cli.Source) {
        $dir = Split-Path $cli.Source -Parent
        for ($i = 0; $i -lt 3 -and $dir; $i++) {
            $candidates += Join-Path $dir 'Docker Desktop.exe'
            $dir = Split-Path $dir -Parent
        }
    }
    # 2) 흔한 설치 위치
    foreach ($base in @($env:ProgramFiles, $env:ProgramW6432, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if ($base) {
            $candidates += Join-Path $base 'Docker\Docker\Docker Desktop.exe'
            $candidates += Join-Path $base 'Programs\Docker\Docker\Docker Desktop.exe'
        }
    }
    # 3) 설치 정보(레지스트리)의 설치 경로
    foreach ($key in @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop',
                       'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop')) {
        $loc = (Get-ItemProperty $key -ErrorAction SilentlyContinue).InstallLocation
        if ($loc) { $candidates += Join-Path $loc 'Docker Desktop.exe' }
    }
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    # 4) 바탕화면·시작 메뉴의 'Docker Desktop' 바로가기가 가리키는 파일
    $shell = New-Object -ComObject WScript.Shell
    $places = @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('CommonDesktopDirectory'),
                [Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('CommonPrograms'))
    foreach ($place in $places) {
        if (-not $place) { continue }
        $links = Get-ChildItem $place -Filter 'Docker Desktop*.lnk' -Recurse -ErrorAction SilentlyContinue
        foreach ($link in $links) {
            $target = $shell.CreateShortcut($link.FullName).TargetPath
            if ($target -and (Test-Path $target)) { return $target }
        }
    }
    return $null
}

# 이미 켜져 있으면 바로 연다
if (Test-Web) { Start-Process $url; exit 0 }

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-WithError 'Docker Desktop이 설치돼 있지 않습니다.'
}

docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Docker Desktop을 켜는 중이에요... (처음에는 1분쯤 걸려요)'
    $exe = Find-DockerDesktop
    if (-not $exe) {
        Stop-WithError 'Docker Desktop 실행 파일을 찾지 못했습니다. Docker Desktop을 직접 연 뒤 아이콘을 다시 눌러 주세요.'
    }
    Start-Process $exe
    $deadline = (Get-Date).AddMinutes(3)
    do {
        Start-Sleep -Seconds 3
        docker info *> $null
    } until ($LASTEXITCODE -eq 0 -or (Get-Date) -gt $deadline)
    if ($LASTEXITCODE -ne 0) {
        Stop-WithError 'Docker Desktop이 3분 안에 켜지지 않았습니다. Docker Desktop을 직접 연 뒤 아이콘을 다시 눌러 주세요.'
    }
}

Write-Host '서비스를 켜는 중이에요...'
Push-Location $repo
docker compose up -d
$code = $LASTEXITCODE
Pop-Location
if ($code -ne 0) { Stop-WithError '서비스를 켜지 못했습니다. 위 메시지를 확인해 주세요.' }

Write-Host '화면이 준비되기를 기다리는 중이에요...'
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    if (Test-Web) { Start-Process $url; exit 0 }
    Start-Sleep -Seconds 2
}
# 서비스는 켜졌는데 확인만 안 되는 경우가 있어, 일단 브라우저를 연다
Write-Host '준비 확인이 안 됐지만 브라우저를 열어요. 화면이 비어 있으면 잠시 뒤 새로 고침(F5)을 눌러 주세요.' -ForegroundColor Yellow
Start-Process $url
Start-Sleep -Seconds 5
