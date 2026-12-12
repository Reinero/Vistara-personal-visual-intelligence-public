param([switch]$Install)

$ErrorActionPreference = 'Stop'
$client = $PSScriptRoot
$service = (Resolve-Path (Join-Path $client '../../services/webui')).Path
$output = Join-Path $client 'public'
$published = Join-Path $service 'public'
$previous = Join-Path $service '.public-before-build'
# One build also owns the two upstream-generated modules under js/.
$lock = [IO.File]::Open((Join-Path $client '.build.lock'), 'OpenOrCreate', 'ReadWrite', 'None')

function Remove-BuildDirectory($parent, $name) {
    $path = Join-Path $parent $name
    if (Test-Path -LiteralPath $path) {
        $item = Get-Item -LiteralPath $path -Force
        if (!$item.PSIsContainer -or $item.Parent.FullName -ne $parent -or
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected build directory: $path"
        }
        Remove-Item -LiteralPath $item.FullName -Recurse -Force
    }
}

Push-Location -LiteralPath $client
$oldBuildInfo = $env:BUILD_INFO
try {
    if (Test-Path -LiteralPath $previous) {
        if (Test-Path -LiteralPath $published) { Remove-BuildDirectory $service '.public-before-build' }
        else { [IO.Directory]::Move($previous, $published) }
    }
    if ($Install -or !(Test-Path -LiteralPath 'node_modules')) {
        & npm.cmd ci --ignore-scripts --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw 'npm ci failed' }
    }
    Remove-BuildDirectory $client 'public'
    $env:BUILD_INFO = '2c4686b81c0787aa5bb6666e4fd3886a89af8705 + Vistara-pvi'
    & node build.js
    if ($LASTEXITCODE -ne 0) { throw 'Client build failed' }
    foreach ($file in 'js/app.min.js','js/vendor.min.js','css/app.min.css','css/vendor.min.css','index.htm','manifest.json','LICENSE.md','img/vistara.svg') {
        if ((Get-Item -LiteralPath (Join-Path $output $file)).Length -eq 0) { throw "Empty build output: $file" }
    }
    foreach ($bundle in 'js/app.min.js','js/vendor.min.js') {
        & node --check (Join-Path $output $bundle)
        if ($LASTEXITCODE -ne 0) { throw "Invalid JavaScript: $bundle" }
    }
    if (Test-Path -LiteralPath $published) { [IO.Directory]::Move($published, $previous) }
    try { [IO.Directory]::Move($output, $published) }
    catch {
        if (Test-Path -LiteralPath $previous) { [IO.Directory]::Move($previous, $published) }
        throw
    }
    Remove-BuildDirectory $service '.public-before-build'
    Write-Output $published
} finally {
    $env:BUILD_INFO = $oldBuildInfo
    Pop-Location
    $lock.Dispose()
}
