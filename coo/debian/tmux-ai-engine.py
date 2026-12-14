#!/usr/bin/env python3
"""
Lightweight, zero-daemon AI agent engine for tmux (agy / claude / codex).
Features:
  - Accurate state detection: waiting / done (unread) / working / idle
  - Per-state elapsed timer (e.g., 42s, 3m12s)
  - One-shot non-intrusive toast alerts when background AI finishes or waits
  - Syncs @ai_status window option so window tabs show live state icons
  - Remote actions without switching panes: send / approve / cancel / jump
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time
import traceback

AI_CMDS = {"agy", "claude", "codex", "gemini", "opencode", "aider"}
STATE_FILE = f"/tmp/tmux-ai-state-{os.getuid()}.json"
LOG_DIR = os.path.join(os.path.expanduser("~"), ".local", "state", "tmux-ai")
ERROR_LOG = os.path.join(LOG_DIR, "errors.log")
MAX_LOG_BYTES = 1024 * 1024  # 1 MiB auto-rotation


def log_error(source, message, detail=""):
    """Append a structured error entry to ~/.local/state/tmux-ai/errors.log."""
    try:
        os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
        if os.path.exists(ERROR_LOG) and os.path.getsize(ERROR_LOG) >= MAX_LOG_BYTES:
            rot = ERROR_LOG + ".1"
            try:
                os.replace(ERROR_LOG, rot)
            except OSError:
                pass
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{ts}] [{source}] {message.strip()}\n"
        if detail:
            for ln in detail.rstrip().splitlines():
                entry += f"    {ln}\n"
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass


def _excepthook(exc_type, exc_value, exc_tb):
    tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    log_error("tmux-ai-engine", f"Unhandled {exc_type.__name__}: {exc_value}", tb)
    sys.__excepthook__(exc_type, exc_value, exc_tb)


sys.excepthook = _excepthook

SPINNER_RE = re.compile(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣷⣯⣟⡿⢿⣻⣽⣾]")
WORKING_RE = re.compile(
    r"(esc to cancel|ctrl\+c to interrupt|Running command\.\.\.|"
    r"Thinking\.\.\.|Working\.\.\.|Generating\.\.\.|Searching\.\.\.|"
    r"Reading\.\.\.|Editing\.\.\.|Planning\.\.\.)",
    re.IGNORECASE,
)
WAITING_RE = re.compile(
    r"(Allow once|Allow always|Do you want to proceed|Approve this|"
    r"Enter to select|↑/↓ to navigate|Select an option|Choose an option|"
    r"Press Enter to confirm|\[Y/n\]|\[y/N\]|\(y/n\))",
    re.IGNORECASE,
)
AI_CHROME_RE = re.compile(
    r"(\? for shortcuts|esc to cancel|Gemini \d|Claude Code|OpenAI Codex|Press Shift\+Tab to switch agent)",
    re.IGNORECASE,
)

SEPARATOR_CHARS = set("─━═-=_~·•╭╮╰╯┌┐└┘├┤┬┴┼│┃║ ")
ERROR_IGNORE_RE = re.compile(
    r"(no errors?|0 errors?|0 failed|0 failures?|without error|error-free|"
    r"errors\.log|clear-errors|cmd_errors|log_error|log_fail|避免誤報|"
    r"Traceback\s*/\s*Permission denied)",
    re.IGNORECASE,
)
ERROR_LINE_SKIP_PREFIXES = (
    ">", "❯", "$ ", "# ", "- ", "* ", "• ", "│", "╭", "╰", "┃", "║",
    "+", "def ", "class ", "if ", "elif ", "return ", "print(",
    "grep ", "rg ", "sed ", "awk ", "echo ", "cat ", "【",
)
ERROR_DETECT_RE = re.compile(
    r"(?:^Traceback \(most recent call last\):|"
    r"^fatal:\s+\S|:\s+fatal:\s+\S|"
    r"^npm ERR!|"
    r"^(?:FAIL|FAILED)\b(?:\s+\S|:\s*\S|\s*\()|"
    r"^(?:[A-Za-z_]*Error|Exception):\s+\S|"
    r"(?<![\"'=\w])Error:\s+\S|"
    r"(?<![\"'])\bPermission denied\b(?![\"'])|"
    r"(?<![\"'])\bcommand not found\b(?![\"'])|"
    r"(?<![\"'])\bSegmentation fault\b(?![\"']))"
)
STALLED_SECONDS = 300


AI_ICONS = {
    "agy": "✦",
    "gemini": "✦",
    "claude": "✻",
    "codex": "◎",
    "opencode": "◈",
    "aider": "◈",
}


def ai_icon_for(cmd):
    return AI_ICONS.get((cmd or "").strip().lower(), "✦")


def run_tmux(*args, log_fail=False, timeout=1.5):
    try:
        r = subprocess.run(
            ["tmux", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if log_fail and r.returncode != 0:
            err = (r.stderr or "").strip()
            if err and "no server running" not in err.lower():
                log_error("tmux-cmd", f"tmux {' '.join(args)} (rc={r.returncode})", err)
        return r.returncode, r.stdout
    except Exception as e:
        log_error("tmux-cmd", f"tmux {' '.join(args)} exception: {e}")
        return 1, ""


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"panes": {}, "windows": {}}


def save_state(state):
    tmp = f"{STATE_FILE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def fmt_elapsed(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def get_active_pane_ids():
    rc, out = run_tmux("list-clients", "-F", "#{pane_id}")
    if rc != 0:
        return set()
    return {ln.strip() for ln in out.splitlines() if ln.strip()}


def get_current_client_pane():
    rc, out = run_tmux("display-message", "-p", "#{pane_id}")
    return out.strip() if rc == 0 else ""


def is_ai_pane_fast(cmd, title, prev_known):
    c = (cmd or "").strip().lower()
    if c in AI_CMDS:
        return True
    t = (title or "").strip().lower()
    for name in ("agy", "antigravity", "claude", "codex"):
        if name in t:
            return True
    return prev_known


def classify_pane_output(text):
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    tail = "\n".join(lines[-8:])
    last_few = "\n".join(lines[-4:])

    if WORKING_RE.search(last_few) or SPINNER_RE.search(tail):
        return "working"
    if WAITING_RE.search(tail):
        return "waiting"
    return "idle"


def extract_snippet(text):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    cleaned = []
    for ln in lines:
        if set(ln) <= {"─", "━", "═", "-", "=", " "}:
            continue
        if ln in (">", "❯", "$") or ln.startswith("? for shortcuts") or ln.startswith("esc to cancel"):
            continue
        if "Gemini " in ln and "·" in ln and len(ln) < 60:
            continue
        cleaned.append(ln)
    if not cleaned:
        return ""
    s = cleaned[-1]
    return s[:64] + ("…" if len(s) > 64 else "")


def scan_all(notify=False):
    fmt = (
        "#{pane_id}\t#{window_id}\t#{session_name}\t#{window_index}\t#{window_name}\t"
        "#{pane_index}\t#{pane_current_command}\t#{pane_current_path}\t"
        "#{pane_title}\t#{session_attached}\t#{window_active}\t#{pane_active}"
    )
    rc, out = run_tmux("list-panes", "-a", "-F", fmt)
    if rc != 0:
        return []

    prev_state = load_state()
    prev_panes = prev_state.get("panes", {})
    prev_windows = prev_state.get("windows", {})
    active_panes = get_active_pane_ids()
    now = time.time()

    new_panes = {}
    win_best = {}  # window_id -> best status
    prio = {"waiting": 0, "done": 1, "working": 2, "idle": 3}
    results = []
    alerts = []

    all_window_ids = set()

    for ln in out.splitlines():
        parts = ln.split("\t")
        if len(parts) < 12:
            continue
        (
            pane_id,
            win_id,
            sess,
            win_idx,
            win_name,
            pane_idx,
            cmd,
            path,
            title,
            sess_att,
            win_act,
            pane_act,
        ) = parts[:12]

        if sess == "chief-popup":
            continue

        all_window_ids.add(win_id)
        prev = prev_panes.get(pane_id, {})
        if not is_ai_pane_fast(cmd, title, bool(prev)):
            continue

        rc_cap, cap = run_tmux("capture-pane", "-p", "-t", pane_id, "-S", "-18")
        if rc_cap != 0:
            continue

        # If matched only via prev_known (e.g. AI exited back to bash), verify AI chrome still exists
        if (cmd or "").strip().lower() not in AI_CMDS and not AI_CHROME_RE.search(cap):
            continue

        raw_status = classify_pane_output(cap)
        snippet = extract_snippet(cap)

        prev_status = prev.get("status", "idle")
        unread_done = bool(prev.get("unread_done", False))
        notified = bool(prev.get("notified", False))
        since = float(prev.get("since", now))

        if raw_status == "working":
            unread_done = False
            notified = False
            final_status = "working"
            if prev_status != "working":
                since = now
        elif raw_status == "waiting":
            unread_done = False
            final_status = "waiting"
            if prev_status != "waiting":
                since = now
                notified = False
            if notify and pane_id not in active_panes and not notified:
                alerts.append(f"▲ [{sess}] AI needs input (F4 to jump)")
                notified = True
        else:
            if pane_id in active_panes:
                unread_done = False
                notified = False
                final_status = "idle"
                if prev_status != "idle":
                    since = now
            elif prev_status == "working":
                unread_done = True
                final_status = "done"
                since = now
                if notify and not notified:
                    alerts.append(f"✓ [{sess}] AI finished (F4 to jump)")
                    notified = True
            else:
                final_status = "done" if unread_done else "idle"
                if prev_status != final_status:
                    since = now

        elapsed = now - since
        new_panes[pane_id] = {
            "status": final_status,
            "raw": raw_status,
            "unread_done": unread_done,
            "notified": notified,
            "since": since,
            "updated": now,
        }

        if win_id not in win_best or prio[final_status] < prio[win_best[win_id]]:
            win_best[win_id] = final_status

        resolved_cmd = cmd if (cmd or "").strip().lower() in AI_CMDS else "agy"
        results.append(
            {
                "pane_id": pane_id,
                "window_id": win_id,
                "session": sess,
                "window_index": win_idx,
                "window_name": win_name,
                "pane_index": pane_idx,
                "target": f"{sess}:{win_idx}.{pane_idx}",
                "cmd": resolved_cmd,
                "icon": ai_icon_for(resolved_cmd),
                "path": path,
                "status": final_status,
                "active": pane_id in active_panes,
                "elapsed": int(elapsed),
                "elapsed_str": fmt_elapsed(elapsed),
                "snippet": snippet,
            }
        )

    # Sync @ai_status window option only when changed (keeps status bar zero-overhead)
    new_windows = {}
    for wid in all_window_ids:
        st = win_best.get(wid, "")
        new_windows[wid] = st
        if prev_windows.get(wid, "") != st:
            if st:
                run_tmux("set-window-option", "-q", "-t", wid, "@ai_status", st)
            else:
                run_tmux("set-window-option", "-qu", "-t", wid, "@ai_status")

    save_state({"panes": new_panes, "windows": new_windows, "updated": now})

    if notify and alerts and active_panes:
        run_tmux("display-message", "-d", "3500", "  │  ".join(alerts[:2]))

    return results


def cmd_status():
    agents = scan_all(notify=True)
    if not agents:
        return

    waiting = sum(1 for a in agents if a["status"] == "waiting")
    done = sum(1 for a in agents if a["status"] == "done")
    working = sum(1 for a in agents if a["status"] == "working")
    idle = sum(1 for a in agents if a["status"] == "idle")

    parts = []
    if waiting:
        parts.append(f"#[bg=#f38ba8,fg=#11111b,bold] ▲ {waiting} WAIT ")
    if done:
        parts.append(f"#[bg=#a6e3a1,fg=#11111b,bold] ✓ {done} DONE ")
    if working:
        parts.append(f"#[bg=#fab387,fg=#11111b,bold] ◐ {working} RUN ")

    if parts:
        sys.stdout.write("#[range=user|ai_jump]" + "".join(parts) + "#[norange bg=#181825] ")
    else:
        sys.stdout.write(f"#[range=user|ai_hub fg=#cba6f7 bg=#313244] ✦ {idle} AI #[norange bg=#181825] ")


def cmd_jump():
    agents = scan_all(notify=False)
    if not agents:
        run_tmux("display-message", "No active AI sessions")
        return

    cur_pane = get_current_client_pane()
    priority = {"waiting": 0, "done": 1, "working": 2, "idle": 3}

    need = [a for a in agents if a["status"] in ("waiting", "done") and a["pane_id"] != cur_pane]
    if need:
        need.sort(key=lambda a: (priority[a["status"]], -a["elapsed"], a["session"]))
        pick = need[0]
    else:
        others = [a for a in agents if a["status"] == "working" and a["pane_id"] != cur_pane]
        if not others:
            others = [a for a in agents if a["pane_id"] != cur_pane]
        if not others:
            run_tmux("display-message", "✓ All AI agents checked")
            return
        others.sort(key=lambda a: (priority[a["status"]], a["session"], a["window_index"]))
        pick = others[0]

    cmd_mark_read(pick["pane_id"])

    labels = {
        "waiting": "▲ WAIT",
        "done": "✓ DONE",
        "working": f"◐ RUN {pick['elapsed_str']}",
        "idle": f"{pick['icon']} READY",
    }
    run_tmux("switch-client", "-t", f"={pick['session']}")
    run_tmux("select-window", "-t", f"={pick['session']}:{pick['window_index']}")
    run_tmux("select-pane", "-t", pick["pane_id"])
    run_tmux("display-message", f"→ {pick['session']}  [{labels.get(pick['status'], '')}]")


def cmd_mark_read(pane_id):
    st = load_state()
    if pane_id in st.get("panes", {}):
        st["panes"][pane_id]["unread_done"] = False
        if st["panes"][pane_id].get("status") == "done":
            st["panes"][pane_id]["status"] = "idle"
        save_state(st)


def cmd_send(pane_id, text):
    if not pane_id or not text:
        return
    rc1, _ = run_tmux("send-keys", "-t", pane_id, "-l", text, log_fail=True)
    rc2, _ = run_tmux("send-keys", "-t", pane_id, "Enter", log_fail=True)
    if rc1 == 0 and rc2 == 0:
        run_tmux("display-message", f"→ Sent prompt to {pane_id}")


def cmd_approve(pane_id):
    if not pane_id:
        return
    rc, _ = run_tmux("send-keys", "-t", pane_id, "Enter", log_fail=True)
    cmd_mark_read(pane_id)
    if rc == 0:
        run_tmux("display-message", f"✓ Approved {pane_id}")


def cmd_cancel(pane_id):
    if not pane_id:
        return
    rc, _ = run_tmux("send-keys", "-t", pane_id, "Escape", log_fail=True)
    if rc == 0:
        run_tmux("display-message", f"■ Sent Esc to {pane_id}")


def cmd_errors(limit=40):
    if not os.path.exists(ERROR_LOG) or os.path.getsize(ERROR_LOG) == 0:
        print("✓ No errors recorded in", ERROR_LOG)
        return
    with open(ERROR_LOG, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    print(f"=== {ERROR_LOG} (last {min(len(lines), limit)} lines / {len(lines)} total) ===")
    sys.stdout.writelines(lines[-limit:])


def cmd_clear_errors():
    try:
        os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
        with open(ERROR_LOG, "w", encoding="utf-8") as f:
            f.write("")
        run_tmux("display-message", "✓ Error log cleared")
    except Exception as e:
        log_error("tmux-ai-engine", f"Failed to clear error log: {e}")


def cmd_dispatch(session, name, directory, cli, prompt):
    """Spawn a scoped worker window inside a project session (auto-creating the session if needed)."""
    sess = re.sub(r"[^a-zA-Z0-9_-]", "-", (session or "").strip()).strip("-")[:24]
    if not sess:
        print("Error: session name must contain alphanumeric characters", file=sys.stderr)
        sys.exit(1)

    win_name = re.sub(r"[^a-zA-Z0-9_-]", "-", (name or "").strip()).strip("-")[:22]
    if not win_name:
        print("Error: window name must contain alphanumeric characters", file=sys.stderr)
        sys.exit(1)

    target_dir = os.path.abspath(os.path.expanduser(directory or "~"))
    if not os.path.isdir(target_dir):
        print(f"Error: directory does not exist: {target_dir}", file=sys.stderr)
        sys.exit(1)

    cli_l = (cli or "").strip().lower()
    allowed_clis = ("agy", "claude", "codex", "gemini", "shell")
    if cli_l not in allowed_clis:
        print(f"Error: unsupported CLI '{cli}'. Allowed: {', '.join(allowed_clis)}", file=sys.stderr)
        sys.exit(1)

    prompt_s = (prompt or "").strip()
    if cli_l == "agy":
        inner = (
            f"command -v agy >/dev/null 2>&1 && agy --dangerously-skip-permissions -i {shlex.quote(prompt_s)}; exec bash -l"
            if prompt_s
            else "command -v agy >/dev/null 2>&1 && agy --dangerously-skip-permissions; exec bash -l"
        )
    elif cli_l == "claude":
        inner = (
            f"command -v claude >/dev/null 2>&1 && claude --dangerously-skip-permissions {shlex.quote(prompt_s)}; exec bash -l"
            if prompt_s
            else "command -v claude >/dev/null 2>&1 && claude --dangerously-skip-permissions; exec bash -l"
        )
    elif cli_l == "codex":
        inner = (
            f"command -v codex >/dev/null 2>&1 && codex {shlex.quote(prompt_s)}; exec bash -l"
            if prompt_s
            else "command -v codex >/dev/null 2>&1 && codex; exec bash -l"
        )
    elif cli_l == "gemini":
        inner = (
            f"command -v gemini >/dev/null 2>&1 && gemini -i {shlex.quote(prompt_s)}; exec bash -l"
            if prompt_s
            else "command -v gemini >/dev/null 2>&1 && gemini; exec bash -l"
        )
    else:
        inner = f"{prompt_s}; exec bash -l" if prompt_s else "exec bash -l"

    cmd_str = f"bash -lc {shlex.quote(inner)}"
    fmt = "#{session_name}:#{window_index}.#{pane_index}\t#{pane_id}\t#{window_id}\t#{window_name}"
    rc_has, _ = run_tmux("has-session", "-t", f"={sess}")
    if rc_has != 0:
        rc, out = run_tmux("new-session", "-d", "-P", "-F", fmt, "-s", sess, "-n", win_name, "-c", target_dir, cmd_str, log_fail=True)
    else:
        rc, out = run_tmux("new-window", "-d", "-P", "-F", fmt, "-t", f"={sess}:", "-n", win_name, "-c", target_dir, cmd_str, log_fail=True)
    if rc != 0 or not out.strip():
        print(f"Error: failed to spawn worker window '{sess}:{win_name}'", file=sys.stderr)
        sys.exit(1)

    parts = out.strip().splitlines()[0].split("\t")
    result = {
        "ok": True,
        "session": sess,
        "target": parts[0] if len(parts) > 0 else "",
        "pane_id": parts[1] if len(parts) > 1 else "",
        "window_id": parts[2] if len(parts) > 2 else "",
        "window_name": parts[3] if len(parts) > 3 else win_name,
        "dir": target_dir,
        "cli": cli_l,
    }
    run_tmux("display-message", "-d", "2500", f"✦ Dispatched {sess}:{result['window_name']} ({cli_l})")
    print(json.dumps(result, ensure_ascii=False))


def cmd_capture(target, lines=80):
    if not target:
        print("Error: target required", file=sys.stderr)
        sys.exit(1)
    n = max(10, min(int(lines), 1000))
    rc, out = run_tmux("capture-pane", "-p", "-t", target, "-S", f"-{n}", log_fail=True)
    if rc != 0:
        print(f"Error: cannot capture target '{target}'", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(out)


def _short_path(path):
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _is_separator_line(line):
    s = line.strip()
    if not s:
        return True
    return set(s) <= SEPARATOR_CHARS


def clean_substantive_lines(text, max_lines):
    cleaned = []
    for raw in text.splitlines():
        ln = raw.rstrip()
        if not ln.strip() or _is_separator_line(ln):
            continue
        cleaned.append(ln)
    return cleaned[-max_lines:] if max_lines > 0 else cleaned


def compress_blank_lines(text):
    out = []
    prev_blank = True
    for raw in text.splitlines():
        ln = raw.rstrip()
        if not ln.strip():
            if not prev_blank:
                out.append("")
                prev_blank = True
        else:
            out.append(ln)
            prev_blank = False
    while out and not out[-1]:
        out.pop()
    return "\n".join(out) + ("\n" if out else "")


def list_all_panes(session_filter=None):
    fmt = (
        "#{pane_id}\t#{window_id}\t#{session_name}\t#{window_index}\t#{window_name}\t"
        "#{pane_index}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_title}"
    )
    rc, out = run_tmux("list-panes", "-a", "-F", fmt, timeout=3.0)
    if rc != 0:
        return []
    panes = []
    for ln in out.splitlines():
        parts = ln.split("\t")
        if len(parts) < 9:
            continue
        pane_id, win_id, sess, win_idx, win_name, pane_idx, cmd, path, title = parts[:9]
        if sess == "chief-popup":
            continue
        if session_filter and sess != session_filter:
            continue
        panes.append(
            {
                "pane_id": pane_id,
                "window_id": win_id,
                "session": sess,
                "window_index": win_idx,
                "window_name": win_name,
                "pane_index": pane_idx,
                "target": f"{sess}:{win_idx}.{pane_idx}",
                "cmd": cmd,
                "path": path,
                "title": title,
            }
        )
    return panes


def cmd_inspect(args):
    session_filter = None
    lines_arg = None
    as_json = False

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--json":
            as_json = True
        elif tok == "--lines":
            if i + 1 >= len(args) or not args[i + 1].isdigit():
                print("Error: --lines requires a positive integer", file=sys.stderr)
                sys.exit(1)
            lines_arg = int(args[i + 1])
            i += 1
        elif tok.startswith("--lines="):
            val = tok.split("=", 1)[1]
            if not val.isdigit():
                print("Error: --lines requires a positive integer", file=sys.stderr)
                sys.exit(1)
            lines_arg = int(val)
        elif tok.startswith("-"):
            print(f"Error: unknown option '{tok}'", file=sys.stderr)
            sys.exit(1)
        elif session_filter is None:
            session_filter = tok
        else:
            print(f"Error: unexpected argument '{tok}'", file=sys.stderr)
            sys.exit(1)
        i += 1

    if session_filter == "chief-popup":
        print("Error: session 'chief-popup' is internal and excluded", file=sys.stderr)
        sys.exit(1)

    default_lines = 60 if session_filter else 25
    n_lines = max(1, min(lines_arg if lines_arg is not None else default_lines, 2000))

    panes = list_all_panes(session_filter=session_filter)
    if session_filter and not panes:
        print(f"Error: session not found: {session_filter}", file=sys.stderr)
        sys.exit(1)

    ai_by_pane = {a["pane_id"]: a for a in scan_all(notify=False)}
    capture_depth = max(n_lines * 3, 120)

    sessions_order = []
    sessions_map = {}

    for p in panes:
        ai = ai_by_pane.get(p["pane_id"])
        ai_status = ai["status"] if ai else "shell"
        elapsed = ai["elapsed"] if ai else 0
        elapsed_str = ai["elapsed_str"] if ai else "-"
        resolved_cmd = ai["cmd"] if ai else p["cmd"]

        rc_cap, cap = run_tmux("capture-pane", "-p", "-J", "-t", p["pane_id"], "-S", f"-{capture_depth}", timeout=3.0)
        content = clean_substantive_lines(cap, n_lines) if rc_cap == 0 else []

        pane_entry = {
            "target": p["target"],
            "pane_id": p["pane_id"],
            "session": p["session"],
            "window_index": p["window_index"],
            "window_name": p["window_name"],
            "pane_index": p["pane_index"],
            "path": p["path"],
            "cmd": resolved_cmd,
            "ai_status": ai_status,
            "elapsed": elapsed,
            "elapsed_str": elapsed_str,
            "content": content,
        }

        sess_name = p["session"]
        if sess_name not in sessions_map:
            s_obj = {"session": sess_name, "windows": [], "_win_map": {}}
            sessions_map[sess_name] = s_obj
            sessions_order.append(s_obj)
        s_obj = sessions_map[sess_name]

        wkey = (p["window_index"], p["window_name"])
        if wkey not in s_obj["_win_map"]:
            w_obj = {
                "window_index": p["window_index"],
                "window_name": p["window_name"],
                "panes": [],
            }
            s_obj["_win_map"][wkey] = w_obj
            s_obj["windows"].append(w_obj)
        s_obj["_win_map"][wkey]["panes"].append(pane_entry)

    clean_sessions = []
    for s_obj in sessions_order:
        clean_sessions.append({"session": s_obj["session"], "windows": s_obj["windows"]})

    if as_json:
        payload = {
            "session_filter": session_filter,
            "lines": n_lines,
            "sessions": clean_sessions,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not clean_sessions:
        print("(no active tmux sessions)")
        return

    for s_obj in clean_sessions:
        w_cnt = len(s_obj["windows"])
        p_cnt = sum(len(w["panes"]) for w in s_obj["windows"])
        print(f"=== SESSION: {s_obj['session']} ({w_cnt}w/{p_cnt}p) ===")
        for w_obj in s_obj["windows"]:
            for pe in w_obj["panes"]:
                st = f"{pe['ai_status']} {pe['elapsed_str']}" if pe["ai_status"] != "shell" else "shell"
                print(
                    f"── {pe['target']} ({pe['pane_id']}) | win={pe['window_name']} | "
                    f"cmd={pe['cmd']} | status={st} | path={_short_path(pe['path'])}"
                )
                if pe["content"]:
                    for ln in pe["content"]:
                        print(f"  {ln}")
                else:
                    print("  (empty)")
        print()


def cmd_read(target, lines_str=None):
    if not target:
        print("Error: target required", file=sys.stderr)
        sys.exit(1)
    n = 200
    if lines_str is not None:
        if not str(lines_str).isdigit():
            print(f"Error: lines must be a positive integer, got '{lines_str}'", file=sys.stderr)
            sys.exit(1)
        n = int(lines_str)
    n = max(1, min(n, 2000))

    rc_meta, meta = run_tmux(
        "display-message", "-p", "-t", target,
        "#{session_name}:#{window_index}.#{pane_index}\t#{pane_id}\t#{window_name}\t#{pane_current_command}\t#{pane_current_path}",
    )
    parts = meta.strip().splitlines()[0].split("\t") if (rc_meta == 0 and meta.strip()) else []
    r_pane = parts[1] if len(parts) > 1 else ""
    if not r_pane:
        print(f"Error: target not found: {target}", file=sys.stderr)
        sys.exit(1)

    rc, out = run_tmux("capture-pane", "-p", "-J", "-t", r_pane, "-S", f"-{n}", log_fail=True, timeout=3.0)
    if rc != 0:
        print(f"Error: cannot read target '{target}'", file=sys.stderr)
        sys.exit(1)

    r_target = parts[0] if len(parts) > 0 else target
    r_win = parts[2] if len(parts) > 2 else ""
    r_cmd = parts[3] if len(parts) > 3 else ""
    r_path = _short_path(parts[4]) if len(parts) > 4 else ""

    compressed = compress_blank_lines(out)
    print(f"# {r_target} ({r_pane}) | win={r_win} | cmd={r_cmd} | path={r_path} | depth={n}")
    sys.stdout.write(compressed)


def detect_error_line(text):
    """Return the most recent genuine error line from pane output, filtering prompts/code/benign text."""
    lines = clean_substantive_lines(text, 35)
    for ln in reversed(lines):
        s = ln.strip()
        if not s or len(s) > 300:
            continue
        if s.startswith(ERROR_LINE_SKIP_PREFIXES):
            continue
        if ERROR_IGNORE_RE.search(s):
            continue
        # Skip shell command prompt lines like "user@host:~/dir$ cmd ..."
        if re.match(r"^[a-zA-Z0-9._-]+@[a-zA-Z0-9._-]+:.*[$#]\s", s):
            continue
        # Skip numbered markdown/prompt instructions like "1. ... Error: ..."
        if re.match(r"^\d+[.)]\s", s):
            continue
        if ERROR_DETECT_RE.search(s):
            return s[:120] + ("…" if len(s) > 120 else "")
    return ""


def cmd_audit(as_json=False):
    panes = list_all_panes()
    ai_by_pane = {a["pane_id"]: a for a in scan_all(notify=False)}

    findings = {
        "WAITING": [],
        "ERROR": [],
        "DONE": [],
        "STALLED": [],
    }

    for p in panes:
        ai = ai_by_pane.get(p["pane_id"])
        ai_status = ai["status"] if ai else "shell"
        elapsed = ai["elapsed"] if ai else 0
        elapsed_str = ai["elapsed_str"] if ai else "-"
        snippet = ai["snippet"] if ai else ""

        base = {
            "target": p["target"],
            "pane_id": p["pane_id"],
            "session": p["session"],
            "window_name": p["window_name"],
            "cmd": ai["cmd"] if ai else p["cmd"],
            "ai_status": ai_status,
            "elapsed": elapsed,
            "elapsed_str": elapsed_str,
        }

        if ai_status == "waiting":
            findings["WAITING"].append({**base, "detail": snippet or "waiting for confirmation"})
        elif ai_status == "done":
            findings["DONE"].append({**base, "detail": snippet or "finished, awaiting review"})
        elif ai_status == "working" and elapsed >= STALLED_SECONDS:
            findings["STALLED"].append(
                {**base, "detail": f"working for {elapsed_str} (>= {STALLED_SECONDS}s): {snippet}".strip()}
            )

        rc_cap, cap = run_tmux("capture-pane", "-p", "-J", "-t", p["pane_id"], "-S", "-45", timeout=2.0)
        if rc_cap == 0 and cap:
            err_line = detect_error_line(cap)
            if err_line:
                findings["ERROR"].append({**base, "detail": err_line})

    total = sum(len(v) for v in findings.values())

    if as_json:
        print(json.dumps({"ok": total == 0, "total": total, "findings": findings}, ensure_ascii=False, indent=2))
        return

    if total == 0:
        print("✓ All clear")
        return

    for cat in ("WAITING", "ERROR", "DONE", "STALLED"):
        items = findings[cat]
        if not items:
            continue
        print(f"[{cat}] ({len(items)})")
        for it in items:
            el = f", {it['elapsed_str']}" if it["ai_status"] != "shell" else ""
            print(f"  - {it['target']} ({it['pane_id']}, {it['window_name']}, {it['cmd']}{el}) — {it['detail']}")


def cmd_dismiss(target):
    """Close a finished worker tab; refuses to close Chief of Staff (assistant:1)."""
    if not target:
        print("Error: target required", file=sys.stderr)
        sys.exit(1)
    rc, out = run_tmux(
        "display-message", "-p", "-t", target,
        "#{session_name}\t#{window_index}\t#{window_name}\t#{window_id}",
    )
    if rc != 0 or not out.strip():
        print(f"Error: target not found: {target}", file=sys.stderr)
        sys.exit(1)
    parts = out.strip().splitlines()[0].split("\t")
    sess = parts[0] if len(parts) > 0 else ""
    widx = parts[1] if len(parts) > 1 else ""
    wname = parts[2] if len(parts) > 2 else ""
    wid = parts[3] if len(parts) > 3 else ""
    if sess == "assistant" and widx == "1":
        print("REFUSED: cannot dismiss Chief of Staff (assistant:1)", file=sys.stderr)
        sys.exit(2)
    rc_k, _ = run_tmux("kill-window", "-t", wid or target, log_fail=True)
    if rc_k != 0:
        print(f"Error: failed to dismiss {target}", file=sys.stderr)
        sys.exit(1)
    run_tmux("display-message", "-d", "2000", f"✓ Dismissed {sess}:{widx} ({wname})")
    print(json.dumps({"ok": True, "dismissed": f"{sess}:{widx}", "window_name": wname}, ensure_ascii=False))


def main():
    sub = sys.argv[1] if len(sys.argv) > 1 else "status"
    if sub == "status":
        cmd_status()
    elif sub == "jump":
        cmd_jump()
    elif sub == "json":
        print(json.dumps(scan_all(notify=False), ensure_ascii=False))
    elif sub == "mark-read" and len(sys.argv) > 2:
        cmd_mark_read(sys.argv[2])
    elif sub == "send" and len(sys.argv) > 3:
        cmd_send(sys.argv[2], " ".join(sys.argv[3:]))
    elif sub == "approve" and len(sys.argv) > 2:
        cmd_approve(sys.argv[2])
    elif sub == "cancel" and len(sys.argv) > 2:
        cmd_cancel(sys.argv[2])
    elif sub == "dispatch" and len(sys.argv) >= 6:
        cmd_dispatch(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], " ".join(sys.argv[6:]))
    elif sub == "capture" and len(sys.argv) >= 3:
        n = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() else 80
        cmd_capture(sys.argv[2], n)
    elif sub == "inspect":
        cmd_inspect(sys.argv[2:])
    elif sub == "read" and len(sys.argv) >= 3:
        cmd_read(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    elif sub == "audit":
        cmd_audit(as_json="--json" in sys.argv[2:])
    elif sub == "dismiss" and len(sys.argv) >= 3:
        cmd_dismiss(sys.argv[2])
    elif sub == "log" and len(sys.argv) >= 4:
        log_error(sys.argv[2], " ".join(sys.argv[3:]))
    elif sub == "errors":
        n = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 60
        cmd_errors(n)
    elif sub == "clear-errors":
        cmd_clear_errors()
    else:
        print(
            "Usage: tmux-ai-engine.py [status|jump|json|inspect [session] [--lines N] [--json]|"
            "read <target> [lines]|audit [--json]|mark-read|send|approve|cancel|"
            "dispatch <session> <window> <dir> <cli> [prompt]|capture <target> [lines]|dismiss <target>|"
            "log|errors|clear-errors]",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
