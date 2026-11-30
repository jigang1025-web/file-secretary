# 바탕화면에 '파일 정리 비서' 아이콘을 만든다. 한 번만 실행하면 된다.
#   powershell -ExecutionPolicy Bypass -File scripts\windows\install-shortcut.ps1
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$desktop = [Environment]::GetFolderPath('Desktop')
$link = Join-Path $desktop '파일 정리 비서.lnk'

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSScriptRoot\start.ps1`""
$shortcut.WorkingDirectory = $repo
$shortcut.IconLocation = Join-Path $PSScriptRoot 'file-secretary.ico'
$shortcut.Description = '파일 정리 비서 열기'
$shortcut.Save()

Write-Host "바탕화면에 아이콘을 만들었어요: $link"
