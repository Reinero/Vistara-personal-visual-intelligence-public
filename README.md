<p align="center">
  <img src="services/webui/public/img/vistara.svg" width="72" alt="Vistara-pvi 标志">
</p>

<h1 align="center">Vistara-pvi</h1>

<p align="center">Personal Visual Intelligence · 面向个人插画收藏的本地图库</p>

<p align="center">
  <a href="https://github.com/Reinero/personal-visual-intelligence-public/releases/download/v0.2.0/Vistara-pvi-0.2.0-windows-x64-setup.exe"><strong>⬇ 下载 Windows x64 安装包</strong></a>
  · <a href="https://github.com/Reinero/personal-visual-intelligence-public/releases/tag/v0.2.0">发布说明与 SHA-256</a>
  · <a href="#界面预览">界面预览</a>
</p>

下载后双击即可安装，无需预装 Git 或 Python。首次安装需要联网，程序会下载并校验约 710 MB 的模型。完成后可从 Windows 开始菜单打开 **Personal Visual Intelligence**。

## 界面预览

![Vistara-pvi 浅色通透琉璃图库的文件夹导航、搜索栏和示例插画](docs/visuals/readme/home.png)

| 图片详情 | 标签工作区 |
| --- | --- |
| [![Vistara-pvi 看图器的适屏预览、底片条和信息栏](docs/visuals/readme/detail.png)](docs/visuals/readme/detail.png) | [![Vistara-pvi 标签工作区中的模型标签和图库筛选](docs/visuals/readme/tags.png)](docs/visuals/readme/tags.png) |

截图采自 Vistara-pvi v0.2.0 的实际界面，使用「浅色 · 通透琉璃」。图库使用自制示例插画，标签由 WD 实际生成，目录路径已替换为示例名称。

### 人脸扫描与聚类分布

[![浅色通透琉璃主题下的聚类分布，界面显示扫描 12 张插画和 4 个候选组](docs/visuals/readme/people.png)](docs/visuals/readme/people.png)

使用 12 张虚构角色插画进行实际扫描，检出 12 张人脸。图示粒度下得到 4 个候选组，每组 3 张。

## 能做什么

| 入口 | 用法 |
| --- | --- |
| **合集与文件夹** | 添加本机图片目录，查看后台入库进度。按目录、文件属性和标签筛选，支持规整、原图比例、瀑布流及详情列表。 |
| **看图器与我的** | 缩放、平移、适屏，使用底片条连续看图，并收藏、评分或加入精选集。 |
| **标签** | 在选定合集运行本地打标，用已发布的标签搜索，并在词表里维护中文候选词和别名。 |
| **人物** | 检测动漫插画中的人物，按外观相似度生成候选组，支持人工确认和命名。 |

## 技术原理

```mermaid
flowchart LR
    A["本地图片"] --> B["后台扫描与内容哈希"]
    B --> C["SQLite 图库和索引"]
    B --> D["缩略图与预览缓存"]
    B --> M["本地打标与人物模型"]
    M --> C
    C --> E["本机 FastAPI 服务"]
    D --> E
    E --> F["浏览器界面"]
    E --> G["CLI / MCP"]
```

入库作业读取本地文件、按哈希去重，并生成供浏览使用的缩略图。WD SwinV2 生成标签，DeepGHS 与 CCIP 分别提供动漫人物检测和相似度特征。标签发布后可在图库检索，候选人物组可在界面确认。Python 后端在本机运行，网页、CLI 和可选的 MCP 共用同一图库。

## 从源码运行

<details>
<summary>Windows 源码安装与仅浏览模式</summary>

```powershell
git clone https://github.com/Reinero/personal-visual-intelligence-public.git
cd personal-visual-intelligence-public
.\Install-PVI.cmd
```

仅浏览、筛选和整理图片时，可安装 Python 3.11 和 [uv](https://docs.astral.sh/uv/)，再执行：

```powershell
uv sync --locked --python 3.11 --no-dev
uv run --no-sync python .
```

也可双击 `Vistara-pvi.pyw`。在左栏 **合集** 添加图片目录，入库后进入 **文件夹** 浏览。默认数据目录为 `%LOCALAPPDATA%/PVI`。已有图库可用 `--config <配置文件>` 打开。

</details>

<details>
<summary>手动配置 WD 打标和人物模型</summary>

首次使用可以只安装基础环境，先从左栏 **合集** 添加几张图片试用。按目录、文件格式和大小筛选、查看原图、收藏与评分都可直接使用。以下两种模型功能可以独立安装。下载后在本机推理，扫描结果写入 PVI 图库。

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

4. 若 PVI 已运行，等待任务结束后用 `uv run --no-sync pvi stop` 停止本机默认项目，再以 `uv run --no-sync python .` 重新打开。在左栏 **标签** 打开扫描控制台，点「启用本机已安装模型」。等待词表就绪后，选中 WD 和一个小合集，扫描结束后用生成的标签筛选图片。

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

从左栏 **人物** 扫描小合集，查看候选组并手动命名。功能面向动漫插画，按外观相似度分组。遮挡、画风变化或长相相似的不同角色都可能造成漏检、误分或合并。

</details>

## 开发与维护

```powershell
uv sync --locked --python 3.11
uv run pvi --help
uv run pvi agent --help
uv run pytest tests/test_project_home.py tests/test_szuru_delivery.py
```

前端源代码与构建脚本在 [apps/szuru-preview](apps/szuru-preview/)，应用加载 [services/webui/public](services/webui/public/) 中的静态资源。前端重建使用 Node.js 和 npm，Windows 安装包可用 `.\scripts\build_windows_release.ps1` 从已提交源码构建。

本地配置参见 [示例配置](configs/local.example.toml)。对接 MCP 时用 `uv sync --locked --extra agent` 安装可选依赖；同时使用 WD 时加上 `--extra tagger`。启动 PVI 后用 `uv run --no-sync pvi agent connection --config <配置文件>` 获取连接配置。

## 许可证

PVI 项目代码采用 [GPL-3.0-only](LICENSE)。正式客户端修改自 [Szurubooru](https://github.com/rr-/szurubooru) 的 `2c4686b81c0787aa5bb6666e4fd3886a89af8705`，PVI 版加入了本地合集、浏览、标签和人物功能，改动整理于 2026-11-28，源代码与构建入口见上文。上游许可证保留在 [客户端源码](apps/szuru-preview/LICENSE.md) 和 [静态资源](services/webui/public/LICENSE.md) 中。内置 PixAI 适配涉及的上游代码及其 Apache-2.0 许可另见 [PixAI 来源说明](pvi_core/vision/adapters/NOTICE.pixai.md)。
