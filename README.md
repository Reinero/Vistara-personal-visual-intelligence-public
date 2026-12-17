<p align="center"><strong>中文</strong> · <a href="./README.en.md" lang="en">ENGLISH</a></p>

<p align="center">
  <img src="prototype/tauri/icons/readme-app-icon.png" width="72" alt="Vistara-pvi 应用图标">
</p>

<h1 align="center">Vistara-pvi</h1>

<p align="center">面向个人插画收藏的本地图库。按目录、标签和人物找图，在本机用 WD SwinV2 和 PixAI 预测标签，按动漫人脸聚类整理角色插画。</p>

<p align="center">
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/releases/download/v0.3.4/PVI-0.3.4-windows-x64-setup.exe" title="下载 Windows 11 x64 安装包"><img src="https://img.shields.io/badge/%E4%B8%8B%E8%BD%BD-Windows_11_x64-0078D4" alt="下载 Windows 11 x64 安装包"></a>
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/releases/tag/v0.3.4" title="v0.3.4 Stable · 版本说明、源码与 SHA-256"><img src="https://img.shields.io/badge/Stable-v0.3.4-8250DF" alt="v0.3.4 Stable · 版本说明、源码与 SHA-256"></a>
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/actions/workflows/public-verify.yml" title="Public CI · main"><img src="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/actions/workflows/public-verify.yml/badge.svg?branch=main" alt="Public CI · main"></a>
  <a href="LICENSE" title="许可证 GPL-3.0-only"><img src="https://img.shields.io/badge/%E8%AE%B8%E5%8F%AF%E8%AF%81-GPL--3.0--only-0969DA" alt="许可证 GPL-3.0-only"></a>
</p>

<p align="center">
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/#overview"><img src="docs/visuals/readme/showcase-banner.png" alt="Vistara 产品展览 · 合成示例图库，可体验标签检索与人物整理" width="900"></a>
</p>

<p align="center">
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/#overview">产品概览</a> ·
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/#demo">交互体验</a> ·
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/#engineering">工程实践</a>
</p>

## 快速上手

1. 点击上方下载徽章获取 Setup。Stable 徽章链接到版本说明、对应源码和 SHA-256。首次安装需联网准备 Python、WebView2 和模型。
2. 从开始菜单打开 **Vistara-pvi** 桌面版，或选择 **Vistara-pvi Web** 在浏览器里使用同一个图库。
3. 在左栏 **合集** 添加本机图片目录，开始浏览。合集页可以分别开启新图片的自动打标和人脸扫描，也可以手动发起补扫。

安装版新建图库默认将数据保存在安装根目录下的 `library-data`。已有图库继续使用原配置。开始菜单的 **Vistara-pvi 安装维护** 提供回退和卸载。

在 **人物 → 扩充人物组** 选择已保存组，按整组或指定参考检索相似人脸。可以用高级筛选缩小范围，在人脸和原图之间切换，比较多个参考距离，再跨页选择并确认归组。召回范围有限，相似度供人工判断。人物组命名支持输入部分文字查找已有组。原图片导入入口位于 **扫描人脸 → 导入并扫描图片**。

## v0.3.5 Stable 候选 · 入库与恢复

上方下载仍指向已发布的 v0.3.4。候选版支持部分超过 4 亿、最多 6 亿像素的单扫描基线 JPEG 入库和适屏浏览，保留原件身份。新日志能区分 PNG 数据截断、校验错误和 JPEG 截断，历史回执保持原样。

### 常见问题

**是否必须安装 ImageMagick？** 普通 JPEG、PNG 无需安装。处理上述超大图时，从 [ImageMagick 官网](https://imagemagick.org/download/)选择 Windows x64 的 7.x 版本。让启动客户端的账户能够在终端运行 `magick -version`，确认支持 JPEG 和 PNG，再从托盘完全退出并重开 Vistara。安装器不会自动下载该工具或替你修改 PATH。请只使用可信安装目录。

**如何重试？** 在「日志」打开最新入库任务的失败分组，点击「仅重试本组失败文件」。缺少解码器的文件在「格式问题」组，旧版可能先显示「超出限制」。按钮只在仍有关联操作且扫描完整、保存了路径时提供。截断文件请先找回完整副本，不能靠反复重试修复。局部恢复工具只能将支持的 PNG 完整像素行另存到图库外，需人工检查，不能当作完整原件。

**能否放大到原尺寸或自动识别？** 可入库不保证原尺寸、WD、PixAI 或人物检测可用。超过各自预算时会拒绝处理。可用其他工具另存适当缩小的独立副本，保留原文件。渐进式 JPEG、复杂编码和损坏文件不享有上述扩展支持。

## v0.3.4 稳定版说明

可从 v0.3.2 直接升级，无需先安装 v0.3.3。请从上方下载 Windows 安装包，并用发布页的 SHA256SUMS.txt 核对文件。

- **合集补扫**会接续有明确归属的过期任务，按可用原图统计。小范围补扫会复用已发布结果。终轮仅新增本合集核验结果时自动更新搜索索引，超出范围仍需确认。
- **日志**显示本地日期与时间、模型、设备和批次，折叠记录可展开并追溯所属补扫。
- **模型安全**加强了本地权重校验和临时文件清理。Windows 人物扫描复用主程序的图像解码与文件锁组件。

- **图片浏览**修复首次启动的任务栏图标，改善连续换图、底片条加载和导航同步。大型图片可复用适屏预览，PSD 可在停留后加载高清合成图。
- **高级搜索**减少标签候选查询和长时间浏览中的停顿。启动后首次多条件检索、机械盘首次读取和超大图片处理仍可能需要等待。

### 从 v0.3.2 升级与回退

请先从托盘安全退出，运行经发布页校验的 Windows Setup，沿用原安装目录。两个版本使用图库格式 0047，继续使用已登记的图库、模型、人物组、预测和索引。切换版本前请先结算在途作业。需要回退时使用开始菜单的「Vistara-pvi 安装维护」切回上一个程序版本，期间已写入的图库数据会保留。卸载时如需保留配置和模型，请保留默认选项。

## 核心工作流

| 入口             | 用法                                                                                                                                                                                 |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **合集与文件夹** | 添加目录、查看入库进度和各合集的人脸及当前标签模型完成度。右键合集可改 PVI 显示名。文件夹、标签和人物页可按目录筛选，支持多选合集或子目录。                                          |
| **看图器与我的** | 用右键「打开图片」进入详情，先看缩略图，再加载清晰预览；支持缩放和平移。鼠标悬停在底片条上可以用滚轮翻图，也能收藏、评分或加入精选集。                                               |
| **标签**         | 按合集启动本地打标，用已发布的标签查图。支持组合条件，也可维护中文候选词和别名（标签页右键左侧标签+新增候选词）。                                                                    |
| **人物**         | 扫描动漫插画中的人脸，在原图、人脸和聚类分布之间切换。多选原图可拖入已保存人物组，也可以移出。打开 **整理新人** 比对候选，复核后批量确认归组，支持整批撤销。                         |
| **空间占用**     | 在 **合集 → 已配置合集 → 空间占用** 查看原图、缩略图、预览缓存和标签结果。可按单个或所有合集清理标签预测、人脸数据、预览缓存与缺失图片。清理标签后更新搜索索引，重新打标由用户发起。 |

合集在后台运行时自动同步目录变化。系统日志显示后台任务、索引状态和清理结果，支持筛选及导出已加载的结果。GIF 可在详情和全屏播放。

### 0.2.17 人物扫描 GPU 加速

人脸检测与特征提取优先使用可用的 NVIDIA CUDA 显卡。显存紧张、显卡持续繁忙或 CUDA 执行失败时，当前扫描可用 CPU 继续；有效的旧检测检查点可以复用。系统日志显示本轮 GPU 与 CPU 实际处理的图片数。

RTX 5080 上，64 张图库图片的连续处理吞吐中位数从 282 升至 477 张/分钟；含进程启动的批次耗时从 15.27 秒降至 11.88 秒。[测试数据与适用范围](docs/People-GPU-Benchmark.md)

### 人物索引与图库

Windows 11 x64 安装器包含 Faiss，并联网准备 WD 和人物模型。WD 可以独立使用。部分超大图需要本机提供 ImageMagick 的 magick 命令。

**可选安装 PixAI**

1. 在 **Windows Setup** 选择 PixAI。已安装的用户也可从开始菜单打开 **Vistara-pvi AI 组件**。选择自动、CPU 兼容模式、NVIDIA GPU 加速或指定显卡。Windows 11 x64，需 8 GiB 可用内存、20 GiB 可用磁盘及联网。各模式共用同一份运行包，下载约 3.5 GB，另有约 1.95 GB 模型。中断后可重试并续传模型。
2. 安装器将实际加载模型并验证预测。自动模式先按空闲显存尝试 GPU，再验证 CPU。只有通过自检的设备会登记。CPU FP32 无需 NVIDIA 驱动，单图可能需要数十秒。验证失败可重试或重新选择设备，WD 可以单独使用。
3. 新建默认图库可在 Setup 勾选启用。已有图库请在打开客户端后，到「标签」→「扫描范围」→「设置」查看兼容升级或启用选项。更改设备前建议先结算当前作业，重新打开安装工具自检即可。
4. 如果看到 **兼容升级 PixAI**，先暂停后台并等待当前步骤结束。该入口保留已发布的旧结果、待审核结果和补扫检查点。已排队作业使用冻结的配方，请保留旧环境。若显示 **切换到新版 PixAI**，则无法证明来源兼容，切换可能使旧标签退出搜索。旧 Pillow 12.3.0 环境仅限可信图库，新环境使用 Pillow 13.0.0。

实测 RTX 5080 BF16 和 CPU FP32。RTX 30、40 系列及其他 50 系列开放实验性自检，含具备足够余量的 8、12 GiB 设备。GPU 需驱动 572.61 或更新，固定运行包支持对应架构且原生支持 BF16。加载前需至少 4,864 MiB 空闲显存，加载后另检查 1,024 MiB 推理预算及 768 MiB 桌面余量。RTX 20 系列暂用 CPU。不会更新系统驱动。

模型来自 [PixAI Labs 固定修订](https://huggingface.co/pixai-labs/pixai-tagger-v1.0/tree/9fe10addf9326e292da8a85a98ea74cd91b41771)，许可为 Apache-2.0。

从 0.2.22 升级时，请按维护提示将图库从 0046 升级到 0047。升级前请保留可恢复的图库备份。旧程序无法直接读取 0047，回退程序时需要同时恢复兼容的图库副本。首次升级到 0046 会保留已有的人物距离方阵，后续精确扫描追加距离行。返回 0045 需要恢复升级前的备份。

备份与恢复会检查人物距离数据的类型、长度和覆盖范围。图库返回时可定位回退图片，人物分组加载下一页失败后可保留已加载内容并重试。

### 合集与整理

已有 digiKam 图库时，可以在 **合集** 预览目录映射，把配置导入选定的 PVI 合集。已核实且未变化的图片直接关联，新增、变化或身份存疑的文件再定向核验。标签预测和人脸扫描仍可按合集分别开启。

| 已有资料         | 在 PVI 中如何使用                                                                                                                       |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| digiKam 缩略图   | 开启复用后，后台也会分批匹配已入库的图片。缓存验证通过后切换引用，并从待压缩清单排除命中项。                                            |
| 标签、星级与说明 | digiKam 普通标签可按层级检索，与 WD、PixAI 的预测分别保留来源。详情可查看来源说明。星级默认继承，手动改分后采用个人评分，收藏独立保存。 |

Windows 上复用 digiKam 的 PGF 缩略图需要单独构建解码器。可用 [构建脚本](https://github.com/Reinero/Vistara-personal-visual-intelligence-public/blob/ef8e9e99a2f58a1c13b9d707ebe2fc271462e5f3/scripts/build_digikam_pgf_decoder.ps1) 从 digiKam 源码编译，在配置的 `[digikam]` 段指定缩略图数据库和 `pgf_decoder` 路径。

F11 全屏会预读前后图片，翻页时保留当前画面直到目标首帧就绪。人物扫描在任务卡和日志中显示准备、检测、聚类和写入阶段。扫描准备可复用已核验哈希，历史入库回执会标出当前仍可重试的数量。

文件夹、标签、人物和我的共用图库来源选择器。可全选已启用的合集，也可右键排除合集或子目录。系统日志的播放与暂停按钮控制后台队列，人物扫描可在重启后从新版逐图检查点继续。

在 **合集 → 图库数据位置** 可以把数据库、缓存和暂存迁往新的数据根目录。迁移先复制并校验再切换，原库副本保留。已有后台任务时先暂停，迁移完可继续逐图检查点。已配置合集和最近合集操作默认展开，可按标题收起。

在 **我的 → 已评分图片** 点第几颗星，就把图片改为几分。星星在原卡片上更新，可以接着浏览。入库失败的图片后来成功登记时，**日志 → 已解决** 可以查到对应记录。

移除合集时先预览影响范围，确认后由后台处理。等待期间如果新增了会被清理的图片或个人数据，任务会提示重新确认，磁盘原图保留。

## PSD 交互预览

右键 PSD 图片选择「PSD 交互式预览」。图层检查器可展开组、切换显隐、调整预览不透明度或独览图层。点眼睛会切到图层合成，新的清晰画面就绪后才替换旧帧。支持全屏。普通详情和 F11 共用 PSD 内嵌的高清合成图。支持分区的文件放大后按视野读取原生像素。图层调整只用于当前预览会话。

![PSD 图层检查器中的合成画面、图层组与显隐控制](docs/visuals/readme/psd-layers.jpg)

## 界面预览

![](docs/visuals/readme/home-preview.png)

| 图片详情                                                                                                          |
| ----------------------------------------------------------------------------------------------------------------- |
| [![适屏看图、底片条和人物及标签信息栏](docs/visuals/readme/detail-tags.jpg)](docs/visuals/readme/detail-tags.jpg) |

首页与标签工作区沿用 0.2.0 的示例图库截图。图片详情与下方人物功能使用实机截图。

### 人物组与整理新人

[![已保存人物组的人脸视图与组内头像](docs/visuals/readme/people-faces.jpg)](docs/visuals/readme/people-faces.jpg)

![已保存人物组的人脸视图与组内原图](docs/visuals/readme/people1.png)
在 **聚类分布** 先看有哪些候选组，再打开其中一组比对头像。确认归属后，可以为人物组命名。

| 聚类分布                                                                                                    | 候选组内的头像                                                                                                |
| ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| [![多个候选组的人脸分布](docs/visuals/readme/people-clusters.jpg)](docs/visuals/readme/people-clusters.jpg) | [![单个候选组的九张头像](docs/visuals/readme/people-candidate.jpg)](docs/visuals/readme/people-candidate.jpg) |

![整理新人中的候选比较和归组确认](docs/visuals/readme/public/people.png)

从已保存组查看组内人脸，也可以在「整理新人」比较候选和改变目标组。归组结果在确认时写入图库。

## 外部 Agent 接入

Vistara-pvi 提供只读 Streamable HTTP MCP 接口。支持该协议的 Agent 可使用地址和凭据接入授权的图库，列出合集、解析标签名、搜索、核对图片信息和取得原文件。在 Windows 托盘的 **后台状态与任务** 中可按图库开启，默认关闭。

以 **AuraBot** 为例，独立安装接入模块后，在 DSH Web 扩展 **pvi · Vistara 图库** （向DSH说做扩展）中填入 MCP 地址和该图库凭据。在 Windows Docker Desktop 环境下，容器使用 `http://host.docker.internal:47861/mcp`。QQ 工具沿用 AuraBot 的群聊与私聊白名单，发送原文件需启用 AuraBot 的发文件功能。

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
    E --> F["桌面与 Web 界面"]
    E --> G["CLI"]
    E --> H["授权后可用的外部 MCP"]
```

后台按哈希复用相同内容的资产，并生成浏览用缩略图。WD SwinV2 和可选的 PixAI 提供标签预测。动漫人物检测与相似度聚类使用 DeepGHS 和 CCIP。桌面与浏览器共用同一个本地后台。

## 从源码运行

<details>
<summary>Windows 源码安装与仅浏览模式</summary>

```powershell
git clone https://github.com/Reinero/Vistara-personal-visual-intelligence-public.git
cd Vistara-personal-visual-intelligence-public
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_windows.ps1 -Launch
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

| 来源文件                                                                                                                                                   | 相对保存路径                        |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------- |
| [动漫脸检测 v1.4_s](https://huggingface.co/deepghs/anime_face_detection/blob/784dc4c0bb692351ddcdbe6131a050b17d3025d5/face_detect_v1.4_s/model.onnx)       | `face_detect_v1.4_s/model.onnx`     |
| [动漫人物检测 v1.3_s](https://huggingface.co/deepghs/anime_person_detection/blob/e39c744c22432ad01f91dd254fe2b02c8d878b8c/person_detect_v1.3_s/model.onnx) | `anime_person_detection/model.onnx` |
| [CCIP 特征模型](https://huggingface.co/deepghs/ccip_onnx/blob/eb2acdd29af1703388d3d0c04221add322bc9110/ccip-caformer-24-randaug-pruned/model_feat.onnx)    | `ccip_onnx/model_feat.onnx`         |
| [CCIP 距离模型](https://huggingface.co/deepghs/ccip_onnx/blob/eb2acdd29af1703388d3d0c04221add322bc9110/ccip-caformer-24-randaug-pruned/model_metrics.onnx) | `ccip_onnx/model_metrics.onnx`      |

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

从左栏 **人物** 扫描小合集。在人脸视图查看候选，或打开 **整理新人** 比较候选后批量确认。遮挡、画风变化或长相相似的角色会影响检测和分组。

</details>

## 开发与维护

```powershell
uv sync --locked --python 3.11
uv run pvi --help
uv run pvi agent --help
uv run pytest tests/test_api.py tests/test_people_home.py
```

前端源代码与构建脚本在 [apps/client](apps/client/)，应用加载 [services/webui/public](services/webui/public/) 中的静态资源。前端重建使用 Node.js 和 npm，Windows 安装包可用 `.\scripts\build_windows_release.ps1` 从已提交源码构建。

本地配置参见 [示例配置](configs/local.example.toml)。从源码使用 stdio MCP 时用 `uv sync --locked --extra agent` 安装可选依赖；同时使用 WD 时加上 `--extra tagger`。启动 PVI 后用 `uv run --no-sync pvi agent connection --config <配置文件>` 获取连接配置。

## 许可证

PVI 项目代码采用 [GPL-3.0-only](LICENSE)。正式客户端修改自 [Szurubooru](https://github.com/rr-/szurubooru) 的 `2c4686b81c0787aa5bb6666e4fd3886a89af8705`，PVI 版加入了本地合集、浏览、标签和人物功能，改动整理于 2026-11-28，源代码与构建入口见上文。上游许可证保留在 [客户端源码](apps/client/LICENSE.md) 和 [静态资源](services/webui/public/LICENSE.md) 中。内置 PixAI 适配涉及的上游代码及其 Apache-2.0 许可另见 [PixAI 来源说明](pvi_core/vision/adapters/NOTICE.pixai.md)。

## 致谢

感谢每一位无私分享代码、模型、文档和经验的开源贡献者。
