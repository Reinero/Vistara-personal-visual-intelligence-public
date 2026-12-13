param([switch]$Launch, [string]$LogPath, [switch]$DeferLibrary)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Utility/Microsoft.PowerShell.Utility.psd1')
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Archive/Microsoft.PowerShell.Archive.psd1')
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1')
$repo = Split-Path -Parent $PSScriptRoot
$root = Join-Path $env:LOCALAPPDATA 'PVI-models'
$pythonVersion = (Get-Content -Raw -LiteralPath (Join-Path $repo '.python-version')).Trim()
$environment = Join-Path $repo '.venv'

# Setup reads this stream; normal CLI users still receive the transcript and curl output.
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
function Write-SetupEvent($kind, $message, $file = '') {
    $safe = $message -replace '[|\r\n]+', ' '
    [Console]::WriteLine("PVI_SETUP|$kind|$safe|$file")
}

function Invoke-Checked($program, [string[]]$arguments) {
    & $program @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$program $($arguments[0]) failed (exit $LASTEXITCODE)."
    }
}

function Test-Hash($path, $digest) {
    (Test-Path -LiteralPath $path -PathType Leaf) -and
        ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $digest)
}

function Test-ManagedConfig($path) {
    $stamp = "$path.pvi-managed"
    (Test-Path -LiteralPath $stamp -PathType Leaf) -and
        (Test-Hash $path ([string](Get-Content -LiteralPath $stamp -Raw)).Trim())
}

function Save-ManagedConfigHash($path) {
    (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash | Set-Content -LiteralPath "$path.pvi-managed" -Encoding ascii
}

function Receive-Verified($url, $path, $digest) {
    if (Test-Hash $path $digest) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $path) | Out-Null
    $partial = "$path.$([guid]::NewGuid()).part"
    Write-SetupEvent download "正在下载 $(Split-Path -Leaf $path)" $partial
    Write-Host "Downloading $(Split-Path -Leaf $path)..."
    try {
        Invoke-Checked 'curl.exe' @('--fail', '--location', '--progress-bar', '--show-error',
            '--connect-timeout', '30', '--max-time', '900', '--retry', '3', '--output', $partial, $url)
        Write-SetupEvent stage "正在校验 $(Split-Path -Leaf $path)"
        if (!(Test-Hash $partial $digest)) { throw "SHA-256 mismatch: $url" }
        Move-Item -LiteralPath $partial -Destination $path -Force
    } finally {
        if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial }
    }
}

function Get-Uv {
    $tools = Join-Path $root 'tools/uv-0.8.14'
    $archive = Join-Path $tools 'uv-x86_64-pc-windows-msvc.zip'
    Receive-Verified 'https://github.com/astral-sh/uv/releases/download/0.8.14/uv-x86_64-pc-windows-msvc.zip' `
        $archive '3f68ab95d2856e6b238e0e3f4255a723ccdc2cf1d4b8e53f5a4f5a47b645dc72'
    Expand-Archive -LiteralPath $archive -DestinationPath $tools -Force
    Join-Path $tools 'uv.exe'
}

function Confirm-OnnxRuntime($python) {
    & $python -c 'import onnxruntime'
    if ($LASTEXITCODE -eq 0) { return }

    $runtime = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64' `
        -ErrorAction SilentlyContinue
    if ($runtime -and $runtime.Installed -eq 1) {
        throw 'ONNX Runtime could not load. Repair or update the Microsoft Visual C++ x64 runtime, then retry.'
    }
    $installer = Join-Path $root "tools/VC_redist.x64.$([guid]::NewGuid()).exe"
    Write-Host 'Installing the required Microsoft Visual C++ x64 runtime. Windows may request administrator approval.'
    try {
        Invoke-Checked 'curl.exe' @('--fail', '--location', '--silent', '--show-error', '--retry', '3',
            '--output', $installer, 'https://aka.ms/vs/17/release/vc_redist.x64.exe')
        $signature = Get-AuthenticodeSignature -FilePath $installer
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -ne 'Microsoft Corporation') {
            throw 'Could not verify the Microsoft signature on the Visual C++ runtime installer.'
        }
        $result = Start-Process -FilePath $installer -ArgumentList '/install', '/quiet', '/norestart' `
            -Verb RunAs -WindowStyle Hidden -Wait -PassThru
        if ($result.ExitCode -eq 3010 -or $result.ExitCode -eq 1641) {
            throw 'The Microsoft runtime requires a Windows restart. Restart, then run Install-PVI.cmd again.'
        }
        if ($result.ExitCode -ne 0) { throw "Microsoft Visual C++ install failed (exit $($result.ExitCode))." }
        Invoke-Checked $python @('-c', 'import onnxruntime')
    } finally {
        if (Test-Path -LiteralPath $installer) { Remove-Item -LiteralPath $installer }
    }
}

function Install-Tagger($python) {
    $target = Join-Path $root 'tags/models.json'
    if ($env:PVI_INSTALLED_TAG_MODELS) { $target = $env:PVI_INSTALLED_TAG_MODELS }
    if ((Test-Path -LiteralPath $target) -and !(Test-ManagedConfig $target)) {
        Write-Host 'Using the existing tagger configuration.'
        return
    }
    $manifestFile = Join-Path $repo 'configs/wd-swinv2.example.json'
    $manifest = Get-Content -LiteralPath $manifestFile -Raw | ConvertFrom-Json
    $folder = Join-Path $root 'tags/wd-swinv2'
    $url = "https://huggingface.co/SmilingWolf/wd-swinv2-tagger-v3/resolve/$($manifest.revision)"
    foreach ($asset in @($manifest.weights, $manifest.labels)) {
        Receive-Verified "$url/$($asset.path)?download=true" (Join-Path $folder $asset.path) $asset.sha256
    }
    $manifestPath = Join-Path $folder 'manifest.json'
    Copy-Item -LiteralPath $manifestFile -Destination $manifestPath -Force
    Invoke-Checked $python @('-m', 'scripts.initialize_windows_models', 'tagger-config', $target, $manifestPath)
    Save-ManagedConfigHash $target
}

function Install-People($uv) {
    $target = Join-Path $root 'people/runtime.json'
    if ($env:PVI_PEOPLE_CONFIG) { $target = $env:PVI_PEOPLE_CONFIG }
    if ((Test-Path -LiteralPath $target) -and !(Test-ManagedConfig $target)) {
        $runtime = Get-Content -LiteralPath $target -Raw -Encoding UTF8 | ConvertFrom-Json
        Invoke-Checked $runtime.python @('-c', 'from sklearn.cluster._hdbscan.hdbscan import make_single_linkage, tree_to_labels, MST_edge_dtype; import threadpoolctl, onnxruntime')
        Write-Host 'Using the existing people configuration.'
        return
    }
    $folder = Join-Path $root 'people'
    $weights = Join-Path $folder 'weights'
    $face = Join-Path $weights 'face_detect_v1.4_s/model.onnx'
    $ccip = 'https://huggingface.co/deepghs/ccip_onnx/resolve/eb2acdd29af1703388d3d0c04221add322bc9110/ccip-caformer-24-randaug-pruned'
    Receive-Verified 'https://huggingface.co/deepghs/anime_face_detection/resolve/784dc4c0bb692351ddcdbe6131a050b17d3025d5/face_detect_v1.4_s/model.onnx?download=true' `
        $face '403b5bc93b6ff789b7d183418df4a1364049bac00c24acd927604a7ff6891483'
    Receive-Verified 'https://huggingface.co/deepghs/anime_person_detection/resolve/e39c744c22432ad01f91dd254fe2b02c8d878b8c/person_detect_v1.3_s/model.onnx?download=true' `
        (Join-Path $weights 'anime_person_detection/model.onnx') '6da88929438cd442e31e45ff4f934dd2d7eb9cf7a423c22885d650ee52550f90'
    Receive-Verified "$ccip/model_feat.onnx?download=true" (Join-Path $weights 'ccip_onnx/model_feat.onnx') `
        '4ea118d16496274f4f6e08d3afc768cc592389e8f7f32f8732ce2215c228ac5f'
    Receive-Verified "$ccip/model_metrics.onnx?download=true" (Join-Path $weights 'ccip_onnx/model_metrics.onnx') `
        '7e4646fdfbe369ad485b227ec47ac4092c98b8deef3af44e19fdbd8ba7bc25c1'

    $deps = @('numpy==1.26.4', 'scipy==1.17.1', 'scikit-learn==1.7.2', 'Pillow==13.0.0',
              'filelock>=3.17,<4', 'pydantic>=2.10,<3', 'sqlalchemy>=2.0,<2.1', 'psutil>=6,<8')
    $peoplePython = $null
    if (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue) {
        $gpuEnv = Join-Path $folder 'scan-cuda'
        $gpuPython = Join-Path $gpuEnv 'Scripts/python.exe'
        try {
            Write-SetupEvent stage "安装人物模型 CUDA 运行环境"
            if (!(Test-Path -LiteralPath $gpuPython)) {
                Invoke-Checked $uv @('venv', '--python', $pythonVersion, '--managed-python', $gpuEnv)
            }
            Invoke-Checked $uv (@('pip', 'install', '--python', $gpuPython, 'onnxruntime-gpu[cuda,cudnn]==1.23.2') + $deps)
            Invoke-Checked $gpuPython @('-c', "import onnxruntime as ort; assert 'CUDAExecutionProvider' in ort.get_available_providers()")
            $peoplePython = $gpuPython
        } catch {
            Write-Warning "CUDA runtime unavailable. Installing CPU inference."
        }
    }
    if (!$peoplePython) {
        $peopleEnv = Join-Path $folder '.venv'
        $peoplePython = Join-Path $peopleEnv 'Scripts/python.exe'
        if (!(Test-Path -LiteralPath $peoplePython)) {
            Invoke-Checked $uv @('venv', '--python', $pythonVersion, '--managed-python', $peopleEnv)
        }
        Invoke-Checked $uv (@('pip', 'install', '--python', $peoplePython, 'onnxruntime==1.32.0') + $deps)
    }
    Write-SetupEvent stage "校验人物运行环境"
    Invoke-Checked $peoplePython @('-c', 'import onnxruntime, scipy, sklearn, threadpoolctl; from sklearn.cluster._hdbscan.hdbscan import make_single_linkage, tree_to_labels, MST_edge_dtype')
    Invoke-Checked $peoplePython @('-m', 'pvi_core.people.configure', '--weights', $weights, '--face', $face)
    Save-ManagedConfigHash $target
}

if ([System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture -ne 'X64') {
    throw 'The installer supports x64 Windows. Use a 64-bit Windows PowerShell session.'
}

if ($LogPath) { Start-Transcript -LiteralPath $LogPath | Out-Null }
Push-Location -LiteralPath $repo
$previousEnvironment = $env:UV_PROJECT_ENVIRONMENT
try {
    $env:UV_PROJECT_ENVIRONMENT = $environment
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $lock = [IO.File]::Open((Join-Path $root 'windows-install.lock'), 'OpenOrCreate', 'Write', 'None')
    try {
        Write-SetupEvent stage "准备下载工具"
        $uv = Get-Uv
        Write-SetupEvent stage "准备 Python $pythonVersion 与锁定依赖"
        Write-Host 'Installing the PVI Python runtime...'
        Invoke-Checked $uv @('python', 'install', $pythonVersion, '--no-bin', '--no-registry')
        Invoke-Checked $uv @('sync', '--locked', '--python', $pythonVersion, '--managed-python',
            '--no-dev', '--extra', 'tagger', '--extra', 'agent', '--extra', 'people-ann', '--inexact')
        $python = Join-Path $environment 'Scripts/python.exe'
        Write-SetupEvent stage "校验 Python 运行环境"
        Confirm-OnnxRuntime $python
        Invoke-Checked $python @('-c', 'import faiss,numpy as np; a=np.eye(2,dtype=np.float32); i=faiss.IndexFlatIP(2); i.add(a); assert i.search(a,1)[1].ravel().tolist()==[0,1]')
        Write-SetupEvent stage "准备标签模型"
        Install-Tagger $python
        Write-SetupEvent stage "准备人物模型"
        Install-People $uv
        if (!$DeferLibrary) {
            Write-SetupEvent stage "检查图库配置"
            Invoke-Checked $python @('-m', 'scripts.initialize_windows_models', 'default-library')
        }
    } finally {
        $lock.Dispose()
    }
    Write-Host 'PVI installation complete.'
    if ($Launch) { Invoke-Checked $python @('.') }
} catch {
    Write-SetupEvent error $_.Exception.Message
    throw
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $previousEnvironment
    Pop-Location
    if ($LogPath) { Stop-Transcript | Out-Null }
}
