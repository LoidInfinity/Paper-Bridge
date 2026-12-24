<#
Fetch and verify the pinned Syncthing portable release for Windows x64.
Use -Offline to verify or extract an existing ZIP without downloading.
No EXE is run. This script neither creates a profile nor starts a service.
#>
[CmdletBinding()]
param([switch]$Offline)

$ErrorActionPreference = 'Stop'
$version = 'v2.2.0'
$name = "syncthing-windows-amd64-$version"
$url = "https://github.com/syncthing/syncthing/releases/download/$version/$name.zip"
$archiveHash = 'b1d231de3656f3f0160f0cac88c6652da8e568827971a7b418b2c07de3184315'
$binaryHash = 'e844a794eb7698dd2b9e315117cb3bdf90f79bdd8126badb77d6dd0e1a047ce8'
$Root = Split-Path -Parent $PSScriptRoot
$vendor = Join-Path $Root 'vendor'
$archive = Join-Path $vendor "$name.zip"
$folder = Join-Path $vendor $name
$binary = Join-Path $folder 'syncthing.exe'

function Assert-PaperBridgePath([string]$Path, [bool]$Directory, [string]$Hash) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -ne $Directory -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected file type or link. No overwrite allowed: $Path"
    }
    if ($Hash -and ((Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Hash)) {
        throw "SHA-256 mismatch. Existing files will not be overwritten: $Path"
    }
}

if (-not (Test-Path -LiteralPath $vendor)) {
    New-Item -Path $vendor -ItemType Directory | Out-Null
}
Assert-PaperBridgePath $vendor $true ''
if (Test-Path -LiteralPath $folder) {
    Assert-PaperBridgePath $folder $true ''
    Assert-PaperBridgePath $binary $false $binaryHash
}
if (-not (Test-Path -LiteralPath $archive)) {
    if ($Offline) { throw "Missing verified archive. Put $name.zip in vendor/ and retry." }
    $staging = Join-Path $vendor ([IO.Path]::GetRandomFileName() + '.part')
    Invoke-WebRequest -Uri $url -OutFile $staging -UseBasicParsing -TimeoutSec 180
    Assert-PaperBridgePath $staging $false $archiveHash
    [IO.File]::Move($staging, $archive)
}
Assert-PaperBridgePath $archive $false $archiveHash
if (-not (Test-Path -LiteralPath $folder)) {
    Expand-Archive -LiteralPath $archive -DestinationPath $vendor
}
Assert-PaperBridgePath $folder $true ''
Assert-PaperBridgePath $binary $false $binaryHash
Write-Output "Verified Syncthing $version ZIP and Windows x64 executable."
