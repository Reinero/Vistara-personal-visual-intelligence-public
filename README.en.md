<p align="center"><a href="./README.md" lang="zh-CN">中文</a> · <strong>ENGLISH</strong></p>

<p align="center"><img src="prototype/tauri/icons/readme-app-icon.png" width="72" alt="Vistara-pvi app icon"></p>

<h1 align="center">Vistara-pvi</h1>

<p align="center">A local-first Windows library for personal illustration collections. Find images by folder, tag, or character. WD SwinV2 and optional PixAI predict tags on your device, and face detection helps group illustrations of the same character.</p>

<p align="center">
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/releases/download/v0.3.4/PVI-0.3.4-windows-x64-setup.exe"><img src="https://img.shields.io/badge/Download-Windows_11_x64-0078D4" alt="Download the Windows 11 x64 installer"></a>
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/releases/tag/v0.3.4"><img src="https://img.shields.io/badge/Stable-v0.3.4-8250DF" alt="v0.3.4 release notes, source, and SHA-256"></a>
  <a href="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/actions/workflows/public-verify.yml"><img src="https://github.com/Reinero/Vistara-personal-visual-intelligence-public/actions/workflows/public-verify.yml/badge.svg?branch=main" alt="Public CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0--only-0969DA" alt="GPL-3.0-only license"></a>
</p>

<p align="center">
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/?lang=en#overview"><img src="docs/visuals/readme/showcase-banner.png" width="900" alt="Vistara Showcase with an interactive synthetic illustration library"></a>
</p>

<p align="center">
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/?lang=en#overview">Overview</a> ·
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/?lang=en#demo">Interactive Demo</a> ·
  <a href="https://reinero.github.io/Vistara-personal-visual-intelligence-public/?lang=en#engineering">Engineering</a>
</p>

## Quick start

1. Download the Windows 11 x64 installer above. First-time installation needs internet access to set up Python, WebView2, and the models. The release page provides notes, the matching source archive, and SHA-256 checksums.
2. From the Start menu, open **Vistara-pvi** for the desktop app or **Vistara-pvi Web** to use the same local library in your browser.
3. Add a local image folder under **Collections (合集)**. Enable automatic tagging and face scanning separately, or start a backfill manually.

New libraries created by the installer store data under **library-data** in the installation directory. Existing libraries keep their configuration. The Start menu maintenance tool supports rollback and uninstallation. This README and the Showcase have English editions. The installed client currently uses Chinese menu labels.

## v0.3.5 Stable candidate · Import and recovery

The download above still points to v0.3.4. The candidate imports and fits some single-scan baseline JPEGs above 400 and up to 600 megapixels. New failure records distinguish truncated PNGs, PNG checksum errors and truncated JPEGs. Earlier records are preserved.

### FAQ

**Is ImageMagick required?** Ordinary JPEG and PNG files work without it. For oversized images, install ImageMagick 7 for Windows x64 from the [official download page](https://imagemagick.org/download/). Run `magick -version` from the account that launches Vistara, check for JPEG and PNG support, exit Vistara from the tray and reopen it. Setup does not bundle or download this tool or change PATH for it. Use trusted installation directories only.

**How do I retry?** In Logs, open the latest import failure group and select the group-only retry action. A missing decoder appears under format issues. Older records may initially show a size limit. The button requires a completed scan, recorded paths and a current operation. Restore damaged files from a trusted copy before retrying. The optional recovery utility can save intact rows of supported PNG files separately outside the library. Review them manually and keep the original.

**Can I use original size or AI?** Import and fit previews do not guarantee original-size viewing, WD or PixAI tags, or face detection. These operations retain their own limits. If necessary, save a smaller separate copy. Progressive, complex or damaged JPEGs are outside this extension.

## Release status and upgrades

The installer above is **v0.3.4 Stable**. Check [GitHub Releases](https://github.com/Reinero/Vistara-personal-visual-intelligence-public/releases) for published installers and checksums.

Version 0.3.4 improves collection backfills and result reuse, adds local timestamps and model, device, and batch details to logs, and strengthens local model weight verification and temporary-file cleanup.

This release also fixes the Windows icon on first launch, improves navigation and filtered browsing, and reuses verified previews for large images and PSD files. The first advanced search after launch and cold disk reads can still take several seconds. You can upgrade directly from v0.3.2.

For upgrade and rollback instructions, including the migration from library format 0046 to 0047, see the [Chinese README](./README.md). v0.3.2 and v0.3.4 use library format 0047.

## Core workflows

| Area | What you can do |
| --- | --- |
| **Collections and folders** | Add directories, track import and scan progress, rename collections, and filter by collections or subfolders. |
| **Image viewer and My Library** | Zoom and pan, browse the filmstrip, save favorites, rate images, and add them to curated sets. |
| **Tags** | Run local tagging per collection, combine published tags in search, and maintain Chinese tag suggestions and aliases. |
| **Characters** | Scan illustrated faces, compare source images and clusters, then confirm or undo group assignments in batches. Expand saved groups using selected reference faces or the entire group. |
| **Storage** | Review thumbnails, previews, and tag data. Clean up derived data or missing image entries per collection. Removing a collection preserves the original files. |

Collections sync folder changes in the background. The system log shows task, index, and cleanup activity. Supported scans can resume from per-image checkpoints. Existing digiKam users can review folder mappings, import hierarchical tags and ratings, and reuse verified thumbnails. Reusing PGF thumbnails on Windows requires the decoder described in the [Chinese README](./README.md).

### Model setup and face scanning

The Windows installer includes Faiss and can download WD and character models. WD works independently of PixAI. To add PixAI, use Setup or **Vistara-pvi AI Components** in the Start menu. Setup verifies real predictions before registering a device. Options include automatic selection, CPU compatibility, and supported NVIDIA GPUs. See the [Chinese model setup guide](./README.md#人物索引与图库) for hardware requirements and compatibility details.

On the tested RTX 5080 sample of 64 images, median steady-state throughput rose from **282.37 to 477.14 images/minute**, and batch time including startup fell from **15.27 to 11.88 seconds**. The benchmark covers face detection and feature extraction. It also reports CPU fallback and checkpoint reuse. See the [test conditions and limits](docs/People-GPU-Benchmark.md).

### PSD previews

Right-click a PSD to open the interactive preview. Expand layer groups, toggle visibility, isolate a layer, or adjust its preview opacity. Layer adjustments apply to the current preview session.

![PSD layer inspector and visibility controls](docs/visuals/readme/psd-layers.jpg)

## Screenshots

![Home and tag workspace using the 0.2.0 sample library](docs/visuals/readme/home-preview.png)

[![Image viewer with filmstrip and character and tag details](docs/visuals/readme/detail-tags.jpg)](docs/visuals/readme/detail-tags.jpg)

![Candidate comparison and character group assignment](docs/visuals/readme/public/people.png)

## Architecture and external agents

The scanner hashes file contents, reuses identical assets, and generates thumbnails and previews. SQLite stores library records and indexes. WD SwinV2 and optional PixAI predict tags. DeepGHS and CCIP support anime face detection and similarity grouping. The desktop and browser interfaces share the local FastAPI service.

Vistara-pvi exposes a **read-only Streamable HTTP MCP** interface. Authorized clients can list collections, resolve tags, search, inspect image metadata, and retrieve originals. Enable it for a library under **Background Status and Tasks (后台状态与任务)** in the Windows tray. It is off by default.

## Run from source

For browsing and organizing with Python 3.11 and [uv](https://docs.astral.sh/uv/), clone the repository and run:

~~~powershell
git clone https://github.com/Reinero/Vistara-personal-visual-intelligence-public.git
cd Vistara-personal-visual-intelligence-public
uv sync --locked --python 3.11 --no-dev
uv run --no-sync python .
~~~

You can also launch **Vistara-pvi.pyw**. Source installations default to **%LOCALAPPDATA%/PVI**. Use **--config <file>** to open an existing library. See the [Chinese source setup guide](./README.md#从源码运行) for the Windows installer script and pinned model setup.

The client source and build scripts live in [apps/client](apps/client/), and built assets are served from [services/webui/public](services/webui/public/). See the [local configuration example](configs/local.example.toml) and run **uv run pvi --help** or **uv run pvi agent --help** after the development dependencies are installed.

## License and acknowledgments

Vistara-pvi code is licensed under [GPL-3.0-only](LICENSE). The client is based on [Szurubooru](https://github.com/rr-/szurubooru) at revision **2c4686b81c0787aa5bb6666e4fd3886a89af8705**. Upstream notices are in the [client source](apps/client/LICENSE.md) and [built assets](services/webui/public/LICENSE.md). The [PixAI notice](pvi_core/vision/adapters/NOTICE.pixai.md) describes upstream Apache-2.0 code. Showcase artwork has [separate terms](apps/showcase/ARTWORK.txt).

Thanks to the open-source contributors who share their code, models, documentation, and experience.
