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
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_detail_preview.js') -Destination (Join-Path $client 'js/pvi_detail_preview.js')
foreach ($psd in @('pvi_psd_preview.js','pvi_psd_inspector.js','pvi_psd_render.js')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $psd) -Destination (Join-Path $client "js/$psd")
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_album_scope.js') -Destination (Join-Path $client 'js/pvi_album_scope.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_tag_home.js') -Destination (Join-Path $client 'js/pvi_tag_home.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people.js') -Destination (Join-Path $client 'js/pvi_people.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people_newcomers.js') -Destination (Join-Path $client 'js/pvi_people_newcomers.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people_orbits.js') -Destination (Join-Path $client 'js/pvi_people_orbits.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_people_import.js') -Destination (Join-Path $client 'js/pvi_people_import.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_workstation.js') -Destination (Join-Path $client 'js/pvi_workstation.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_browse.js') -Destination (Join-Path $client 'js/pvi_browse.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_library.js') -Destination (Join-Path $client 'js/pvi_library.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_home_search.js') -Destination (Join-Path $client 'js/pvi_home_search.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_fullscreen.js') -Destination (Join-Path $client 'js/pvi_fullscreen.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi_file_delete.js') -Destination (Join-Path $client 'js/pvi_file_delete.js')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi-m1.styl') -Destination (Join-Path $client 'css/pvi-m1.styl')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'pvi-library.styl') -Destination (Join-Path $client 'css/pvi-library.styl')
foreach ($source in @('vistara_shell.js', 'vistara_logs.js', 'vistara_tag_workspace.js', 'vistara_mine.js', 'vistara_gallery_controls.js', 'vistara_detail.js')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $source) -Destination (Join-Path $client "js/$source")
}
foreach ($source in @('vistara.styl', 'vistara-palette.styl', 'vistara-workspaces.styl', 'vistara-detail.styl')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $source) -Destination (Join-Path $client "css/$source")
}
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
    $env:BUILD_INFO = "$commit + Vistara-pvi"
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
$html = [IO.File]::ReadAllText($entry).Replace('<html>', '<html lang="zh-CN">').Replace('<head>', '<head><script src="/session.js"></script>').Replace('<title>Loading...</title>', '<title>Vistara-pvi</title>').Replace('#24aadd', '#0b0c0f').Replace('type="image/png" href="img/favicon.png"', 'type="image/svg+xml" href="img/vistara.svg"')
[IO.File]::WriteAllText($entry, $html, [Text.UTF8Encoding]::new($false))
$manifest = Join-Path $public 'manifest.json'
$manifestData = @{
    name = 'Vistara-pvi'
    short_name = 'Vistara-pvi'
    icons = @(@{src = '/img/vistara.svg'; type = 'image/svg+xml'; sizes = 'any'})
    start_url = '/'
    theme_color = '#0b0c0f'
    background_color = '#0b0c0f'
    display = 'standalone'
}
[IO.File]::WriteAllText($manifest, ($manifestData | ConvertTo-Json -Depth 4 -Compress), [Text.UTF8Encoding]::new($false))
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'vistara.svg') -Destination (Join-Path $public 'img/vistara.svg')
$destination = Join-Path $PSScriptRoot '../../services/webui/public'
[IO.Directory]::CreateDirectory($destination) | Out-Null
foreach ($item in Get-ChildItem -LiteralPath $public) {
    Copy-Item -LiteralPath $item.FullName -Destination $destination -Force -Recurse
}
Write-Output ([IO.Path]::GetFullPath($destination))
