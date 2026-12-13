param([string]$OutputDirectory, [string]$WebViewBootstrapper)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (!$OutputDirectory) { $OutputDirectory = Join-Path $repo 'dist' }
$output = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Force -Path $output | Out-Null

$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
$references = @('System.Windows.Forms.dll', 'System.IO.Compression.dll', 'Microsoft.CSharp.dll') |
    ForEach-Object { '/reference:' + (Join-Path (Split-Path -Parent $compiler) $_) }
$revision = git -C $repo rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -notmatch '^[0-9a-f]{40}$') { throw 'Git revision unavailable.' }
$metadata = (git -C $repo show "$($revision):pyproject.toml") -join [char]10
if ($LASTEXITCODE -ne 0 -or $metadata -notmatch '(?m)^version = "([0-9]+\.[0-9]+\.[0-9]+)"$') {
    throw 'Expected a numeric release version in pyproject.toml.'
}
$version = $Matches[1]
$filename = "PVI-$version-windows-x64-setup.exe"
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('pvi-release-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $temporary | Out-Null
$payload = Join-Path $temporary 'payload.zip'
$sourceZip = Join-Path $temporary 'build.zip'
$build = Join-Path $temporary 'build'
$identity = Join-Path $temporary 'ReleaseIdentity.cs'
$binary = Join-Path $temporary $filename
$manager = Join-Path $temporary 'PVI.Maintenance.exe'
$bootstrapper = Join-Path $temporary 'MicrosoftEdgeWebView2Setup.exe'
try {
    git -C $repo archive --format=zip "--output=$payload" $revision -- `
        .python-version LICENSE README.md PVI.pyw Vistara-pvi.pyw __main__.py pyproject.toml uv.lock `
        configs migrations pvi_core services scripts/install_windows.ps1 scripts/initialize_windows_models.py scripts/install_pixai.py
    if ($LASTEXITCODE -ne 0) { throw 'Could not archive the application.' }
    git -C $repo archive --format=zip "--output=$sourceZip" $revision -- `
        prototype/tauri scripts/WindowsSetup.cs scripts/WindowsSetupProgress.cs scripts/WindowsManager.cs scripts/WindowsInstallState.cs
    if ($LASTEXITCODE -ne 0) { throw 'Could not archive the committed installer and host sources.' }
    Expand-Archive -LiteralPath $sourceZip -DestinationPath $build

    $cargo = Get-Command cargo.exe -ErrorAction SilentlyContinue
    $cargoPath = if ($cargo) { $cargo.Source } else { Join-Path $env:USERPROFILE '.cargo/bin/cargo.exe' }
    $target = Join-Path $repo 'prototype/tauri/target'
    $rust = Join-Path $build 'prototype/tauri/Cargo.toml'
    & $cargoPath build --release --locked --target x86_64-pc-windows-msvc --target-dir $target --manifest-path $rust
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the committed Tauri host.' }
    $hostBinary = Join-Path $target 'x86_64-pc-windows-msvc/release/pvi-tauri-prototype.exe'
    $icon = Join-Path $build 'prototype/tauri/icons/icon.ico'
    $common = Join-Path $build 'scripts/WindowsInstallState.cs'
    & $compiler /nologo /target:winexe /platform:x64 /optimize+ "/out:$manager" "/win32icon:$icon" `
        @references $common (Join-Path $build 'scripts/WindowsManager.cs') (Join-Path $build 'scripts/WindowsSetupProgress.cs')
    if ($LASTEXITCODE -ne 0) { throw 'Could not compile the maintenance launcher.' }

    if ($WebViewBootstrapper) { Copy-Item -LiteralPath $WebViewBootstrapper -Destination $bootstrapper }
    else {
        & curl.exe --fail --location --silent --show-error --retry 2 --output $bootstrapper `
            'https://go.microsoft.com/fwlink/p/?LinkId=2124703'
        if ($LASTEXITCODE -ne 0) { throw 'Could not download the official WebView2 bootstrapper.' }
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $bootstrapper
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -ne 'Microsoft Corporation') {
        throw 'Could not validate the Microsoft WebView2 bootstrapper signature.'
    }
    function Get-Digest($file) { (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant() }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::Open($payload, [IO.Compression.ZipArchiveMode]::Update)
    try {
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $hostBinary, 'PVI.exe') | Out-Null
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $manager, 'PVI.Maintenance.exe') | Out-Null
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $bootstrapper, 'MicrosoftEdgeWebView2Setup.exe') | Out-Null
    } finally { $zip.Dispose() }

    @"
using System.Reflection;
[assembly: AssemblyTitle("Vistara-pvi Setup")]
[assembly: AssemblyVersion("$version.0")]
[assembly: AssemblyFileVersion("$version.0")]
internal static class ReleaseIdentity
{
    internal const string Version = "$version";
    internal const string Revision = "$revision";
    internal const string HostHash = "$(Get-Digest $hostBinary)";
    internal const string ManagerHash = "$(Get-Digest $manager)";
    internal const string WebViewHash = "$(Get-Digest $bootstrapper)";
}
"@ | Set-Content -LiteralPath $identity -Encoding utf8
    & $compiler /nologo /target:winexe /platform:x64 /optimize+ "/out:$binary" "/win32icon:$icon" `
        "/resource:$payload,PVI.Payload.zip" @references $identity $common (Join-Path $build 'scripts/WindowsSetup.cs') (Join-Path $build 'scripts/WindowsSetupProgress.cs')
    if ($LASTEXITCODE -ne 0) { throw 'Could not compile the Windows setup executable.' }
    $destination = Join-Path $output $filename
    Move-Item -LiteralPath $binary -Destination $destination -Force
    $digest = Get-Digest $destination
    "$digest *$filename" | Set-Content -LiteralPath (Join-Path $output 'SHA256SUMS.txt') -Encoding ascii
    Write-Host "$destination ($digest)"
} finally {
    $root = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    $cleanup = [IO.Path]::GetFullPath($temporary)
    if ([IO.Path]::GetDirectoryName($cleanup).TrimEnd('\') -eq $root.TrimEnd('\') -and
        [IO.Path]::GetFileName($cleanup).StartsWith('pvi-release-')) {
        Remove-Item -LiteralPath $cleanup -Recurse -Force
    }
}
