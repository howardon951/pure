<#
.SYNOPSIS
  One-command Windows 11 desktop setup for pure:
  Alacritty (borderless Catppuccin Mocha + SSH) + Cascadia Mono + AltSnap (Win-key mode).
  Works both from a local git clone and remotely via:
    irm https://raw.githubusercontent.com/ssyuand/pure/main/coo/windows/setup.ps1 | iex

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1 -SshHost <host-or-ssh-alias> -SshUser <user>
  $env:PURE_SSH_HOST = "<host>"; irm https://raw.githubusercontent.com/ssyuand/pure/main/coo/windows/setup.ps1 | iex

.NOTES
  The SSH target is never hard-coded: -SshHost / -SshUser, else $env:PURE_SSH_HOST / $env:PURE_SSH_USER,
  else an interactive prompt. The setup aborts before installing anything if no valid host is given.
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1 -FullDecorations
#>
[CmdletBinding()]
param(
    [string]$SshHost = $env:PURE_SSH_HOST,
    [string]$SshUser = $env:PURE_SSH_USER,
    [switch]$FullDecorations,
    [switch]$SkipAlacritty,
    [switch]$SkipFont,
    [switch]$SkipAltSnap,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$rawBase = "https://raw.githubusercontent.com/ssyuand/pure/main/coo/windows"
$headers = @{ "User-Agent" = "pure-windows-setup" }
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Test-WingetAvailable {
    $cmd = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $cmd) { return $false }
    try {
        $null = & $cmd.Source --version 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-AlacrittyExe {
    $cmd = Get-Command alacritty -ErrorAction SilentlyContinue
    if ($cmd -and (Test-Path -LiteralPath $cmd.Source)) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:ProgramFiles "Alacritty\alacritty.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Alacritty\alacritty.exe")
    )
    foreach ($p in $candidates) {
        if ($p -and (Test-Path -LiteralPath $p)) {
            return $p
        }
    }
    return $null
}

function Test-CascadiaMonoInstalled {
    $regPaths = @(
        "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts",
        "HKCU:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    )
    foreach ($rp in $regPaths) {
        if (Test-Path -LiteralPath $rp) {
            $props = (Get-ItemProperty -LiteralPath $rp -ErrorAction SilentlyContinue).PSObject.Properties
            foreach ($pr in $props) {
                if ($pr.Name -match "Cascadia\s*Mono") {
                    return $true
                }
            }
        }
    }
    $fontDirs = @(
        (Join-Path $env:WINDIR "Fonts"),
        (Join-Path $env:LOCALAPPDATA "Microsoft\Windows\Fonts")
    )
    foreach ($fd in $fontDirs) {
        if ($fd -and (Test-Path -LiteralPath $fd)) {
            $hits = Get-ChildItem -LiteralPath $fd -Filter "CascadiaMono*.ttf" -ErrorAction SilentlyContinue
            if ($hits) { return $true }
        }
    }
    return $false
}

function Add-UserPathEntry {
    param([string]$DirPath)
    $curUserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($curUserPath) {
        $parts = $curUserPath.Split(";") | Where-Object { $_ -ne "" }
    }
    $exists = $false
    foreach ($item in $parts) {
        if ($item.TrimEnd("\") -ieq $DirPath.TrimEnd("\")) {
            $exists = $true
            break
        }
    }
    if (-not $exists) {
        $newPath = if ($curUserPath) { ($curUserPath.TrimEnd(";") + ";" + $DirPath) } else { $DirPath }
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        if (-not ($env:Path -like "*$DirPath*")) {
            $env:Path = $env:Path.TrimEnd(";") + ";" + $DirPath
        }
    }
}

function Resolve-SshTarget {
    param([string]$HostName, [string]$UserName)
    $h = if ($HostName) { $HostName.Trim() } else { "" }
    $u = if ($UserName) { $UserName.Trim() } else { "" }
    if (-not $h) { throw "[pure] No SSH host given. Pass -SshHost <host> or set `$env:PURE_SSH_HOST." }
    $target = if ($u -and ($h -notmatch '@')) { "$u@$h" } else { $h }
    if ($target -notmatch '^[A-Za-z0-9_\[][A-Za-z0-9._:@\-\[\]]*$') { throw "[pure] Invalid SSH target: '$target'" }
    return $target
}

function Set-SshTargetInToml {
    param([string]$TomlText, [string]$Target)
    $out = [regex]::Replace($TomlText, '(?m)^(\s*)"SSH_HOST_PLACEHOLDER",(\r?)$', ('$1"' + $Target + '",$2'), 1)
    $out = [regex]::Replace($out, '(?m)^title\s*=\s*"Alacritty - SSH_HOST_PLACEHOLDER"(\r?)$', ('title = "Alacritty - ' + $Target + '"$1'), 1)
    if ($out -match 'SSH_HOST_PLACEHOLDER') { throw "[pure] alacritty.toml template placeholder was not fully replaced" }
    return $out
}

# Resolve the SSH target up front so the run never stalls halfway through installs.
if (-not $SshHost -or -not $SshHost.Trim()) {
    try { $SshHost = Read-Host "[pure] SSH target for Alacritty (host, IP, or ssh alias; user@host allowed)" } catch { $SshHost = "" }
}
$sshTarget = Resolve-SshTarget -HostName $SshHost -UserName $SshUser

$hasWinget = Test-WingetAvailable
Write-Host "[pure] Windows 11 setup starting (winget available: $hasWinget)"

# ---------------------------------------------------------------------------
# (a) Install Alacritty
# ---------------------------------------------------------------------------
$alacrittyExe = Find-AlacrittyExe
if (-not $SkipAlacritty) {
    if (-not $alacrittyExe -or $Force) {
        $installedViaWinget = $false
        if ($hasWinget -and -not $alacrittyExe) {
            Write-Host "[pure] Installing Alacritty via winget..."
            try {
                & winget install --id Alacritty.Alacritty --exact --silent --accept-package-agreements --accept-source-agreements
                if ($LASTEXITCODE -eq 0) {
                    $alacrittyExe = Find-AlacrittyExe
                    if ($alacrittyExe) { $installedViaWinget = $true }
                }
            } catch {
                Write-Host "[pure] winget Alacritty install failed, falling back to official GitHub portable exe..."
            }
        }
        if (-not $installedViaWinget) {
            $portableDir = Join-Path $env:LOCALAPPDATA "Programs\Alacritty"
            $portableExe = Join-Path $portableDir "alacritty.exe"
            Write-Host "[pure] Fetching latest alacritty/alacritty portable exe from GitHub..."
            $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/alacritty/alacritty/releases/latest" -Headers $headers
            $asset = $rel.assets | Where-Object { $_.name -match 'portable\.exe$' } | Select-Object -First 1
            if (-not $asset) {
                throw "No official portable exe (*portable.exe) found in alacritty/alacritty latest release."
            }
            New-Item -ItemType Directory -Path $portableDir -Force | Out-Null
            Write-Host "[pure] Downloading $($asset.name) ($($rel.tag_name))..."
            Invoke-WebRequest -Uri $asset.browser_download_url -Headers $headers -UseBasicParsing -OutFile $portableExe
            Add-UserPathEntry -DirPath $portableDir

            $smLnk = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Alacritty.lnk"
            $wsh = New-Object -ComObject WScript.Shell
            $sc = $wsh.CreateShortcut($smLnk)
            $sc.TargetPath = $portableExe
            $sc.WorkingDirectory = $env:USERPROFILE
            $sc.Description = "Alacritty Terminal"
            $sc.Save()

            $alacrittyExe = $portableExe
        }
        Write-Host "[pure] Alacritty ready: $alacrittyExe"
    } else {
        Write-Host "[pure] Alacritty already installed: $alacrittyExe"
    }
} else {
    Write-Host "[pure] Skipping Alacritty install (-SkipAlacritty)"
}

# ---------------------------------------------------------------------------
# (b) Install Cascadia Mono font
# ---------------------------------------------------------------------------
if (-not $SkipFont) {
    if (-not (Test-CascadiaMonoInstalled) -or $Force) {
        $fontInstalled = $false
        if ($hasWinget -and -not (Test-CascadiaMonoInstalled)) {
            Write-Host "[pure] Installing Microsoft.CascadiaCode via winget..."
            try {
                & winget install --id Microsoft.CascadiaCode --exact --silent --accept-package-agreements --accept-source-agreements
                if ($LASTEXITCODE -eq 0 -and (Test-CascadiaMonoInstalled)) {
                    $fontInstalled = $true
                }
            } catch {
                Write-Host "[pure] winget font install failed, falling back to GitHub microsoft/cascadia-code..."
            }
        }
        if (-not $fontInstalled) {
            Write-Host "[pure] Fetching latest microsoft/cascadia-code release from GitHub..."
            $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/microsoft/cascadia-code/releases/latest" -Headers $headers
            $asset = $rel.assets | Where-Object { $_.name -match '^CascadiaCode-.*\.zip$' } | Select-Object -First 1
            if (-not $asset) {
                throw "No official zip found in microsoft/cascadia-code latest release."
            }
            $tmpZip = Join-Path $env:TEMP $asset.name
            $tmpDir = Join-Path $env:TEMP ("pure-cascadia-" + [guid]::NewGuid().ToString("N"))
            try {
                Write-Host "[pure] Downloading $($asset.name) ($($rel.tag_name))..."
                Invoke-WebRequest -Uri $asset.browser_download_url -Headers $headers -UseBasicParsing -OutFile $tmpZip
                Expand-Archive -LiteralPath $tmpZip -DestinationPath $tmpDir -Force

                $userFontDir = Join-Path $env:LOCALAPPDATA "Microsoft\Windows\Fonts"
                New-Item -ItemType Directory -Path $userFontDir -Force | Out-Null
                $regFontKey = "HKCU:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
                if (-not (Test-Path -LiteralPath $regFontKey)) {
                    New-Item -Path $regFontKey -Force | Out-Null
                }

                $ttfs = Get-ChildItem -LiteralPath $tmpDir -Recurse -Filter "CascadiaMono*.ttf" -File |
                    Where-Object { $_.FullName -match '\\ttf\\' -and $_.Name -notmatch 'PL|NF' }
                if (-not $ttfs) {
                    $ttfs = Get-ChildItem -LiteralPath $tmpDir -Recurse -Filter "CascadiaMono*.ttf" -File
                }
                $count = 0
                foreach ($f in $ttfs) {
                    $destFont = Join-Path $userFontDir $f.Name
                    Copy-Item -LiteralPath $f.FullName -Destination $destFont -Force
                    $regName = ([IO.Path]::GetFileNameWithoutExtension($f.Name) + " (TrueType)")
                    New-ItemProperty -Path $regFontKey -Name $regName -Value $destFont -PropertyType String -Force | Out-Null
                    $count++
                }
                Write-Host "[pure] Installed $count Cascadia Mono font file(s) to $userFontDir"
            } finally {
                Remove-Item -LiteralPath $tmpZip -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    } else {
        Write-Host "[pure] Cascadia Mono font already installed."
    }
} else {
    Write-Host "[pure] Skipping font install (-SkipFont)"
}

# ---------------------------------------------------------------------------
# (c) Deploy %APPDATA%\alacritty\alacritty.toml
# ---------------------------------------------------------------------------
$localToml = if ($PSScriptRoot) { Join-Path $PSScriptRoot "alacritty.toml" } else { "" }
$tomlText = $null
if ($localToml -and (Test-Path -LiteralPath $localToml)) {
    Write-Host "[pure] Loading local alacritty.toml: $localToml"
    $tomlText = [IO.File]::ReadAllText($localToml, $utf8NoBom)
} else {
    $tmpToml = Join-Path $env:TEMP ("pure-alacritty-" + [guid]::NewGuid().ToString("N") + ".toml")
    try {
        Write-Host "[pure] Downloading alacritty.toml from GitHub..."
        Invoke-WebRequest -Uri "$rawBase/alacritty.toml" -Headers $headers -UseBasicParsing -OutFile $tmpToml
        $tomlText = [IO.File]::ReadAllText($tmpToml, $utf8NoBom)
    } finally {
        Remove-Item -LiteralPath $tmpToml -Force -ErrorAction SilentlyContinue
    }
}
if ($tomlText.Length -gt 0 -and [int]$tomlText[0] -eq 0xFEFF) {
    $tomlText = $tomlText.Substring(1)
}

# Apply SSH target (resolved at startup)
$tomlText = Set-SshTargetInToml -TomlText $tomlText -Target $sshTarget

# Apply decorations option
if ($FullDecorations) {
    $tomlText = [regex]::Replace($tomlText, '(?m)^decorations\s*=\s*"None"(\r?)$', 'decorations = "Full"$1', 1)
}

# Auto-fix Ctrl+Shift+P alacritty.exe path if installed outside Program Files
if ($alacrittyExe -and ($alacrittyExe -ine "C:\Program Files\Alacritty\alacritty.exe")) {
    $escapedExe = $alacrittyExe.Replace("\", "\\")
    $tomlText = $tomlText.Replace("C:\\Program Files\\Alacritty\\alacritty.exe", $escapedExe)
}

$alacDir = Join-Path $env:APPDATA "alacritty"
$alacCfg = Join-Path $alacDir "alacritty.toml"
New-Item -ItemType Directory -Path $alacDir -Force | Out-Null

# Compile zero-window Win32 IME helper (ime-en.exe) so Alt+S works seamlessly under Chinese Bopomofo IME
$imeExe = Join-Path $alacDir "ime-en.exe"
$cscExe = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$imeReady = $false
if (Test-Path -LiteralPath $cscExe) {
    $localImeCs = if ($PSScriptRoot) { Join-Path $PSScriptRoot "ime-en.cs" } else { "" }
    $tmpImeCs = $null
    try {
        if ($localImeCs -and (Test-Path -LiteralPath $localImeCs)) {
            $csPath = $localImeCs
        } else {
            $tmpImeCs = Join-Path $env:TEMP ("pure-ime-en-" + [guid]::NewGuid().ToString("N") + ".cs")
            Invoke-WebRequest -Uri "$rawBase/ime-en.cs" -Headers $headers -UseBasicParsing -OutFile $tmpImeCs
            $csPath = $tmpImeCs
        }
        & $cscExe /target:winexe /optimize+ /nologo "/out:$imeExe" "$csPath" | Out-Null
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $imeExe)) {
            $imeReady = $true
            Write-Host "[pure] Built IME helper: $imeExe"
        }
    } catch {
        Write-Host "[pure] Warning: failed to build ime-en.exe: $_"
    } finally {
        if ($tmpImeCs) { Remove-Item -LiteralPath $tmpImeCs -Force -ErrorAction SilentlyContinue }
    }
}
if ($imeReady) {
    $escapedIme = $imeExe.Replace("\", "\\")
    $tomlText = $tomlText.Replace("C:\\Users\\YOUR_USER\\AppData\\Roaming\\alacritty\\ime-en.exe", $escapedIme)
} else {
    $tomlText = [regex]::Replace($tomlText, '(?m)^[ \t]*\{[^\r\n]*ime-en\.exe[^\r\n]*\r?\n', '')
}

$needWriteCfg = $true
if (Test-Path -LiteralPath $alacCfg) {
    $existingCfg = [IO.File]::ReadAllText($alacCfg, $utf8NoBom)
    if ($existingCfg -ceq $tomlText -and -not $Force) {
        $needWriteCfg = $false
        Write-Host "[pure] alacritty.toml already up to date: $alacCfg"
    } else {
        $ts = Get-Date -Format "yyyyMMdd-HHmmss"
        $bakPath = "$alacCfg.bak-$ts"
        [IO.File]::Copy($alacCfg, $bakPath, $false)
        Write-Host "[pure] Backed up existing alacritty.toml -> $bakPath"
    }
}
if ($needWriteCfg) {
    [IO.File]::WriteAllText($alacCfg, $tomlText, $utf8NoBom)
    Write-Host "[pure] Deployed alacritty.toml -> $alacCfg (SSH target: $sshTarget)"
}

# ---------------------------------------------------------------------------
# (d) Install and configure AltSnap (Win-key mode + AutoFocus=1 + Killkeys)
# ---------------------------------------------------------------------------
if (-not $SkipAltSnap) {
    $localAltSnap = if ($PSScriptRoot) { Join-Path $PSScriptRoot "install-altsnap.ps1" } else { "" }
    if ($localAltSnap -and (Test-Path -LiteralPath $localAltSnap)) {
        & $localAltSnap -Force:$Force
    } else {
        $tmpAltScript = Join-Path $env:TEMP ("pure-install-altsnap-" + [guid]::NewGuid().ToString("N") + ".ps1")
        try {
            Write-Host "[pure] Downloading install-altsnap.ps1 from GitHub..."
            Invoke-WebRequest -Uri "$rawBase/install-altsnap.ps1" -Headers $headers -UseBasicParsing -OutFile $tmpAltScript
            & $tmpAltScript -Force:$Force
        } finally {
            Remove-Item -LiteralPath $tmpAltScript -Force -ErrorAction SilentlyContinue
        }
    }
} else {
    Write-Host "[pure] Skipping AltSnap install (-SkipAltSnap)"
}

# ---------------------------------------------------------------------------
# (e) Check OpenSSH Client & print summary
# ---------------------------------------------------------------------------
$sshExe = Get-Command ssh.exe -ErrorAction SilentlyContinue
$defaultSshExe = Join-Path $env:WINDIR "System32\OpenSSH\ssh.exe"
$sshStatus = if ($sshExe) { $sshExe.Source } elseif (Test-Path -LiteralPath $defaultSshExe) { $defaultSshExe } else { "MISSING (enable Windows Optional Feature: OpenSSH Client)" }
$decMode = if ($FullDecorations) { "Full" } else { "None (borderless)" }

Write-Host ""
Write-Host "================ [pure] Windows 11 Setup Complete ================"
Write-Host "  Alacritty   : $(if ($alacrittyExe) { $alacrittyExe } else { 'skipped/not found' })"
Write-Host "  Config      : $alacCfg ($decMode)"
Write-Host "  SSH Target  : $sshTarget"
Write-Host "  OpenSSH     : $sshStatus"
Write-Host "  Keybindings :"
Write-Host "    Win + Left Drag   : Move borderless window (AltSnap)"
Write-Host "    Win + Right Drag  : Resize borderless window (AltSnap)"
Write-Host "    Win + Arrow       : Snap window"
Write-Host "    Ctrl+Shift+P      : Open local PowerShell window"
Write-Host "    Ctrl+Shift+N      : Open new Alacritty window"
Write-Host "    F11               : Toggle fullscreen"
Write-Host "    Note: Ctrl+Shift+Space (Vi Mode) is disabled to protect Chinese IME."
Write-Host "=================================================================="
return
