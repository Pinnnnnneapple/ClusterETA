# Build ClusterETA for Windows x64

Use Windows x64, Python 3.12 x64 and PowerShell 7.3 or newer. Install Inno Setup
6.3 or newer in its default location, or put `ISCC.exe` on `PATH`. From the
repository root, with the Windows client source available, run:

```powershell
python -m pip install -r packaging/windows/requirements.txt
pwsh -NoProfile -File packaging/windows/build.ps1
```

The build needs access to the runtime-license sources listed in `build.ps1`.
The finished app includes its own Python and Qt runtimes; users do not need
Python installed. Both packages include third-party notices and license texts.

In a disposable Windows account (the installer test writes a temporary autorun
entry and installs a Start Menu shortcut), verify both packages:

```powershell
pwsh -NoProfile -File packaging/windows/smoke.ps1
```

Output in `.build/windows/artifacts/`:

- `ClusterETA-windows-x64-portable.zip`: extract, then open `ClusterETA.exe`.
- `ClusterETA-windows-x64-setup.exe`: per-user installer; no admin required.
- `SHA256SUMS.txt`: SHA-256 checksums for both downloads.

Uninstall deletes the app's `ClusterETA` autorun value for the current user,
not configuration, snapshots, or other user data. The workflow stores the
three files in a private Actions artifact named `ClusterETA-windows-x64`. It
does not publish a release or sign the executables.
