# pure

Ubuntu 24.04 / 26.04 個人工具、Suckless Catppuccin Mocha AI tmux 工作台與錄影主機一鍵建置／系統優化腳本。

## 內容
- `pkg.txt`：常用 CLI／開發工具（`neovim`、`tmux`、`ripgrep`、`fd-find`、`bat`、`fzf`、`zoxide`、`git-delta`、`htop`、`xclip`、`trash-cli`、`ffmpeg`、`go`、`cargo`、`nvme-cli`、`smartmontools`、`chrony` 等）。
- `launch.sh`：一鍵安裝工具、建立 `fd`/`bat` 連結、套用 SSD `noatime`、`vm.swappiness=10`、`vm.dirty_*`、`journald 200M`、CPU `performance` 調校、同步 `coo/` 與 `coo/debian/` 設定，並自動安裝 TPM 核心外掛。
- `coo/debian/` 與 `coo/bin/`：Suckless Catppuccin Mocha AI `tmux` 工作台（`tmux.conf`、`tmux-hub`、`tmux-ai-engine.py`、`tmux-mcp.py`、`assistant-brief.md`、`bashrc` 與 `chief-watch`）：
  - `Alt+s`：28/72 即時自動刷新（`fzf --listen`）專案與視窗導覽 Hub，純 nvim 鍵位（`j/k/l/h/q/Alt+s/i/J/K/y/m/f/u`）＋滑鼠直捲。
  - `Alt+a`：浮動鎖定版 Chief of Staff（`chief-popup`），再按一次 `Alt+a` 秒關。
  - `Alt+1`–`Alt+9`：直接切換分頁。
  - 內建自動安裝 TPM 外掛：`tpm`、`tmux-resurrect`、`tmux-continuum`（每 15 分鐘自動存快照與重開機還原）。
- `coo/`：其餘個人終端、alacritty、`.gitconfig`、NvChad 與字型設定檔。
- `coo/windows/`：Windows 11 桌面必備配置與腳本（`alacritty.toml` Catppuccin Mocha 無邊框設定、`install-altsnap.ps1` 免管理員安裝官方 `RamonUnch/AltSnap`）。

## 用法

```bash
git clone https://github.com/ssyuand/pure.git ~/pure
cd ~/pure

# 1. 在這台舊機先打包「不在 git 裡的機密與狀態」（DB、金鑰、auth、systemd 設定與 Chief 永久記憶）
./launch.sh --pack

# 2. 只安全備份 Chief 永久記憶（權限 600，絕不進 git）
./launch.sh --pack-memory

# 3. 只同步 Catppuccin AI tmux 工作台、bashrc 與 TPM 外掛（免 sudo）
./launch.sh --dotfiles

# 4. 新 Ubuntu 電腦一鍵安裝工具＋系統調校＋dotfiles（僅 CLI／伺服器）
./launch.sh

# 5. 含桌面工具（alacritty、fcitx5、字型、NvChad）
./launch.sh --desktop

# 6. 連同錄影主機（gs3 / gs3-web / netlogd / invariants）一起重建並還原狀態包
./launch.sh --recorder --bundle ~/comrouter-state-YYYYMMDD-HHMMSS.tar.gz
```

## Windows 11 桌面工具（無邊框終端必備）

- **AltSnap**（[`RamonUnch/AltSnap`](https://github.com/RamonUnch/AltSnap)）：搭配無邊框 Alacritty（`alacritty.toml` `[window]` 設 `decorations = "None"`），在視窗任何位置按 **`Alt + 左鍵`** 直接拖曳、**`Alt + 右鍵`** 縮放、**`Win + 方向鍵`** 貼齊螢幕。
  - **方式 A（免管理員、自動建開機自啟，推薦）**：
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1
    ```
  - **方式 B（winget）**：
    ```powershell
    winget install --id RamonUnch.AltSnap --accept-package-agreements --accept-source-agreements
    ```
