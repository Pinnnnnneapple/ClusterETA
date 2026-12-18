[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$build = Join-Path $repo '.build/windows'
$artifacts = Join-Path $build 'artifacts'
$dist = Join-Path $build 'dist'
$bundle = Join-Path $dist 'ClusterETA'
$icon = Join-Path $repo 'assets/ClusterETA.ico'
$version = '0.7.1'

$compiler = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue
if ($compiler) {
    $iscc = $compiler.Source
} else {
    $iscc = Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6/ISCC.exe'
    if (-not (Test-Path -LiteralPath $iscc -PathType Leaf)) {
        throw 'Inno Setup 6.3 or newer was not found. Add ISCC.exe to PATH.'
    }
}

New-Item -ItemType Directory -Path $artifacts -Force | Out-Null
Push-Location $repo
try {
    python -B -c 'import sys, sysconfig; assert sys.version_info[:2] == (3, 12) and sysconfig.get_platform() == "win-amd64", "Windows x64 Python 3.12 is required"'
    python -B -m PyInstaller --noconfirm --clean --onedir --windowed --name ClusterETA `
        --distpath $dist --workpath (Join-Path $build 'work') --specpath $build `
        --icon $icon --add-data "${icon}:assets" `
        --hidden-import win32timezone --hidden-import win32cred --hidden-import alerts `
        --add-data "$(Join-Path $repo 'probe.py'):." --add-data "$(Join-Path $repo 'sources.py'):." windows_app.py

    $licenses = Join-Path $bundle 'licenses'
    New-Item -ItemType Directory -Path $licenses -Force | Out-Null
    Copy-Item -LiteralPath 'LICENSE' -Destination (Join-Path $licenses 'ClusterETA-MIT.txt')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'THIRD-PARTY-NOTICES.txt') -Destination $licenses

    $pythonLicense = Join-Path (python -B -c 'import sys; print(sys.base_prefix)') 'LICENSE.txt'
    $pythonLicenseOutput = Join-Path $licenses 'CPython-LICENSE.txt'
    if (Test-Path -LiteralPath $pythonLicense -PathType Leaf) {
        Copy-Item -LiteralPath $pythonLicense -Destination $pythonLicenseOutput
    } else {
        $pythonVersion = python -B -c 'import platform; print(platform.python_version())'
        Invoke-WebRequest -Uri "https://raw.githubusercontent.com/python/cpython/v$pythonVersion/LICENSE" `
            -OutFile $pythonLicenseOutput -TimeoutSec 30
    }

    $pyInstallerLicenses = @(python -B -c 'from importlib.metadata import distribution; dist = distribution("PyInstaller"); print(*[path.locate() for path in dist.files if path.name.lower() in ("copying.txt", "license", "license.txt")], sep="\n")')
    $pyInstallerLicense = $pyInstallerLicenses | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
    if (-not $pyInstallerLicense) {
        throw 'The PyInstaller distribution license was not found.'
    }
    Copy-Item -LiteralPath $pyInstallerLicense -Destination (Join-Path $licenses 'PyInstaller-LICENSE.txt')

    foreach ($package in @('psutil', 'pywin32')) {
        $paths = @(python -B -c "from importlib.metadata import distribution; d=distribution('$package'); print(*[p.locate() for p in d.files if p.name.lower() in ('license', 'license.txt', 'license.md')], sep='\n')")
        $sources = @($paths | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) })
        if ($sources.Count -eq 0) { throw "License not found for $package" }
        for ($i = 0; $i -lt $sources.Count; $i++) {
            Copy-Item -LiteralPath $sources[$i] -Destination (Join-Path $licenses "$package-LICENSE-$i.txt")
        }
    }

    foreach ($license in @('lgpl-3.0', 'gpl-3.0')) {
        Invoke-WebRequest -Uri "https://www.gnu.org/licenses/$license.txt" `
            -OutFile (Join-Path $licenses "$license.txt") -TimeoutSec 30
    }

    $portable = Join-Path $artifacts 'ClusterETA-windows-x64-portable.zip'
    $installer = Join-Path $artifacts 'ClusterETA-windows-x64-setup.exe'
    Compress-Archive -LiteralPath $bundle -DestinationPath $portable -Force
    & $iscc "/DAppVersion=$version" "/DBundleDir=$bundle" "/DArtifactsDir=$artifacts" "/DAppIcon=$icon" `
        (Join-Path $PSScriptRoot 'ClusterETA.iss')

    Get-FileHash -LiteralPath $portable, $installer -Algorithm SHA256 | ForEach-Object {
        '{0}  {1}' -f $_.Hash.ToLowerInvariant(), (Split-Path $_.Path -Leaf)
    } | Set-Content -LiteralPath (Join-Path $artifacts 'SHA256SUMS.txt') -Encoding ascii
} finally {
    Pop-Location
}
