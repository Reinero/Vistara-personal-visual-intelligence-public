# Vistara-pvi

[![Public CI](https://github.com/Reinero/personal-visual-intelligence-public/actions/workflows/public-verify.yml/badge.svg?branch=main)](https://github.com/Reinero/personal-visual-intelligence-public/actions/workflows/public-verify.yml)

本地优先的 Windows 图片浏览与整理工具。此源码包对应的开发修订见 SOURCE-REVISION.txt，文件摘要见 SOURCE-SHA256SUMS。正式分发的安装包及源码包须与发布记录的 SHA256SUMS 相符。

## v0.2.19 · Early Access

[下载 Windows x64 安装包](https://github.com/Reinero/personal-visual-intelligence-public/releases/download/v0.2.19/PVI-0.2.19-windows-x64-setup.exe) · [版本说明、对应源码及 SHA-256](https://github.com/Reinero/personal-visual-intelligence-public/releases/tag/v0.2.19)

本版支持原图剪切、复制与粘贴，改进全屏预览控件、人物聚类显隐筛选和合集后台清理。

## 开发与维护

使用 .python-version 与 uv.lock 安装 Python 环境。Web 与桌面共用 apps/client 源码，Windows 上从仓库根执行 `pwsh -File apps/client/build.ps1 -Install` 重建静态资源。源码构建所需的宿主、锁文件、安装器代码与第三方许可随包提供。

基于 Szurubooru 客户端 2c4686b81c0787aa5bb6666e4fd3886a89af8705，许可见 apps/client/LICENSE.md；PixAI 适配的来源和许可在 pvi_core/vision/adapters 中。项目许可见 LICENSE。
