# Personal Visual Intelligence

Personal Visual Intelligence（PVI）是面向个人插画收藏的本地图库管理器。用浏览器浏览本机图片，在同一个工作区导入合集、搜索标签并整理人物。桌面入口会启动本机服务并打开默认浏览器。

## 功能

- **Setting** 登记本机文件夹。后台入库，按内容去重，可在界面查看进度。
- **Home** 浏览缩略图和原图，组合文件属性、目录、标签和人物筛选，也可收藏和评分。
- **Home → 标签** 按合集或子目录运行已配置的本地打标模型，并在词表中维护中文候选词和别名。
- **Home → 人物** 扫描已选合集、查看聚类并为人物组命名。人物扫描需要单独配置本地模型。
- **CLI、OpenAPI 和 MCP** 提供本机维护、图库查询和自动化入口。

## 在 Windows 上运行

从 [GitHub Releases](https://github.com/Reinero/personal-visual-intelligence-public/releases/latest) 下载 **PVI-0.1.0-windows-x64-setup.exe**，双击安装。安装过程需要联网，首次会下载约 710 MB 模型。安装完成后可在 Windows 开始菜单搜索 **Personal Visual Intelligence**。

安装包适用于 Windows 10／11 x64。应用安装在 `%LOCALAPPDATA%\Programs\PVI` 下，图库和模型分别保存在 `%LOCALAPPDATA%\PVI` 和 `%LOCALAPPDATA%\PVI-models`。GitHub Release 同时提供安装包的 SHA-256 校验文件。

### 从源码安装

在 Windows x64 上克隆仓库后，双击 [Install-PVI.cmd](Install-PVI.cmd)：

```powershell
git clone https://github.com/Reinero/personal-visual-intelligence-public.git
cd personal-visual-intelligence-public
.\Install-PVI.cmd
```

安装脚本在当前用户目录准备 uv 和 Python 3.11，安装 PVI 依赖，下载并校验约 710 MB 的 WD 和人物模型，为新建默认图库启用 WD，然后打开 PVI。重新运行会验证并复用已有的正确权重。已有图库和手动模型配置会继续使用原配置。

ONNX Runtime 依赖 [Microsoft Visual C++ x64 运行库](https://onnxruntime.ai/docs/install/#requirements)。系统缺少该运行库时，脚本会校验微软安装程序的签名，再由 Windows 请求管理员授权。PVI 和模型本身安装在当前用户目录。

打开后到 **Setting** 添加图片文件夹。入库结束后，在 **Home → 标签** 选择 WD 并扫描，在 **Home → 人物** 选择合集并扫描。两种扫描在 CPU 上运行。以后可用 `.\.venv\Scripts\python.exe .` 打开 PVI，也可在 Windows 已关联 `.pyw` 文件时双击 `PVI.pyw`。

### 仅安装基础图库

安装 Python 3.11 和 [uv](https://docs.astral.sh/uv/)。在 PowerShell 中克隆仓库、安装依赖并启动：

```powershell
git clone https://github.com/Reinero/personal-visual-intelligence-public.git
cd personal-visual-intelligence-public
uv sync --locked --python 3.11 --no-dev
uv run --no-sync python .
```

安装依赖后也可以双击 `PVI.pyw`。首次启动会创建本地目录，默认数据位置为 `%LOCALAPPDATA%/PVI`。在 **Setting** 添加图片文件夹，等待入库后回到 **Home** 浏览。已有图库可以用 `uv run --no-sync python . --config <配置文件>` 打开，遇到数据库升级时按界面提示确认备份和迁移。

仓库已包含可运行的前端静态资源。基础浏览无需模型权重。

## 配置本地模型

首次使用可以只安装基础环境，先从 **Setting** 添加几张图片试用。按目录、文件格式和大小筛选、查看原图、收藏与评分都可直接使用。以下两种模型功能可以独立安装。下载后在本机推理，扫描结果写入 PVI 图库。

### 自动标签（WD SwinV2，Windows CPU）

1. 在仓库根目录执行 `uv sync --locked --python 3.11 --no-dev --extra tagger`。
2. 从 [WD SwinV2 v3 固定版本](https://huggingface.co/SmilingWolf/wd-swinv2-tagger-v3/tree/627aef95638667ddcaa3ac8ae625e88ea5b02f51) 下载 `model.onnx` 和 `selected_tags.csv`。把两个文件放在 `%LOCALAPPDATA%\PVI-models\tags\wd-swinv2\`。模型约 467 MB，登记时会校验文件 SHA-256。
3. 在仓库根目录执行以下命令。适用于首次启用模型的图库。已有 `models.json` 时应保留原配置。

```powershell
$tagRoot = Join-Path $env:LOCALAPPDATA 'PVI-models\tags'
$wdRoot = Join-Path $tagRoot 'wd-swinv2'
$installedModels = Join-Path $tagRoot 'models.json'
if (Test-Path -LiteralPath $installedModels) { throw "已有模型配置：$installedModels" }
$manifest = Join-Path $wdRoot 'manifest.json'
Copy-Item ./configs/wd-swinv2.example.json -Destination $manifest -ErrorAction Stop
@{
    manifests = @($manifest)
    model_processes = @{ enabled = $false }
    model_device_policy = 'FIXED'
    wd_allow_mixed_cuda = $false
} | ConvertTo-Json | Set-Content -Encoding utf8 $installedModels
```

4. 若 PVI 已运行，等待任务结束后用 `uv run --no-sync pvi stop` 停止本机默认项目，再以 `uv run --no-sync python .` 重新打开。进入 **Home → 标签 → 扫描**，点「启用本机已安装模型」。等待词表就绪后，选中 WD 和一个小合集，扫描结束后用生成的标签筛选图片。

### 动漫人物聚类（DeepGHS / CCIP，Windows CPU）

把下列文件下载到 `%LOCALAPPDATA%\PVI-models\people\weights\`，以右栏路径保存。程序只接受这组固定版本，配置时会校验四个权重的 SHA-256。

| 来源文件 | 相对保存路径 |
| --- | --- |
| [动漫脸检测 v1.4_s](https://huggingface.co/deepghs/anime_face_detection/blob/784dc4c0bb692351ddcdbe6131a050b17d3025d5/face_detect_v1.4_s/model.onnx) | `face_detect_v1.4_s/model.onnx` |
| [动漫人物检测 v1.3_s](https://huggingface.co/deepghs/anime_person_detection/blob/e39c744c22432ad01f91dd254fe2b02c8d878b8c/person_detect_v1.3_s/model.onnx) | `anime_person_detection/model.onnx` |
| [CCIP 特征模型](https://huggingface.co/deepghs/ccip_onnx/blob/eb2acdd29af1703388d3d0c04221add322bc9110/ccip-caformer-24-randaug-pruned/model_feat.onnx) | `ccip_onnx/model_feat.onnx` |
| [CCIP 距离模型](https://huggingface.co/deepghs/ccip_onnx/blob/eb2acdd29af1703388d3d0c04221add322bc9110/ccip-caformer-24-randaug-pruned/model_metrics.onnx) | `ccip_onnx/model_metrics.onnx` |

在仓库根目录执行：

```powershell
$peopleRoot = Join-Path $env:LOCALAPPDATA 'PVI-models\people'
$peopleEnv = Join-Path $peopleRoot '.venv'
$peoplePython = Join-Path $peopleEnv 'Scripts\python.exe'
$weights = Join-Path $peopleRoot 'weights'
uv venv --python 3.11 $peopleEnv
uv pip install --python $peoplePython 'numpy==1.26.4' 'scipy==1.17.1' 'scikit-learn==1.7.2' 'Pillow==13.0.0' 'onnxruntime==1.32.0'
& $peoplePython -m pvi_core.people.configure --weights $weights --face (Join-Path $weights 'face_detect_v1.4_s\model.onnx')
```

从 **Home → 人物** 扫描小合集，查看候选组并手动命名。功能面向动漫插画，按外观相似度分组。遮挡、画风变化或长相相似的不同角色都可能造成漏检、误分或合并。

## 开发与维护

维护者可在 Windows 上对提交后的源码运行 `.\scripts\build_windows_release.ps1`，在 `dist` 目录生成安装包和校验文件。

```powershell
uv sync --locked --python 3.11
uv run pvi --help
uv run pvi agent --help
uv run pytest tests/test_project_home.py tests/test_szuru_delivery.py
```

正式客户端基于 Szurubooru。适配源和构建脚本位于 [apps/szuru-preview](apps/szuru-preview/)，产物位于 [services/webui/public](services/webui/public/)。如需重新构建，请安装 Node.js 和 npm，再用 PowerShell 执行 `./apps/szuru-preview/build.ps1 -Checkout <Szurubooru 源码目录>`，脚本会固定上游版本。

本地配置示例见 [configs/local.example.toml](configs/local.example.toml)。需要接入 MCP 客户端时，安装可选依赖（`uv sync --locked --extra agent`，使用 WD 时同时保留 `--extra tagger`），启动 PVI 后使用 `uv run --no-sync pvi agent connection --config <配置文件>` 获取连接配置。

## 许可证

PVI 项目代码采用 [GPL-3.0-only](LICENSE)。正式客户端修改自 [Szurubooru](https://github.com/rr-/szurubooru) 的 `2c4686b81c0787aa5bb6666e4fd3886a89af8705`，PVI 版加入了本地合集、浏览、标签和人物功能，改动整理于 2026-11-28，源代码与构建入口见上文。上游许可证保留在 [客户端源码](apps/szuru-preview/LICENSE.md) 和 [静态资源](services/webui/public/LICENSE.md) 中。内置 PixAI 适配涉及的上游代码及其 Apache-2.0 许可另见 [PixAI 来源说明](pvi_core/vision/adapters/NOTICE.pixai.md)。
