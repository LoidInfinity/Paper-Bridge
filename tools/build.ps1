$ErrorActionPreference = 'Stop'
$previousCache = $env:PYINSTALLER_CONFIG_DIR
$Root = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $Root
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $Root 'build\cache'
    python -c "import sys,sysconfig; sys.exit(sysconfig.get_platform() != 'win-amd64')"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required' }
    & (Join-Path $PSScriptRoot 'fetch-sync.ps1') -Offline
    $options = @(
        '--onefile', '--windowed', '--name', 'PaperBridge',
        '--distpath', 'release', '--workpath', 'build', '--specpath', 'build',
        '--noconfirm', '--noupx', '--log-level', 'WARN',
        '--collect-all', 'pypdfium2_raw', '--collect-all', 'pypdfium2',
        '--copy-metadata', 'pypdfium2', '--copy-metadata', 'cryptography',
        '--hidden-import', '_cffi_backend', '--hidden-import', 'bridge.cli',
        '--hidden-import', 'ui.link_desktop', '--hidden-import', 'acquisition.screening',
        '--add-data', (Join-Path $Root 'vendor/syncthing-windows-amd64-v2.2.0/syncthing.exe:sync')
    )
    foreach ($module in @('numpy','PIL','lxml','matplotlib','scipy','pandas','IPython','pytest','cv2','chardet','OpenSSL')) {
        $options += @('--exclude-module', $module)
    }
    python -m PyInstaller @options desktop.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }
    Get-Item -LiteralPath '.\release\PaperBridge.exe'
}
finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    Pop-Location
}
