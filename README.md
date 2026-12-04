# Vistara-pvi

[![Public CI](https://github.com/Reinero/personal-visual-intelligence-public/actions/workflows/public-verify.yml/badge.svg?branch=main)](https://github.com/Reinero/personal-visual-intelligence-public/actions/workflows/public-verify.yml)

本地优先的 Windows 图片浏览与整理工具。此源码包对应的开发修订见 SOURCE-REVISION.txt，文件摘要见 SOURCE-SHA256SUMS。正式分发的安装包及源码包须与发布记录的 SHA256SUMS 相符。

## 开发与维护

使用 .python-version 与 uv.lock 安装 Python 环境。Web 与桌面共用 apps/client 源码，Windows 上从仓库根执行 `pwsh -File apps/client/build.ps1 -Install` 重建静态资源。源码构建所需的宿主、锁文件、安装器代码与第三方许可随包提供。

基于 Szurubooru 客户端 2c4686b81c0787aa5bb6666e4fd3886a89af8705，许可见 apps/client/LICENSE.md；PixAI 适配的来源和许可在 pvi_core/vision/adapters 中。项目许可见 LICENSE。
