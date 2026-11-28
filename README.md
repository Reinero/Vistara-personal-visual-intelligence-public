# Personal Visual Intelligence

Personal Visual Intelligence（PVI）是面向个人插画收藏的本地图库管理器。用浏览器浏览本机图片，在同一个工作区导入合集、搜索标签并整理人物。桌面入口会启动本机服务并打开默认浏览器。

## 功能

- **Setting** 登记本机文件夹。后台入库，按内容去重，可在界面查看进度。
- **Home** 浏览缩略图和原图，组合文件属性、目录、标签和人物筛选，也可收藏和评分。
- **Home → 标签** 按合集或子目录运行已配置的本地打标模型，并在词表中维护中文候选词和别名。
- **Home → 人物** 扫描已选合集、查看聚类并为人物组命名。人物扫描需要单独配置本地模型。
- **CLI、OpenAPI 和 MCP** 提供本机维护、图库查询和自动化入口。

## 在 Windows 上运行

安装 Python 3.11 和 [uv](https://docs.astral.sh/uv/)。在 PowerShell 中克隆仓库、安装依赖并启动：

```powershell
git clone https://github.com/Reinero/personal-visual-intelligence-public.git
cd personal-visual-intelligence-public
uv sync --locked --python 3.11 --no-dev
uv run --no-sync python .
```

安装依赖后也可以双击 `PVI.pyw`。首次启动会创建本地目录，默认数据位置为 `%LOCALAPPDATA%/PVI`。在 **Setting** 添加图片文件夹，等待入库后回到 **Home** 浏览。已有图库可以用 `uv run --no-sync python . --config <配置文件>` 打开，遇到数据库升级时按界面提示确认备份和迁移。

仓库已包含可运行的前端静态资源。基础浏览无需模型权重。

## 开发与维护

```powershell
uv sync --locked --python 3.11
uv run pvi --help
uv run pvi agent --help
uv run pytest tests/test_project_home.py tests/test_szuru_delivery.py
```

正式客户端基于 Szurubooru。适配源和构建脚本位于 [apps/szuru-preview](apps/szuru-preview/)，产物位于 [services/webui/public](services/webui/public/)。如需重新构建，请安装 Node.js 和 npm，再用 PowerShell 执行 `./apps/szuru-preview/build.ps1 -Checkout <Szurubooru 源码目录>`，脚本会固定上游版本。

本地配置示例见 [configs/local.example.toml](configs/local.example.toml)。需要接入 MCP 客户端时，安装可选依赖（`uv sync --locked --extra agent`），启动 PVI 后使用 `uv run pvi agent connection --config <配置文件>` 获取连接配置。

## 许可证

PVI 项目代码采用 [GPL-3.0-only](LICENSE)。正式客户端修改自 [Szurubooru](https://github.com/rr-/szurubooru) 的 `2c4686b81c0787aa5bb6666e4fd3886a89af8705`，PVI 版加入了本地合集、浏览、标签和人物功能，改动整理于 2026-11-28，源代码与构建入口见上文。上游许可证保留在 [客户端源码](apps/szuru-preview/LICENSE.md) 和 [静态资源](services/webui/public/LICENSE.md) 中。内置 PixAI 适配涉及的上游代码及其 Apache-2.0 许可另见 [PixAI 来源说明](pvi_core/vision/adapters/NOTICE.pixai.md)。
