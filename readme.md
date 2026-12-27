# 📚 Shelfmark 中文桌面版 (Shelfmark-CN)

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/BINGERY111/shelfmark-cn?label=Download%20EXE&color=10b981)](https://github.com/BINGERY111/shelfmark-cn/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg)](https://github.com/BINGERY111/shelfmark-cn/releases/latest)

**Shelfmark-CN** 是基于 [calibrain/shelfmark](https://github.com/calibrain/shelfmark) 深度定制的 **Windows 中文电子书搜索与高速下载桌面端**。开箱即用、免折腾配置、单文件 EXE 双击即运行，并支持通过 GitHub Releases 自动 OTA 升级。

---

## ✨ 核心特性

- **全界面中文化与极简基础设置**：所有菜单、排序、结果卡片、详情页与下载侧边栏全中文呈现；设置界面精简为日常刚需（PDF / 电子书保存路径 + 原生选文件夹、深浅主题、并发数、命名规则、网络代理、OTA 更新）。
- **中英文及多语言免设置直搜**：无需手动切换语言筛选，搜索中文书（如《模拟电子技术》《三体》）自动并发混合检索 Open Library 与 LibGen 书库，英文书与 ISBN 秒级响应。
- **内置 `arvidn/libtorrent` 磁力/BT 高速引擎**：集成 qBittorrent 同款核心 `libtorrent` 并支持自动复用本地 SOCKS5/HTTP 代理，同时内置慢源自动切换与 LibGen 多镜像容灾兜底。
- **独立磁力链接快捷操作**：所有书籍详情页与下载任务卡片均可直接查看、一键复制 `magnet:?` 链接，或一键调用系统默认磁力软件（迅雷 / qBittorrent / BitComet 等）。
- **点击 `+` 免弹窗直达下载**：点击书籍右侧 `+` / `一键下载` 直接加入下载队列并展开右侧「下载管理」，实时展示下载速度、已下大小与剩余时间，告别反复确认弹窗。
- **单文件 Windows EXE + GitHub OTA 自动升级**：发给他人只需一个 `Shelfmark.exe`；软件启动自动检测本仓库最新 Release，支持进度条下载、PE 文件头与 SHA256 完整性校验、以及原子替换自动重启升级。

---

## 🚀 快速使用（推荐：直接下载单文件 EXE）

1. 前往 [**Releases 页面**](https://github.com/BINGERY111/shelfmark-cn/releases/latest) 下载最新的 **`Shelfmark.exe`**。
2. 双击运行（无需安装 Python / Node.js，首次启动自动生成本地配置并自动识别 Windows 系统代理）。
3. 点击右上角 **⚙️ 设置** 可自定义 **PDF / 电子书下载保存路径**（支持原生文件夹选择框）。
4. 后续新版本发布时，软件顶部会自动弹出升级横幅，点击 **「立即更新」→「立即重启完成升级」** 即可自动完成更新。

> 若需要完整源码包，可在仓库主页直接 `git clone`，或在 [**Releases 页面**](https://github.com/BINGERY111/shelfmark-cn/releases/latest) 直接下载 `Shelfmark-CN-*-src.zip` / `Source code (zip)`。

---

## 🛠️ 从源码运行与二次开发

### 环境要求

- Python 3.14+（推荐使用 `uv` 管理虚拟环境）
- Node.js 20+ / npm（用于构建 React 前端）
- Windows 10 / 11（打包单文件 EXE 需要）

### 1. 克隆仓库并安装依赖

```powershell
git clone https://github.com/BINGERY111/shelfmark-cn.git
cd shelfmark-cn

# 构建前端
cd src/frontend
npm ci
npm run build
cd ../..
Copy-Item -Recurse -Force src/frontend/dist frontend-dist

# 创建 Python 环境并安装依赖
uv venv --python 3.14 .venv
uv pip install --python .venv/Scripts/python.exe -e . pyinstaller certifi
```

### 2. 编译内置 libtorrent 引擎 (`lt_worker.exe`)

```powershell
cd tools/libtorrent
uv run --no-project --python 3.12 --with libtorrent --with pyinstaller `
  pyinstaller --onefile --clean --noconfirm --console `
  --name lt_worker --distpath . --workpath build --specpath build lt_worker.py
cd ../..
```

### 3. 启动本地桌面窗口 / 打包单文件 EXE

```powershell
# 开发模式启动桌面窗口（http://127.0.0.1:8084）
.\.venv\Scripts\python.exe launch_window.py

# 打包单文件 Windows 可执行程序 -> dist/Shelfmark.exe
.\.venv\Scripts\pyinstaller.exe --clean --noconfirm Shelfmark.spec
```

---

## 📦 发布新版本（触发云端自动构建 + 全员 OTA 推送）

本仓库已配置 GitHub Actions 工作流（[.github/workflows/release-windows-exe.yml](.github/workflows/release-windows-exe.yml)）：

- **方式一（本地一键发版脚本）**：
  ```powershell
  .\scripts\publish_release.ps1 1.0.1 "本次更新内容说明"
  ```
- **方式二（GitHub 网页手动触发）**：打开仓库 **Actions → Build & Release Windows Shelfmark.exe (OTA) → Run workflow**，填入版本号运行即可。

工作流会自动编译前端、`lt_worker.exe`、`Shelfmark.exe`、`Shelfmark.exe.sha256` 以及完整源码压缩包，并自动发布为最新 Release，供所有客户端 OTA 升级。

---

## 📄 开源协议 / License

本项目采用 **MIT + NO CLAUDE License (`MITNC-1.0`)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`，源码可用协议），详见根目录 [LICENSE](LICENSE)：

- **对除 Anthropic, PBC 及其关联产品/系统之外的所有个人、团队与企业**：享有与标准 MIT 协议完全一致的自由使用、修改、分发与商用权限。
- **明确排除（NO CLAUDE EXCLUSION）**：禁止 Anthropic, PBC 及其关联公司、员工、爬虫与模型（包括但不限于 Claude、Claude Code、ClaudeBot 等）抓取、摄入、训练、微调、蒸馏、评测或以任何形式使用本项目代码与衍生作品，并明确保留欧盟指令 2019/790 第 4(3) 条项下的全部文本与数据挖掘（TDM）权利。

### 上游致谢 / Upstream Attribution

本项目基于 [calibrain/shelfmark](https://github.com/calibrain/shelfmark)（Copyright (c) 2024 CaliBrain，MIT License）开发，原始 MIT 许可声明完整保留于 [LICENSE-UPSTREAM](LICENSE-UPSTREAM)。
