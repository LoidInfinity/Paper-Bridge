$ErrorActionPreference = 'Stop'
$previousCache = $env:PYINSTALLER_CONFIG_DIR
Push-Location -LiteralPath $PSScriptRoot
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot 'build-link\cache'
    python -c "import sys,sysconfig; sys.exit(sysconfig.get_platform() != 'win-amd64')"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required' }
    & (Join-Path $PSScriptRoot 'fetch-sync.ps1') -Offline
    $options = @(
        '--onefile', '--windowed', '--name', 'PaperBridge-Link',
        '--distpath', 'release', '--workpath', 'build-link', '--specpath', 'build-link',
        '--noconfirm', '--noupx', '--log-level', 'WARN',
        '--collect-all', 'pypdfium2_raw', '--collect-all', 'pypdfium2',
        '--copy-metadata', 'pypdfium2', '--copy-metadata', 'cryptography',
        '--hidden-import', '_cffi_backend', '--hidden-import', 'link_cli',
        '--hidden-import', 'screening'
    )
    foreach ($module in @('numpy','PIL','lxml','matplotlib','scipy','pandas','IPython','pytest','cv2','chardet','OpenSSL')) {
        $options += @('--exclude-module', $module)
    }
    python -m PyInstaller @options link_desktop.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }
    Get-Item -LiteralPath '.\release\PaperBridge-Link.exe'
}
finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    Pop-Location
}
