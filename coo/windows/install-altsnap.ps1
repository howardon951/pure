<#
.SYNOPSIS
  Install or update official AltSnap (RamonUnch/AltSnap x64 Portable) without admin/UAC,
  add Startup + Start Menu shortcuts, and start AltSnap.
  Pairs with borderless Alacritty (decorations = "None"): Alt+Left drag, Alt+Right resize.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1 -Force
#>
[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$installDir = Join-Path $env:LOCALAPPDATA "Programs\AltSnap"
$exePath    = Join-Path $installDir "AltSnap.exe"
$startupLnk = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\AltSnap.lnk"
$menuLnk    = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AltSnap.lnk"

if (-not (Test-Path $exePath) -or $Force) {
    Write-Host "[pure] Fetching latest RamonUnch/AltSnap release..."
    $headers = @{ "User-Agent" = "pure-windows-setup" }
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/RamonUnch/AltSnap/releases/latest" -Headers $headers
    $asset   = $release.assets | Where-Object { $_.name -match 'bin_x64\.zip$' } | Select-Object -First 1
    if (-not $asset) {
        throw "No official x64 portable zip (*bin_x64.zip) found in latest release."
    }

    $tmpZip = Join-Path $env:TEMP $asset.name
    Write-Host "[pure] Downloading $($asset.name) ($($release.tag_name))..."
    Invoke-WebRequest -Uri $asset.browser_download_url -Headers $headers -OutFile $tmpZip

    Get-Process -Name AltSnap -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300

    New-Item -ItemType Directory -Path $installDir -Force | Out-Null
    Expand-Archive -Path $tmpZip -DestinationPath $installDir -Force
    Remove-Item -Path $tmpZip -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "[pure] AltSnap already installed: $exePath (pass -Force to update)"
}

if (-not (Test-Path $exePath)) {
    throw "AltSnap.exe not found after install: $exePath"
}

$wsh = New-Object -ComObject WScript.Shell
foreach ($lnkPath in @($startupLnk, $menuLnk)) {
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $exePath
    $sc.WorkingDirectory = $installDir
    $sc.Description = "AltSnap - Alt+Left drag / Alt+Right resize windows"
    $sc.Save()
}

if (-not (Get-Process -Name AltSnap -ErrorAction SilentlyContinue)) {
    Start-Process -FilePath $exePath -WorkingDirectory $installDir
}

$ver = (Get-Item $exePath).VersionInfo.FileVersion
Write-Host "[pure] AltSnap $ver ready: $exePath"
Write-Host "[pure] Controls: Alt+Left drag | Alt+Right resize | Win+Arrow snap"
