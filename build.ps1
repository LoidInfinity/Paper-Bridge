$ErrorActionPreference = 'Stop'
$previousCache = $env:PYINSTALLER_CONFIG_DIR
Push-Location -LiteralPath $PSScriptRoot
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot 'build\cache'
    python -c "import sys,sysconfig; sys.exit(sysconfig.get_platform() != 'win-amd64')"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required' }
    $options = @(
        '--onefile', '--windowed', '--name', 'PaperBridge',
        '--distpath', 'release', '--workpath', 'build', '--specpath', 'build',
        '--noconfirm', '--noupx', '--log-level', 'WARN',
        '--collect-all', 'pypdfium2_raw', '--collect-all', 'pypdfium2',
        '--copy-metadata', 'pypdfium2'
    )
    foreach ($module in @('numpy','PIL','lxml','cryptography','matplotlib','scipy','pandas','IPython','pytest','cv2','chardet','OpenSSL')) {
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
