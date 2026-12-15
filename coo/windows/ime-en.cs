// ime-en.cs — Tiny zero-window Win32 helper for Alacritty on Windows 11.
// Switches the foreground Alacritty window's Windows IME (e.g. Microsoft Bopomofo)
// from Chinese/native mode to half-width English/Alphanumeric mode on Alt+S so
// tmux Alt+S AI Hub single-letter nvim bindings (j/k/l/h/q/i/y) work immediately.
//
// Compile (built-in .NET Framework, zero external deps, zero console window):
//   C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /optimize+ /nologo /out:ime-en.exe ime-en.cs

using System;
using System.Diagnostics;
using System.Runtime.InteropServices;

internal static class ImeEn
{
    private const uint WM_IME_CONTROL = 0x0283;
    private const int IMC_GETCONVERSIONMODE = 0x0001;
    private const int IMC_SETCONVERSIONMODE = 0x0002;
    private const int IMC_GETOPENSTATUS = 0x0005;
    private const int IMC_SETOPENSTATUS = 0x0006;
    private const int IME_CMODE_NATIVE = 0x0001;
    private const uint SMTO_ABORTIFHUNG = 0x0002;
    private const uint MSG_TIMEOUT_MS = 200;

    [StructLayout(LayoutKind.Sequential)]
    private struct RECT
    {
        public int Left, Top, Right, Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct GUITHREADINFO
    {
        public int cbSize;
        public int flags;
        public IntPtr hwndActive;
        public IntPtr hwndFocus;
        public IntPtr hwndCapture;
        public IntPtr hwndMenuOwner;
        public IntPtr hwndMoveSize;
        public IntPtr hwndCaret;
        public RECT rcCaret;
    }

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetGUIThreadInfo(uint idThread, ref GUITHREADINFO lpgui);

    [DllImport("imm32.dll")]
    private static extern IntPtr ImmGetDefaultIMEWnd(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr SendMessageTimeoutW(
        IntPtr hWnd,
        uint Msg,
        IntPtr wParam,
        IntPtr lParam,
        uint fuFlags,
        uint uTimeout,
        out IntPtr lpdwResult
    );

    private static long ImeControl(IntPtr imeWnd, int cmd, long val)
    {
        IntPtr res;
        IntPtr ok = SendMessageTimeoutW(
            imeWnd,
            WM_IME_CONTROL,
            (IntPtr)cmd,
            (IntPtr)val,
            SMTO_ABORTIFHUNG,
            MSG_TIMEOUT_MS,
            out res
        );
        return ok != IntPtr.Zero ? res.ToInt64() : -1;
    }

    private static string GetProcessNameSafe(uint pid)
    {
        try
        {
            using (Process p = Process.GetProcessById((int)pid))
            {
                return p.ProcessName ?? "";
            }
        }
        catch
        {
            return "";
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool probe = false;
        bool anyProc = false;
        bool verbose = false;
        foreach (string a in args)
        {
            if (a == "--probe") probe = true;
            else if (a == "--any") anyProc = true;
            else if (a == "--verbose") verbose = true;
        }

        IntPtr fg = GetForegroundWindow();
        if (fg == IntPtr.Zero)
        {
            if (probe || verbose) Console.WriteLine("fg=0x0 (no interactive foreground window)");
            return 0;
        }

        uint pid;
        uint tid = GetWindowThreadProcessId(fg, out pid);
        string procName = GetProcessNameSafe(pid);

        if (!anyProc && !probe && !procName.Equals("alacritty", StringComparison.OrdinalIgnoreCase))
        {
            if (verbose) Console.WriteLine("skip proc=" + procName);
            return 0;
        }

        IntPtr target = fg;
        GUITHREADINFO gti = new GUITHREADINFO();
        gti.cbSize = Marshal.SizeOf(typeof(GUITHREADINFO));
        if (tid != 0 && GetGUIThreadInfo(tid, ref gti) && gti.hwndFocus != IntPtr.Zero)
        {
            target = gti.hwndFocus;
        }

        IntPtr imeWnd = ImmGetDefaultIMEWnd(target);
        if (imeWnd == IntPtr.Zero && target != fg)
        {
            imeWnd = ImmGetDefaultIMEWnd(fg);
        }
        if (imeWnd == IntPtr.Zero)
        {
            if (probe || verbose)
                Console.WriteLine(string.Format("fg=0x{0:X} pid={1} proc={2} imeWnd=0x0", fg.ToInt64(), pid, procName));
            return 0;
        }

        long openBefore = ImeControl(imeWnd, IMC_GETOPENSTATUS, 0);
        long convBefore = ImeControl(imeWnd, IMC_GETCONVERSIONMODE, 0);

        if (probe)
        {
            Console.WriteLine(string.Format(
                "fg=0x{0:X} pid={1} proc={2} imeWnd=0x{3:X} open={4} conv=0x{5:X}",
                fg.ToInt64(), pid, procName, imeWnd.ToInt64(), openBefore, convBefore
            ));
            return 0;
        }

        // Primary: switch conversion mode to half-width Alphanumeric (0x0000), clearing NATIVE & FULLSHAPE
        ImeControl(imeWnd, IMC_SETCONVERSIONMODE, 0);
        long convAfter = ImeControl(imeWnd, IMC_GETCONVERSIONMODE, 0);

        // Fallback for Win11 TSF IMEs that retain native bit while open status is 1
        if (convAfter >= 0 && (convAfter & IME_CMODE_NATIVE) != 0)
        {
            ImeControl(imeWnd, IMC_SETOPENSTATUS, 0);
            convAfter = ImeControl(imeWnd, IMC_GETCONVERSIONMODE, 0);
        }

        if (verbose)
        {
            long openAfter = ImeControl(imeWnd, IMC_GETOPENSTATUS, 0);
            Console.WriteLine(string.Format(
                "proc={0} open:{1}->{2} conv:0x{3:X}->0x{4:X}",
                procName, openBefore, openAfter, convBefore, convAfter
            ));
        }
        return 0;
    }
}
