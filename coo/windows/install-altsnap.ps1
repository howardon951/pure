<#
.SYNOPSIS
  Install or update official AltSnap (RamonUnch/AltSnap x64 Portable) without admin/UAC,
  configure Win-key bindings (avoiding tmux Alt hotkey conflicts), add Startup + Start Menu
  shortcuts, and start AltSnap.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1 -Force
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1 -UseAlt
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$UseAlt,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$installDir = Join-Path $env:LOCALAPPDATA "Programs\AltSnap"
$exePath    = Join-Path $installDir "AltSnap.exe"
$iniPath    = Join-Path $installDir "AltSnap.ini"
$dniPath    = Join-Path $installDir "AltSnap.dni"
$startupLnk = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\AltSnap.lnk"
$menuLnk    = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AltSnap.lnk"

$desiredHotkeys  = if ($UseAlt) { "A4 A5" } else { "5B 5C" }
$desiredFocus    = "1"
$desiredKillkeys = "09 2E 20"

function Set-IniKeyValue {
    param(
        [string]$Content,
        [string]$Section,
        [string]$Key,
        [string]$Value
    )
    $nl = if ($Content.Contains("`r`n")) { "`r`n" } else { "`n" }
    $pat = "(?m)^" + [regex]::Escape($Key) + "=[^\r\n]*"
    if ([regex]::IsMatch($Content, $pat)) {
        return [regex]::Replace($Content, $pat, ($Key + "=" + $Value), 1)
    }
    $secPat = "(?m)^(\[" + [regex]::Escape($Section) + "\]\r?$)"
    if ([regex]::IsMatch($Content, $secPat)) {
        return [regex]::Replace($Content, $secPat, ('$1' + $nl + $Key + "=" + $Value), 1)
    }
    return ($Content.TrimEnd() + $nl + $nl + "[" + $Section + "]" + $nl + $Key + "=" + $Value + $nl)
}

$didInstallOrUpdate = $false

if (-not (Test-Path -LiteralPath $exePath) -or $Force) {
    Write-Host "[pure] Fetching latest RamonUnch/AltSnap release..."
    $headers = @{ "User-Agent" = "pure-windows-setup" }
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/RamonUnch/AltSnap/releases/latest" -Headers $headers
    $asset   = $release.assets | Where-Object { $_.name -match 'bin_x64\.zip$' } | Select-Object -First 1
    if (-not $asset) {
        throw "No official x64 portable zip (*bin_x64.zip) found in latest release."
    }

    $tmpZip = Join-Path $env:TEMP $asset.name
    $savedIniBytes = $null
    if (Test-Path -LiteralPath $iniPath) {
        $savedIniBytes = [IO.File]::ReadAllBytes($iniPath)
    }

    Write-Host "[pure] Downloading $($asset.name) ($($release.tag_name))..."
    Invoke-WebRequest -Uri $asset.browser_download_url -Headers $headers -UseBasicParsing -OutFile $tmpZip

    Get-Process -Name AltSnap -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300

    New-Item -ItemType Directory -Path $installDir -Force | Out-Null
    Expand-Archive -LiteralPath $tmpZip -DestinationPath $installDir -Force
    Remove-Item -LiteralPath $tmpZip -Force -ErrorAction SilentlyContinue

    if ($null -ne $savedIniBytes) {
        [IO.File]::WriteAllBytes($iniPath, $savedIniBytes)
    }
    $didInstallOrUpdate = $true
} else {
    Write-Host "[pure] AltSnap already installed: $exePath (pass -Force to update)"
}

if (-not (Test-Path -LiteralPath $exePath)) {
    throw "AltSnap.exe not found after install: $exePath"
}

if (-not (Test-Path -LiteralPath $iniPath)) {
    if (Test-Path -LiteralPath $dniPath) {
        [IO.File]::Copy($dniPath, $iniPath, $false)
    } else {
        $defaultIni = "[General]`r`nAutoFocus=$desiredFocus`r`n`r`n[Input]`r`nHotkeys=$desiredHotkeys`r`nKillkeys=$desiredKillkeys`r`n"
        $utf16 = New-Object System.Text.UnicodeEncoding($false, $true)
        [IO.File]::WriteAllText($iniPath, $defaultIni, $utf16)
    }
}

# Preserve original AltSnap.ini encoding (normally UTF-16LE with BOM)
$rawBytes = [IO.File]::ReadAllBytes($iniPath)
$encoding = $null
$iniText  = $null

if ($rawBytes.Length -ge 2 -and $rawBytes[0] -eq 0xFF -and $rawBytes[1] -eq 0xFE) {
    $encoding = New-Object System.Text.UnicodeEncoding($false, $true)
    $iniText  = $encoding.GetString($rawBytes, 2, $rawBytes.Length - 2)
} elseif ($rawBytes.Length -ge 2 -and $rawBytes[0] -eq 0xFE -and $rawBytes[1] -eq 0xFF) {
    $encoding = New-Object System.Text.UnicodeEncoding($true, $true)
    $iniText  = $encoding.GetString($rawBytes, 2, $rawBytes.Length - 2)
} elseif ($rawBytes.Length -ge 3 -and $rawBytes[0] -eq 0xEF -and $rawBytes[1] -eq 0xBB -and $rawBytes[2] -eq 0xBF) {
    $encoding = New-Object System.Text.UTF8Encoding($true)
    $iniText  = $encoding.GetString($rawBytes, 3, $rawBytes.Length - 3)
} else {
    $encoding = New-Object System.Text.UTF8Encoding($false)
    $iniText  = $encoding.GetString($rawBytes)
}

$updatedText = $iniText
$updatedText = Set-IniKeyValue -Content $updatedText -Section "Input"   -Key "Hotkeys"   -Value $desiredHotkeys
$updatedText = Set-IniKeyValue -Content $updatedText -Section "General" -Key "AutoFocus" -Value $desiredFocus
$updatedText = Set-IniKeyValue -Content $updatedText -Section "Input"   -Key "Killkeys"  -Value $desiredKillkeys

$iniChanged = ($updatedText -cne $iniText)
if ($iniChanged) {
    # Stop AltSnap before writing ini so it does not overwrite our changes on exit
    $wasRunning = @(Get-Process -Name AltSnap -ErrorAction SilentlyContinue).Count -gt 0
    if ($wasRunning) {
        Get-Process -Name AltSnap -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 300
    }
    [IO.File]::WriteAllText($iniPath, $updatedText, $encoding)
    Write-Host "[pure] Updated AltSnap.ini: Hotkeys=$desiredHotkeys | AutoFocus=$desiredFocus | Killkeys=$desiredKillkeys"
} else {
    Write-Host "[pure] AltSnap.ini already configured: Hotkeys=$desiredHotkeys | AutoFocus=$desiredFocus | Killkeys=$desiredKillkeys"
}

$modLabel = if ($UseAlt) { "Alt" } else { "Win" }
$wsh = New-Object -ComObject WScript.Shell
foreach ($lnkPath in @($startupLnk, $menuLnk)) {
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $exePath
    $sc.WorkingDirectory = $installDir
    $sc.Description = "AltSnap - $modLabel+Left drag / $modLabel+Right resize windows"
    $sc.Save()
}

if (-not $NoStart) {
    if (-not (Get-Process -Name AltSnap -ErrorAction SilentlyContinue)) {
        Start-Process -FilePath $exePath -WorkingDirectory $installDir
    }
}

$ver = (Get-Item -LiteralPath $exePath).VersionInfo.FileVersion
Write-Host "[pure] AltSnap $ver ready: $exePath"
Write-Host "[pure] Controls: $modLabel+Left drag | $modLabel+Right resize | Win+Arrow snap"
