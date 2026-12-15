# pure

Ubuntu 24.04 / 26.04 個人工具、Suckless Catppuccin Mocha AI tmux 工作台與錄影主機一鍵建置／系統優化腳本。

## 內容
- `pkg.txt`：常用 CLI／開發工具（`neovim`、`tmux`、`ripgrep`、`fd-find`、`bat`、`fzf`、`zoxide`、`git-delta`、`htop`、`xclip`、`trash-cli`、`ffmpeg`、`go`、`cargo`、`nvme-cli`、`smartmontools`、`chrony` 等）。
- `launch.sh`：一鍵安裝工具、建立 `fd`/`bat` 連結、套用 SSD `noatime`、`vm.swappiness=10`、`vm.dirty_*`、`journald 200M`、CPU `performance` 調校、同步 `coo/` 與 `coo/debian/` 設定，並自動安裝 TPM 核心外掛。
- `coo/debian/` 與 `coo/bin/`：Suckless Catppuccin Mocha AI `tmux` 工作台（`tmux.conf`、`tmux-hub`、`tmux-ai-engine.py`、`tmux-mcp.py`、`chief-discord.py`、`chief-guard`、`sync-agent-rules.sh`、`assistant-brief.md`、`bashrc` 與 `chief-watch`）：
  - `Alt+s`：28/72 即時自動刷新（`fzf --listen`）專案與視窗導覽 Hub，純 nvim 鍵位（`j/k/l/h/q/Alt+s/i/J/K/y/m/f/u`）＋滑鼠直捲。
  - `Alt+a`：浮動鎖定版 Chief of Staff（`chief-popup`），再按一次 `Alt+a` 秒關。
  - `Alt+1`–`Alt+9`：直接切換分頁。
  - 內建自動安裝 TPM 外掛：`tpm`、`tmux-resurrect`、`tmux-continuum`（每 15 分鐘自動存快照與重開機還原）。
  - **Discord 原生指令橋接（`chief-discord.py` + `chief-discord.service`）**：雙向收發文字／圖片／語音、免 LLM 即時 bang 指令（`!ping`、`!tabs`、`!fleet`、`!health` 等）、Emoji 反應、`👀` 已讀與持續輸入中提示、以及原生互動按鈕（Buttons）與 Modal 彈窗。
- `coo/gemini/plugins/syuan-core/` 與 `coo/debian/sync-agent-rules.sh`：全域 AI Agent 規則單一真理來源（SSOT，`AGENTS.md`）。透過 `./launch.sh --dotfiles` 或 `sync-agent-rules.sh` 一鍵把 Antigravity/Gemini（`~/.gemini/config/plugins/syuan-core/rules/AGENTS.md`）、Claude Code（`~/.claude/CLAUDE.md`、`~/CLAUDE.md`）與 Codex（`~/.codex/AGENTS.md`）統一 symlink 指向本 repo 主檔，並以 `--check` 驗證零飄移（不產生 `~/.gemini/GEMINI.md` 避免重複注入）。
- `coo/`：其餘個人終端、alacritty、`.gitconfig`、NvChad 與字型設定檔。
- `coo/windows/`：Windows 11 一鍵建置與桌面配置（`setup.ps1` 總入口、`alacritty.toml` Catppuccin Mocha 無邊框設定、`install-altsnap.ps1` 免管理員安裝官方 `RamonUnch/AltSnap` 並綁定 Win 鍵）。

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

## Windows 11 一鍵建置（任何新機直接套用）

一次完成 **Alacritty（無邊框 Catppuccin Mocha + 直連 SSH）＋ Cascadia Mono 字體 ＋ 官方 AltSnap（免管理員、開機自啟）**，全部冪等、不彈 UAC、遇 `winget` 不可用自動改抓官方 GitHub Portable 版。

- **遠端一行直接安裝（任何新 Windows 11，免先 clone）**：
  ```powershell
  irm https://raw.githubusercontent.com/ssyuand/pure/main/coo/windows/setup.ps1 | iex
  ```
- **本地 clone 執行（可自訂參數）**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1
  # 自訂目標主機或保留視窗邊框：
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1 -SshHost 192.168.10.2 -SshUser syuan
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\setup.ps1 -FullDecorations
  ```
- **單獨安裝／更新 AltSnap（[`RamonUnch/AltSnap`](https://github.com/RamonUnch/AltSnap)）**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\coo\windows\install-altsnap.ps1
  ```
- **無邊框操作與防衝突鍵位設計**：
  - **`Win + 左鍵`** 拖曳視窗、**`Win + 右鍵`** 縮放視窗、**`Win + 方向鍵`** 貼齊螢幕（刻意改綁 `Win` 鍵 `Hotkeys=5B 5C`，徹底避免與 tmux 的 `Alt+s` / `Alt+a` / `Alt+1..9` 衝突）。
  - 自動套用 `AutoFocus=1`（拖曳無邊框 Alacritty 後自動聚焦）與 `Killkeys=09 2E 20`（放行 `Win+Tab` / `Del` / `Win+Space` 切輸入法）。
  - `alacritty.toml` 已停用預設 `Ctrl+Shift+Space`（Vi Mode），避免台灣微軟注音按 `Ctrl+Space` 切中英時誤觸而鎖死輸入。
  - 內建常用快捷鍵：`Ctrl+Shift+P` 開本機 PowerShell、`Ctrl+Shift+N` 開新視窗、`F11` 切換全螢幕。
