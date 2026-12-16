[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

function Invoke-CheckedProcess {
    param(
        [string]$Executable,
        [string[]]$Arguments,
        [int]$TimeoutSeconds
    )

    $process = Start-Process -FilePath $Executable -WorkingDirectory $env:TEMP `
        -ArgumentList $Arguments -PassThru
    try {
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            $process.Kill($true)
            throw "$(Split-Path $Executable -Leaf) timed out after $TimeoutSeconds seconds."
        }
        if ($process.ExitCode -ne 0) {
            throw "$(Split-Path $Executable -Leaf) exited with code $($process.ExitCode)."
        }
    } finally {
        $process.Dispose()
    }
}

function Get-Uninstaller {
    param([string]$Directory)
    $matches = @(Get-ChildItem -LiteralPath $Directory -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^unins[0-9]{3}\.exe$' })
    if ($matches.Count -ne 1) {
        Write-Output "Install directory entries:"
        Get-ChildItem -LiteralPath $Directory -Force -ErrorAction SilentlyContinue | ForEach-Object { Write-Output $_.Name }
        throw "Expected one Inno uninstaller in $Directory; found $($matches.Count)."
    }
    return $matches[0].FullName
}

function Test-Bundle {
    param([string]$Directory)

    $files = @('ClusterETA.exe', '_internal/python312.dll', '_internal/probe.py', '_internal/sources.py',
        'licenses/ClusterETA-MIT.txt', 'licenses/THIRD-PARTY-NOTICES.txt', 'licenses/CPython-LICENSE.txt',
        'licenses/PyInstaller-LICENSE.txt', 'licenses/psutil-LICENSE-0.txt',
        'licenses/pywin32-LICENSE-0.txt', 'licenses/pywin32-LICENSE-1.txt',
        'licenses/pywin32-LICENSE-2.txt', 'licenses/pywin32-LICENSE-3.txt', 'licenses/lgpl-3.0.txt', 'licenses/gpl-3.0.txt')
    foreach ($file in $files) {
        if (-not (Test-Path -LiteralPath (Join-Path $Directory $file) -PathType Leaf)) {
            throw "Bundled file not found: $file"
        }
    }
    $log = Join-Path $root "smoke-$([guid]::NewGuid().ToString('N')).log"
    $previousLog = $env:CLUSTERETA_SMOKE_LOG
    try {
        $env:CLUSTERETA_SMOKE_LOG = $log
        Invoke-CheckedProcess -Executable (Join-Path $Directory 'ClusterETA.exe') `
            -Arguments '--smoke-test' -TimeoutSeconds 45
    } catch {
        if (Test-Path -LiteralPath $log -PathType Leaf) {
            Write-Host (Get-Content -LiteralPath $log -Raw -Encoding utf8)
        }
        throw
    } finally {
        $env:CLUSTERETA_SMOKE_LOG = $previousLog
    }
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$artifacts = Join-Path $repo '.build/windows/artifacts'
$root = Join-Path $env:TEMP "ClusterETA 测试 $([guid]::NewGuid().ToString('N'))"
$extracted = Join-Path $root 'Portable 应用'
$installed = Join-Path $root 'Installed 应用'
$installedSecond = Join-Path $root 'Installed second 应用'
$data = Join-Path $root 'User 数据'
$sentinel = Join-Path $data 'keep.txt'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$value = 'ClusterETA'
$seeded = $false

if ($null -ne (Get-ItemProperty -LiteralPath $runKey -Name $value -ErrorAction SilentlyContinue)) {
    throw 'Run the installer smoke test in an account without an existing ClusterETA autorun entry.'
}

$env:QT_QPA_PLATFORM = 'offscreen'
$env:HPC_DATA = $data
$env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
Remove-Item -Path Env:PYTHONHOME, Env:PYTHONPATH, Env:QT_PLUGIN_PATH, Env:QT_QPA_PLATFORM_PLUGIN_PATH `
    -ErrorAction SilentlyContinue

try {
    New-Item -ItemType Directory -Path $data | Out-Null
    Set-Content -LiteralPath $sentinel -Value 'preserve user data'

    Expand-Archive -LiteralPath (Join-Path $artifacts 'ClusterETA-windows-x64-portable.zip') `
        -DestinationPath $extracted
    Test-Bundle -Directory (Join-Path $extracted 'ClusterETA')

    $silent = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
    Write-Output 'Stage: first installation'
    Invoke-CheckedProcess -Executable (Join-Path $artifacts 'ClusterETA-windows-x64-setup.exe') `
        -Arguments ($silent + '/SP-' + "/DIR=`"$installed`"") -TimeoutSeconds 120
    Test-Bundle -Directory $installed
    $uninstaller = Get-Uninstaller $installed

    if (-not (Test-Path -LiteralPath $runKey)) {
        New-Item -Path $runKey -Force | Out-Null
    }
    New-ItemProperty -LiteralPath $runKey -Name $value -PropertyType String `
        -Value ('"{0}" --background' -f (Join-Path $installed 'ClusterETA.exe')) | Out-Null
    $seeded = $true
    Write-Output 'Stage: first uninstall'
    Invoke-CheckedProcess -Executable $uninstaller -Arguments $silent -TimeoutSeconds 120

    if (Test-Path -LiteralPath (Join-Path $installed 'ClusterETA.exe')) {
        throw 'Uninstall did not remove ClusterETA.exe.'
    }
    if ($null -ne (Get-ItemProperty -LiteralPath $runKey -Name $value -ErrorAction SilentlyContinue)) {
        throw 'Uninstall did not remove the ClusterETA autorun entry.'
    }
    if ((Get-Content -LiteralPath $sentinel -Raw).Trim() -ne 'preserve user data') {
        throw 'Uninstall did not preserve the user data sentinel.'
    }
    Write-Output 'Stage: second installation'
    Invoke-CheckedProcess -Executable (Join-Path $artifacts 'ClusterETA-windows-x64-setup.exe') `
        -Arguments ($silent + '/SP-' + "/DIR=`"$installedSecond`"") -TimeoutSeconds 120
    Test-Bundle -Directory $installedSecond
    $uninstaller = Get-Uninstaller $installedSecond
    $portableCommand = '"{0}" --background' -f (Join-Path $extracted 'ClusterETA/ClusterETA.exe')
    New-ItemProperty -LiteralPath $runKey -Name $value -PropertyType String -Value $portableCommand | Out-Null
    Write-Output 'Stage: second uninstall'
    Invoke-CheckedProcess -Executable $uninstaller -Arguments $silent -TimeoutSeconds 120
    if (Test-Path -LiteralPath (Join-Path $installedSecond 'ClusterETA.exe')) {
        throw 'Second uninstall did not remove ClusterETA.exe.'
    }
    if ((Get-Content -LiteralPath $sentinel -Raw).Trim() -ne 'preserve user data') {
        throw 'Second uninstall did not preserve the user data sentinel.'
    }
    if ((Get-ItemProperty -LiteralPath $runKey -Name $value -ErrorAction SilentlyContinue).$value -cne $portableCommand) {
        throw 'Uninstall did not preserve the portable autorun entry.'
    }
    Write-Output 'Portable and installed smoke tests passed; uninstall preserved user data and portable autorun.'
} finally {
    if ($seeded) {
        Remove-ItemProperty -LiteralPath $runKey -Name $value -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force
    }
}
