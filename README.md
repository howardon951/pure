# pure

Ubuntu 24.04 / 26.04 個人工具、Windows XP 風格 tmux 工作台與錄影主機一鍵建置／系統優化腳本（已從舊版 Arch `pacman` 更新為 Ubuntu `apt`）。

## 內容
- `pkg.txt`：常用 CLI／開發工具（`neovim`、`tmux`、`ripgrep`、`fd-find`、`bat`、`fzf`、`zoxide`、`git-delta`、`htop`、`xclip`、`trash-cli`、`ffmpeg`、`go`、`cargo`、`nvme-cli`、`smartmontools`、`chrony` 等）。
- `launch.sh`：一鍵安裝工具、建立 `fd`/`bat` 連結、套用 SSD `noatime`、`vm.swappiness=10`、`vm.dirty_*`、`journald 200M`、CPU `performance` 調校、同步 `coo/` 與 `coo/debian/` 設定，並自動安裝 TPM 與 tmux 外掛。
- `coo/debian/` 與 `coo/bin/`：Windows XP Luna Blue 風格 `tmux` 作業系統工作台（`tmux.conf`、`tmux-hub`、`bashrc`、`dialogrc`、相容包裝腳本與 `tmux-net-speed`）：
  - `❖ 開始功能表`（`Alt+S` / `Ctrl+B s` / 點左上）：統一瀏覽執行中工作區、專案入口與內建程式，含即時畫面預覽與 git 狀態。
  - `工作管理員`（`Ctrl+B i` / `Ctrl+B t` / 點右下工作列）：每 2 秒自動更新 CPU、RAM、磁碟、熱門程序、`[h]` 切進 `htop`。
  - `檔案總管`（`Ctrl+B f`）：`fd` + `bat` 預覽，`Enter` 用 `nvim` 開啟，`Ctrl-Y` 複製路徑。
  - `⌘ 系統控制台`（`Alt+P` / `Ctrl+B Space` / 點右上）：分割排版、工作區操作、外掛與快照集中入口。
  - 內建自動安裝 TPM 外掛：`tpm`、`tmux-resurrect`、`tmux-continuum`（每 15 分鐘自動存快照與重開機還原）、`extrakto`、`tmux-fzf-url`。
- `coo/`：其餘個人終端、alacritty、`.gitconfig`、NvChad 與字型設定檔。

## 用法

```bash
git clone https://github.com/ssyuand/pure.git ~/pure
cd ~/pure

# 1. 在這台舊機先打包「不在 git 裡的機密與狀態」（DB、金鑰、auth、systemd 設定）
./launch.sh --pack

# 2. 只同步 Windows XP tmux 工作台、bashrc 與 TPM 外掛（免 sudo）
./launch.sh --dotfiles

# 3. 新 Ubuntu 電腦一鍵安裝工具＋系統調校＋dotfiles（僅 CLI／伺服器）
./launch.sh

# 4. 含桌面工具（alacritty、fcitx5、字型、NvChad）
./launch.sh --desktop

# 5. 連同錄影主機（gs3 / gs3-web / netlogd / invariants）一起重建並還原狀態包
./launch.sh --recorder --bundle ~/comrouter-state-YYYYMMDD-HHMMSS.tar.gz
```
