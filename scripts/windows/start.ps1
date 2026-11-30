# 파일 정리 비서 실행: Docker Desktop 켜기 → 서비스 켜기 → 브라우저 열기
# 바탕화면 아이콘이 이 파일을 실행한다 (아이콘 만들기: install-shortcut.ps1)
$ErrorActionPreference = 'Continue'
$Host.UI.RawUI.WindowTitle = '파일 정리 비서'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$url = 'http://localhost:8501'

function Test-Web {
    try { Invoke-WebRequest "$url/_stcore/health" -UseBasicParsing -TimeoutSec 2 | Out-Null; return $true }
    catch { return $false }
}
function Stop-WithError($message) {
    Write-Host ''
    Write-Host $message -ForegroundColor Red
    Read-Host '엔터를 누르면 창을 닫습니다'
    exit 1
}

# 이미 켜져 있으면 바로 연다
if (Test-Web) { Start-Process $url; exit 0 }

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-WithError 'Docker Desktop이 설치돼 있지 않습니다.'
}

docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Docker Desktop을 켜는 중이에요... (처음에는 1분쯤 걸려요)'
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (-not (Test-Path $exe)) { Stop-WithError "Docker Desktop을 찾지 못했습니다: $exe" }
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
$deadline = (Get-Date).AddMinutes(2)
while ((Get-Date) -lt $deadline) {
    if (Test-Web) { Start-Process $url; exit 0 }
    Start-Sleep -Seconds 2
}
Stop-WithError "화면이 2분 안에 뜨지 않았습니다. 브라우저에서 $url 을 직접 열어 보세요."
