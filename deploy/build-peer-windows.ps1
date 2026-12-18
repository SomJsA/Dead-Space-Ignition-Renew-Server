param(
    [Parameter(Mandatory = $true)] [string] $Python,
    [Parameter(Mandatory = $true)] [string] $Output
)

$ErrorActionPreference = 'Stop'
$pythonExecutable = (Get-Item -LiteralPath $Python).FullName
$sourceRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = [IO.Path]::GetFullPath($Output)
$staged = New-Item -ItemType Directory -Path (Join-Path $buildRoot 'peer-source') -Force
$inputs = @('peer_client.py', 'lan_room.py', 'openssl-peer.cnf', 'hleig_private') |
    ForEach-Object { Join-Path $sourceRoot $_ }
Copy-Item -LiteralPath $inputs -Destination $staged.FullName -Recurse -Force
$buildArgs = @('-m', 'PyInstaller', '--noconfirm', '--onedir', '--name', 'HLEIG-Peer',
    '--distpath', (Join-Path $buildRoot 'dist'), '--workpath', (Join-Path $buildRoot 'work'),
    '--specpath', $buildRoot, '--add-data', ('{0}:.' -f (Join-Path $staged.FullName 'openssl-peer.cnf')), 'peer_client.py')

Push-Location -LiteralPath $staged.FullName
try {
    & $pythonExecutable @buildArgs
    if ($LASTEXITCODE -ne 0) { throw "Peer runtime packaging failed with code $LASTEXITCODE" }
} finally {
    Pop-Location
}
