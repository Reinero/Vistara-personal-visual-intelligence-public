param([Parameter(Mandatory = $true)][string]$Checkout)

$ErrorActionPreference = 'Stop'
$upstream = 'https://github.com/rr-/szurubooru.git'
$commit = '2c4686b81c0787aa5bb6666e4fd3886a89af8705'
$Checkout = [IO.Path]::GetFullPath($Checkout)
$patch = Join-Path $PSScriptRoot 'client.patch'

function Invoke-Checked($Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed with exit code $LASTEXITCODE" }
}

if (!(Test-Path -LiteralPath $Checkout)) {
    Invoke-Checked git @('init', $Checkout)
    Invoke-Checked git @('-C', $Checkout, 'fetch', '--depth=1', $upstream, $commit)
    Invoke-Checked git @('-C', $Checkout, 'checkout', '--detach', 'FETCH_HEAD')
}
if ((git -C $Checkout rev-parse HEAD) -ne $commit) {
    throw "Checkout must be pinned to $commit. Choose a new checkout directory."
}
& git -C $Checkout apply --reverse --check --quiet $patch 2>$null
if ($LASTEXITCODE -ne 0) {
    Invoke-Checked git @('-C', $Checkout, 'apply', '--check', $patch)
    Invoke-Checked git @('-C', $Checkout, 'apply', $patch)
}
$navPatch = Join-Path $PSScriptRoot 'project-navigation.patch'
& git -C $Checkout apply --reverse --check --quiet $navPatch 2>$null
if ($LASTEXITCODE -ne 0) {
    Invoke-Checked git @('-C',$Checkout,'apply','--check',$navPatch)
    Invoke-Checked git @('-C',$Checkout,'apply',$navPatch)
}
$client = Join-Path $Checkout 'client'
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_album_scope.js') -Destination (Join-Path $client 'js/pvi_album_scope.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_tag_home.js') -Destination (Join-Path $client 'js/pvi_tag_home.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people.js') -Destination (Join-Path $client 'js/pvi_people.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people_orbits.js') -Destination (Join-Path $client 'js/pvi_people_orbits.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people_import.js') -Destination (Join-Path $client 'js/pvi_people_import.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_workstation.js') -Destination (Join-Path $client 'js/pvi_workstation.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_browse.js') -Destination (Join-Path $client 'js/pvi_browse.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_library.js') -Destination (Join-Path $client 'js/pvi_library.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_home_search.js') -Destination (Join-Path $client 'js/pvi_home_search.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_fullscreen.js') -Destination (Join-Path $client 'js/pvi_fullscreen.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi-m1.styl') -Destination (Join-Path $client 'css/pvi-m1.styl')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi-library.styl') -Destination (Join-Path $client 'css/pvi-library.styl')
# Upstream logs a Browserify error without closing its output stream.
$builder = Join-Path $client 'build.js'
$buildSource = [IO.File]::ReadAllText($builder)
$logOnly = ".on('error', (e) => console.error(pe.render(e)))"
$failBuild = ".on('error', (e) => { console.error(pe.render(e)); process.exit(1); })"
if ($buildSource.Contains($logOnly)) {
    [IO.File]::WriteAllText($builder, $buildSource.Replace($logOnly, $failBuild), [Text.UTF8Encoding]::new($false))
} elseif (!$buildSource.Contains($failBuild)) {
    throw 'Unrecognized Browserify build script'
}
Push-Location -LiteralPath $client
try {
    $previous = $env:BUILD_INFO
    $env:BUILD_INFO = "$commit + PVI Desktop"
    Invoke-Checked npm.cmd @('ci', '--no-audit', '--no-fund')
    Invoke-Checked npm.cmd @('run', 'build')
    foreach ($bundle in @('public/js/app.min.js', 'public/js/vendor.min.js')) {
        if ((Get-Item -LiteralPath $bundle).Length -eq 0) { throw "Empty build output: $bundle" }
        Invoke-Checked node @('--check', $bundle)
    }
} finally {
    $env:BUILD_INFO = $previous
    Pop-Location
}
Copy-Item -LiteralPath (Join-Path $Checkout 'LICENSE.md') -Destination (Join-Path $client 'public/LICENSE.md')
$public = Join-Path $client 'public'
$entry = Join-Path $public 'index.htm'
$html = [IO.File]::ReadAllText($entry).Replace('<head>', '<head><script src="/session.js"></script>')
[IO.File]::WriteAllText($entry, $html, [Text.UTF8Encoding]::new($false))
$destination = Join-Path $PSScriptRoot '../../services/webui/public'
[IO.Directory]::CreateDirectory($destination) | Out-Null
foreach ($item in Get-ChildItem -LiteralPath $public) {
    Copy-Item -LiteralPath $item.FullName -Destination $destination -Force -Recurse
}
Write-Output ([IO.Path]::GetFullPath($destination))
