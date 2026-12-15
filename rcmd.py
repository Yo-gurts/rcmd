#!/usr/bin/env python3
"""rcmd - run commands on remote telnet/ssh/serial devices as if they were local.

Architecture: a background daemon holds one persistent shell per device
(via pexpect for ssh/telnet, pyserial for serial). The thin CLI client talks
to it over a socket (Unix socket on Linux/Mac, TCP localhost on Windows).
Command boundaries and exit codes are captured with a random sentinel echoed
after each command, so `rcmd exec` returns the *real* remote exit status.

Transports:
  - ssh           : pexpect spawn ssh (Linux/Mac only — pexpect needs Unix PTY)
  - telnet        : pexpect spawn telnet (Linux/Mac only)
  - serial        : pyserial direct (cross-platform, works on Windows)
  - serial_bridge : serial over a serial-bridge WebSocket gateway (the serial
                    port lives on another host running serial-bridge; needs
                    `pip install websocket-client`)
  - prompt        : prompt-based shell over local serial (RT-Thread msh,
                    U-Boot…) — no $?, so command boundary = the shell prompt
                    (configurable regex) and exit code is a heuristic
  - prompt_bridge : same prompt-based shell, but over a serial-bridge gateway
  - adb           : `adb shell` subprocess pipe (cross-platform)

Usage:
    rcmd exec <device> "<command>"   run a command in the device's shell
    rcmd connect <device>            open an interactive terminal (ssh/telnet)
    rcmd push <device> <local> <remote>   copy a local file to the device
    rcmd pull <device> <remote> <local>   copy a file from the device
    rcmd ls                          list devices and session state
    rcmd reset <device>              drop and reconnect the session
    rcmd raw <device> "<keys>"       send raw keystrokes (no exit code)
    rcmd logs <device> [n]           dump recent raw I/O for debugging
    rcmd daemon                      run the daemon in the foreground
    rcmd stop                        stop the daemon

The client auto-spawns the daemon on first use.
"""
import base64
import gzip
import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import uuid

HOME = os.path.expanduser("~")
RUN_DIR = os.path.join(HOME, ".cache", "rcmd")
LOG_PATH = os.path.join(RUN_DIR, "daemon.log")
CONFIG_PATH = os.environ.get(
    "RCMD_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "devices.yaml")
)
DEFAULT_TIMEOUT = int(os.environ.get("RCMD_TIMEOUT", "30"))

# --- Socket transport: use TCP on Windows, Unix socket elsewhere -----------
IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    SOCK_HOST = "127.0.0.1"
    SOCK_PORT = int(os.environ.get("RCMD_PORT", "47321"))
    SOCK_PATH = None
else:
    SOCK_PATH = os.path.join(RUN_DIR, "rcmd.sock")
    SOCK_HOST = None
    SOCK_PORT = None

os.makedirs(RUN_DIR, exist_ok=True)


# --------------------------------------------------------------------------
# Minimal YAML loader (avoids a PyYAML dependency for this flat config).
# Supports: top-level "name:" blocks, two-space-indented "key: value" pairs.
# --------------------------------------------------------------------------
def load_config(path):
    devices = {}
    cur = None
    cur_name = None
    name_lines = {}
    with open(path) as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):  # top-level device name
                m = re.match(r"^([^\s:#][^:]*):\s*(?:#.*)?$", line)
                if not m:
                    raise ValueError(
                        "%s:%d: malformed device header %r (a device must be a "
                        "column-0 line like 'name:')" % (path, lineno, line))
                name = m.group(1).strip()
                if name in name_lines:
                    raise ValueError(
                        "%s:%d: device %r defined again (first at line %d); "
                        "the later block silently overrides the earlier one"
                        % (path, lineno, name, name_lines[name]))
                name_lines[name] = lineno
                cur = {}
                cur_name = name
                devices[name] = cur
            else:
                if cur is None:
                    raise ValueError(
                        "%s:%d: indented key outside a device block"
                        % (path, lineno))
                key, _, val = line.strip().partition(":")
                val = val.strip()
                if val and val[0] in "\"'":
                    q = val[0]
                    end = val.find(q, 1)
                    val = val[1:end] if end != -1 else val[1:]
                else:
                    val = val.split("#", 1)[0].strip()
                key = key.strip()
                if key in cur:
                    raise ValueError(
                        "%s:%d: duplicate key %r in device %r (first value on "
                        "an earlier line); usually a missing newline before an "
                        "appended block glue this line onto the previous one"
                        % (path, lineno, key, cur_name))
                cur[key] = val
    for name, cfg in devices.items():
        if not cfg.get("transport"):
            raise ValueError("%s:%d: device %r has no transport"
                             % (path, name_lines[name], name))
    return devices


# --------------------------------------------------------------------------
# Socket helpers — abstract over Unix socket vs TCP
# --------------------------------------------------------------------------
def make_server_socket():
    """Create and bind the daemon's listening socket."""
    if IS_WINDOWS:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((SOCK_HOST, SOCK_PORT))
    else:
        if os.path.exists(SOCK_PATH):
            os.unlink(SOCK_PATH)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK_PATH)
    srv.listen(16)
    return srv


def make_client_socket():
    """Create and connect a client socket to the daemon."""
    if IS_WINDOWS:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect((SOCK_HOST, SOCK_PORT))
    else:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(SOCK_PATH)
    return sock


def cleanup_socket():
    """Remove the Unix socket file (no-op on Windows)."""
    if not IS_WINDOWS and os.path.exists(SOCK_PATH):
        try:
            os.unlink(SOCK_PATH)
        except Exception:
            pass


# ==========================================================================
# SESSION: ssh / telnet  (pexpect-based, Linux/Mac only)
# ==========================================================================
class Session:
    """One persistent remote shell for a single device (ssh/telnet)."""

    def __init__(self, name, cfg):
        self.name = name
        self.cfg = cfg
        self.child = None
        self.connected = False
        self._raw_log = None

    def connect(self):
        import pexpect

        cfg = self.cfg
        transport = cfg.get("transport", "ssh")
        if transport == "telnet":
            cmd = "telnet %s %s" % (cfg["host"], cfg.get("port", "23"))
        elif transport == "ssh":
            cmd = (
                "ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
                "-o LogLevel=ERROR -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "
                "-p %s %s@%s"
                % (cfg.get("port", "22"), cfg["username"], cfg["host"])
            )
        else:
            raise ValueError("unknown transport: %s" % transport)

        child = pexpect.spawn(cmd, encoding="utf-8", timeout=DEFAULT_TIMEOUT, echo=False)
        self._raw_log = open(self._raw_log_path(), "a")
        child.logfile_read = self._raw_log

        login_prompt = cfg.get("login_prompt")
        password_prompt = cfg.get("password_prompt", "[Pp]assword:")
        shell_prompt = cfg.get("shell_prompt", "[#$]")

        if transport == "telnet" and login_prompt:
            child.expect(login_prompt, timeout=20)
            child.sendline(cfg.get("username", ""))

        if cfg.get("password"):
            idx = child.expect([password_prompt, shell_prompt], timeout=20)
            if idx == 0:
                child.sendline(cfg["password"])

        self._handshake(child)
        self.child = child
        self.connected = True

    def _handshake(self, child):
        """Install a clean PS1, disable echo, sync on ready tokens."""
        ready = "RCMD_READY_%s" % uuid.uuid4().hex[:8]
        child.sendline(
            "export PS1='' PROMPT_COMMAND='' PAGER=cat GIT_PAGER=cat; "
            "stty -echo 2>/dev/null; echo %s" % ready
        )
        child.expect(ready + r"\r?\n", timeout=20)
        ready2 = "RCMD_SYNC_%s" % uuid.uuid4().hex[:8]
        child.sendline("echo %s" % ready2)
        child.expect(ready2 + r"\r?\n", timeout=20)
        try:
            while True:
                child.read_nonblocking(65536, timeout=0.3)
        except Exception:
            pass

    def exec(self, command, timeout=DEFAULT_TIMEOUT):
        import pexpect

        try:
            if not self.connected:
                self.connect()
            return self._exec_once(command, timeout)
        except (pexpect.EOF, OSError, ConnectionError):
            # Stale session (idle-disconnect / tunnel drop / remote reboot):
            # reconnect once and retry the command — callers shouldn't need to
            # know about `rcmd reset`.
            self.close()
            self.connect()
            return self._exec_once(command, timeout)

    def _exec_once(self, command, timeout):
        import pexpect

        marker = "___RCMD_%s___" % uuid.uuid4().hex[:12]
        self.child.sendline(command)
        self.child.sendline("__rc=$?; echo %s:$__rc" % marker)
        try:
            self.child.expect(r"%s:(\d+)" % marker, timeout=timeout)
        except pexpect.TIMEOUT:
            self._interrupt_and_resync()
            raise TimeoutError(
                "command timed out after %ss (interactive program? use `rcmd raw`)"
                % timeout
            )
        code = int(self.child.match.group(1))
        out = self.child.before
        out = self._clean(out, command)
        return out, code

    def _interrupt_and_resync(self):
        import pexpect

        try:
            self.child.sendcontrol("c")
            sync = "RCMD_RESYNC_%s" % uuid.uuid4().hex[:8]
            self.child.sendline("echo %s" % sync)
            self.child.expect(sync + r"\r?\n", timeout=5)
            try:
                while True:
                    self.child.read_nonblocking(65536, timeout=0.3)
            except Exception:
                pass
        except (pexpect.TIMEOUT, pexpect.EOF, OSError):
            self.close()

    def _clean(self, out, command):
        out = out.replace("\r", "")
        lines = out.split("\n")
        if lines and command.strip() and lines[0].strip() == command.strip():
            lines = lines[1:]
        while lines and lines[0] == "":
            lines.pop(0)
        return "\n".join(lines).rstrip("\n")

    def raw(self, keys):
        if not self.connected:
            self.connect()
        self.child.send(keys)
        time.sleep(0.5)
        try:
            return self.child.read_nonblocking(65536, timeout=1).replace("\r", "")
        except Exception:
            return ""

    def _scp(self, src, dst):
        """Run scp with the device's host/port/auth; retries without -O on old scp."""
        base = ["scp", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR"]
        if self.cfg.get("port", "22") != "22":
            base += ["-P", self.cfg.get("port")]
        # Password auth: scp prompts on a TTY, which subprocess can't answer.
        # Wrap with sshpass when the tool is available (key auth needs no wrap).
        if self.cfg.get("password"):
            from shutil import which
            if which("sshpass"):
                base = ["sshpass", "-p", self.cfg["password"]] + base
        for extra in (["-O"], []):  # -O = legacy scp protocol; old clients lack it
            try:
                r = subprocess.run(base + extra + [src, dst], capture_output=True, text=True, timeout=300)
                if r.returncode == 0:
                    return
                err = (r.stderr or r.stdout or "").strip()
                if "unknown option" not in err or not extra:
                    raise RuntimeError("scp failed: %s" % err)
            except subprocess.TimeoutExpired:
                raise RuntimeError("scp timed out")
        raise RuntimeError("scp failed")

    def push(self, local_path, remote_path):
        """Copy a local file to the device.

        ssh -> scp; telnet -> base64 over the exec channel (no scp/sftp there).
        A remote_path that names an existing directory receives the file under
        its original name (scp-like).
        """
        transport = self.cfg.get("transport", "ssh")
        if transport == "telnet":
            # scp resolves dir targets itself; the base64 path needs help.
            remote_path = self._resolve_remote_dir(remote_path, local_path, "push")
        if transport == "ssh":
            self._scp(local_path, "%s@%s:%s" % (self.cfg["username"], self.cfg["host"], remote_path))
        elif transport == "telnet":
            self._b64_push(local_path, remote_path)
        else:
            raise ValueError("push over %s transport not supported" % transport)
        return "pushed %s -> %s:%s" % (local_path, self.name, remote_path)

    def pull(self, remote_path, local_path):
        """Copy a file from the device.

        ssh -> scp; telnet -> base64 over the exec channel (no scp/sftp there).
        A remote_path that names a directory is pulled as dir/basename (scp-like).
        """
        transport = self.cfg.get("transport", "ssh")
        if transport == "telnet":
            remote_path = self._resolve_remote_dir(remote_path, local_path, "pull")
            # scp fills in dir/... targets itself; the base64 path writes the
            # file directly, so a local dir target must be joined here.
            if os.path.isdir(local_path):
                local_path = os.path.join(local_path, os.path.basename(remote_path))
        if transport == "ssh":
            self._scp("%s@%s:%s" % (self.cfg["username"], self.cfg["host"], remote_path), local_path)
        elif transport == "telnet":
            self._b64_pull(remote_path, local_path)
        else:
            raise ValueError("pull over %s transport not supported" % transport)
        return "pulled %s:%s -> %s" % (self.name, remote_path, local_path)

    def _resolve_remote_dir(self, remote_path, other_path, direction):
        """If remote_path is an existing directory, append the file's basename.

        push: basename comes from the local file; pull: from the remote side,
        probed with ls since we cannot stat the device locally.
        """
        out, code = self.exec("[ -d %s ] && echo D" % remote_path)
        if code != 0 or out.strip() != "D":
            return remote_path  # not a dir -> use as given
        if direction == "push":
            name = os.path.basename(other_path)
        else:
            out, _ = self.exec("ls %s" % remote_path)
            # Strip ANSI color codes some devices force on ls output.
            clean = re.sub(r"\x1b\[[0-9;]*m", "", out)
            entries = [l.split()[-1] for l in clean.splitlines() if l.strip()]
            if len(entries) != 1:
                raise ValueError(
                    "%s is a directory; name the file explicitly "
                    "(multiple entries, cannot auto-pick)" % remote_path
                )
            name = entries[0]
        if not remote_path.endswith("/"):
            remote_path += "/"
        return remote_path + name

    # --- base64 file transfer over the exec channel (telnet) ---------------
    # telnet has no scp/sftp, so files move as base64 over the exec channel.
    # Two hard limits shape this:
    #  * a single line longer than the tty canonical input limit (~4 KB) never
    #    completes -> keep each appended line <= _B64_CHUNK.
    #  * the pty/telnet data path itself saturates around ~57 KB/s (measured;
    #    cat-streaming with zero shell involvement hits the same wall), so the
    #    only real speed lever is moving fewer bytes: gzip before base64 when
    #    the device has gunzip and the data actually compresses.
    #  * one sentinel round-trip per line is latency-bound and painfully slow
    #    over a tunnel -> send _B64_BATCH lines back-to-back, then sync once.
    # base64 is streamed into a temp file, decoded on-device, md5 verified.
    _B64_CHUNK = 3072
    _B64_BATCH = 48

    def _b64_push(self, local_path, remote_path):
        import pexpect
        with open(local_path, "rb") as f:
            data = f.read()
        # Compress first when worthwhile: the pipe is the bottleneck (~57 KB/s),
        # so shrinking bytes beats every other tweak. gzip ~= 50% on binaries,
        # much more on text; skip when already compressed or gunzip is missing.
        payload = data
        decode_cmd = "base64 -d %%s > %s && rm -f %%s" % remote_path
        out, _ = self.exec("command -v gunzip >/dev/null 2>&1 && echo yes")
        if out.strip() == "yes":
            gz = gzip.compress(data, 6)
            if len(gz) < len(data) * 0.95:
                payload = gz
                decode_cmd = "base64 -d %%s | gunzip > %s && rm -f %%s" % remote_path
        b64 = base64.b64encode(payload).decode("ascii")
        tmp = "/tmp/.rcmd_push_%s.b64" % uuid.uuid4().hex[:12]
        if not self.connected:
            self.connect()
        self._checked("rm -f %s" % tmp)
        chunks = [b64[i:i + self._B64_CHUNK] for i in range(0, len(b64), self._B64_CHUNK)]
        for start in range(0, len(chunks), self._B64_BATCH):
            batch = chunks[start:start + self._B64_BATCH]
            for chunk in batch:
                self.child.sendline("printf '%%s' '%s' >> %s" % (chunk, tmp))
            # One sentinel confirms the whole batch flushed to the file.
            m = "___RCMD_%s___" % uuid.uuid4().hex[:12]
            self.child.sendline("echo %s:$?" % m)
            try:
                self.child.expect(r"%s:(\d+)" % m, timeout=max(DEFAULT_TIMEOUT, 60))
            except pexpect.TIMEOUT:
                self._interrupt_and_resync()
                raise RuntimeError("push stalled sending base64 to %s" % remote_path)
        # busybox base64 has no long options; -d decodes.
        self._checked(decode_cmd % (tmp, tmp), timeout=max(DEFAULT_TIMEOUT, 120))
        want = hashlib.md5(data).hexdigest()
        got, _ = self.exec("md5sum %s 2>/dev/null | cut -d' ' -f1" % remote_path,
                    timeout=max(DEFAULT_TIMEOUT, 120))
        got = got.strip()
        if got != want:
            raise RuntimeError("push md5 mismatch: local=%s remote=%s" % (want, got))

    def _b64_pull(self, remote_path, local_path):
        out, code = self.exec("base64 %s" % remote_path, timeout=max(DEFAULT_TIMEOUT, 120))
        if code != 0:
            raise RuntimeError("pull failed reading %s: %s" % (remote_path, out.strip()))
        try:
            data = base64.b64decode("".join(out.split()))
        except Exception as e:
            raise RuntimeError("pull base64 decode failed: %s" % e)
        want, _ = self.exec("md5sum %s 2>/dev/null | cut -d' ' -f1" % remote_path,
     timeout=max(DEFAULT_TIMEOUT, 120))
        want = want.strip()
        got = hashlib.md5(data).hexdigest()
        if want and got != want:
            raise RuntimeError("pull md5 mismatch: remote=%s local=%s" % (want, got))
        with open(local_path, "wb") as f:
            f.write(data)

    def _checked(self, command, timeout=DEFAULT_TIMEOUT):
        """exec a command that must succeed (rc==0), else raise."""
        out, code = self.exec(command, timeout=timeout)
        if code != 0:
            raise RuntimeError("remote command failed (rc=%d): %s\n%s" % (code, command, out.strip()))
        return out

    def _raw_log_path(self):
        return os.path.join(RUN_DIR, "session-%s.log" % self.name)

    def close(self):
        if self.child:
            try:
                self.child.close(force=True)
            except Exception:
                pass
        if self._raw_log:
            try:
                self._raw_log.close()
            except Exception:
                pass
        self.connected = False


# ==========================================================================
# SESSION: serial  (pyserial-based, cross-platform including Windows)
# ==========================================================================
class SerialSession:
    """One persistent remote shell over a serial port (pyserial).

    Uses the same sentinel mechanism as Session — the transport is the only
    difference. Works on Windows, Linux, and Mac.
    """

    def __init__(self, name, cfg):
        self.name = name
        self.cfg = cfg
        self.ser = None
        self.connected = False
        self._raw_log = None

    def connect(self):
        import serial

        cfg = self.cfg
        port = cfg["port"]
        baud = int(cfg.get("baud", "115200"))

        self.ser = serial.Serial(port, baud, timeout=0.05)
        self._provision()

    def _provision(self):
        """Post-open setup shared by serial and serial_bridge transports.

        Assumes self.ser is a pyserial-like object exposing read()/write()/
        reset_input_buffer()/close(). Provokes a prompt and runs the handshake.
        """
        self._raw_log = open(self._raw_log_path(), "a")
        time.sleep(0.5)

        # Flush any pending data in the receive buffer (hardware-level clear)
        self.ser.reset_input_buffer()

        # Send a newline to provoke a prompt
        self._write("\r\n")
        time.sleep(1)
        self.ser.reset_input_buffer()

        # Same handshake as ssh/telnet: install clean PS1, disable echo, sync
        self._handshake()
        self.connected = True

    def _write(self, text):
        """Write text to the serial port and log it."""
        data = text.encode()
        self.ser.write(data)
        if self._raw_log:
            self._raw_log.write(data.decode(errors="replace"))
            self._raw_log.flush()

    def _read_until(self, pattern, timeout=20):
        """Read from serial until regex pattern is found. Returns (before, match).

        Uses blocking read(1024) with short timeout instead of polling
        in_waiting — more reliable on Windows and avoids buffer overflow.
        """
        rx = re.compile(pattern)
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = self.ser.read(1024)  # blocks up to timeout (50ms)
            if chunk:
                text = chunk.decode(errors="replace")
                buf += text
                if self._raw_log:
                    self._raw_log.write(text)
                    self._raw_log.flush()
                m = rx.search(buf)
                if m:
                    before = buf[:m.start()]
                    return before, m
        raise TimeoutError("serial: timed out waiting for pattern %r after %ss" % (pattern, timeout))

    def _drain(self, duration=0.5):
        """Read and discard all pending data for a short duration."""
        buf = ""
        deadline = time.time() + duration
        while time.time() < deadline:
            chunk = self.ser.read(1024)
            if chunk:
                text = chunk.decode(errors="replace")
                buf += text
                if self._raw_log:
                    self._raw_log.write(text)
                    self._raw_log.flush()
            else:
                time.sleep(0.02)
        return buf

    def _handshake(self):
        """Install a clean PS1, disable echo, sync on ready tokens.

        Note: serial reattaches to the same shell (unlike ssh which spawns a
        new one), so we explicitly cd ~ to give reset() a clean state.
        """
        ready = "RCMD_READY_%s" % uuid.uuid4().hex[:8]
        self._write(
            "cd ~; export PS1='' PROMPT_COMMAND='' PAGER=cat GIT_PAGER=cat; "
            "stty -echo 2>/dev/null; echo %s\r" % ready
        )
        self._read_until(ready + r"\r?\n", timeout=20)

        ready2 = "RCMD_SYNC_%s" % uuid.uuid4().hex[:8]
        self._write("echo %s\r" % ready2)
        self._read_until(ready2 + r"\r?\n", timeout=20)

        # Clear any residual output (banners, echoed handshake lines)
        self.ser.reset_input_buffer()

    def exec(self, command, timeout=DEFAULT_TIMEOUT):
        """Run one command, return (output, exit_code). Raises on timeout."""
        if not self.connected:
            self.connect()
        # Clear hardware input buffer (instant, avoids read-timing race on Windows)
        self.ser.reset_input_buffer()
        marker = "___RCMD_%s___" % uuid.uuid4().hex[:12]
        sentinel_cmd = "__rc=$?; echo %s:$__rc" % marker
        # Send command + sentinel as a SINGLE write to avoid timing issues
        self._write(command + "\r" + sentinel_cmd + "\r")
        try:
            before, m = self._read_until(r"%s:(\d+)" % marker, timeout=timeout)
        except TimeoutError:
            self._interrupt_and_resync()
            raise TimeoutError(
                "command timed out after %ss (interactive program? use `rcmd raw`)"
                % timeout
            )
        code = int(m.group(1))
        out = self._clean(before, command)
        return out, code

    def _interrupt_and_resync(self):
        """Recover after a timeout: send Ctrl-C, resync, clear buffer."""
        try:
            self._write("\x03")  # Ctrl-C
            time.sleep(0.3)
            self.ser.reset_input_buffer()
            sync = "RCMD_RESYNC_%s" % uuid.uuid4().hex[:8]
            self._write("echo %s\r" % sync)
            self._read_until(sync + r"\r?\n", timeout=5)
            self.ser.reset_input_buffer()
        except Exception:
            self.close()

    def _clean(self, out, command):
        # Serial consoles often use \r or \r\n for line breaks, and stty -echo
        # may not work, so the command and sentinel command are echoed back.
        # Normalize line endings, then strip echoed command lines.
        out = out.replace("\r\n", "\n").replace("\r", "\n")
        lines = out.split("\n")
        cleaned = []
        for line in lines:
            stripped = line.strip()
            # Skip the echoed command line
            if stripped == command.strip():
                continue
            # Skip the echoed sentinel command line
            if stripped.startswith("__rc=$?; echo ___RCMD_"):
                continue
            cleaned.append(line)
        # Remove leading blank lines
        while cleaned and cleaned[0] == "":
            cleaned.pop(0)
        return "\n".join(cleaned).rstrip("\n")

    def raw(self, keys):
        if not self.connected:
            self.connect()
        self._write(keys)
        time.sleep(0.5)
        return self._drain(1.0)

    def _raw_log_path(self):
        return os.path.join(RUN_DIR, "session-%s.log" % self.name)

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        if self._raw_log:
            try:
                self._raw_log.close()
            except Exception:
                pass
        self.connected = False


# ==========================================================================
# SESSION: serial_bridge  (serial over a serial-bridge WebSocket gateway)
# ==========================================================================
class _BridgeSerial:
    """pyserial-like adapter backed by a serial-bridge WebSocket gateway.

    Exposes exactly the subset SerialSession touches — write(bytes),
    read(n)->bytes, reset_input_buffer(), close() — so SerialBridgeSession can
    reuse all of SerialSession's sentinel/handshake/exec logic unchanged.

    Protocol (serial-bridge): connect ws://host:port/ws?token=..., send
    {"type":"open","port","baudrate"} to open the port, receive device output
    as {"type":"rx","hex"/"text"}, send bytes as {"type":"tx","data":<hex>,
    "encoding":"hex"}. tx-echo frames (our own writes, broadcast back) are
    ignored so they don't duplicate the device's own echo.

    Requires: pip install websocket-client
    """

    def __init__(self, url, token, port, baud, timeout=0.05):
        try:
            import websocket  # from the `websocket-client` package
        except ImportError:
            raise RuntimeError(
                "serial_bridge/prompt_bridge needs the 'websocket-client' package: "
                "pip install websocket-client"
            )
        # The unrelated `websocket` package shadows the same import name but lacks
        # create_connection — detect that mix-up and give an actionable message.
        if not hasattr(websocket, "create_connection"):
            raise RuntimeError(
                "wrong 'websocket' package installed (missing create_connection). "
                "Fix: pip uninstall -y websocket websocket-client && pip install websocket-client"
            )

        self.timeout = timeout
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._send_lock = threading.Lock()
        self._closed = False
        self.open_error = None

        full = url
        if token:
            full += ("&" if "?" in full else "?") + "token=" + token
        self._ws = websocket.create_connection(full, timeout=10)

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        # Open the serial port on the gateway
        self._send_json({"type": "open", "port": port, "baudrate": int(baud)})

    def _send_json(self, obj):
        with self._send_lock:
            self._ws.send(json.dumps(obj))

    def _read_loop(self):
        while not self._closed:
            try:
                raw = self._ws.recv()
            except Exception:
                break
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            t = msg.get("type")
            if t == "rx":
                hexs = (msg.get("hex") or "").replace(" ", "")
                try:
                    data = bytes.fromhex(hexs) if hexs else (msg.get("text") or "").encode(errors="replace")
                except ValueError:
                    data = (msg.get("text") or "").encode(errors="replace")
                with self._cond:
                    self._buf.extend(data)
                    self._cond.notify_all()
            elif t == "status" and msg.get("error"):
                self.open_error = msg["error"]
            # tx echo and clean status frames are ignored
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def write(self, data):
        if isinstance(data, str):
            data = data.encode()
        # hex encoding is binary-safe over the JSON protocol
        self._send_json({"type": "tx", "data": data.hex(), "encoding": "hex"})

    def read(self, n=1):
        deadline = time.time() + (self.timeout or 0)
        with self._cond:
            while not self._buf and not self._closed:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            if not self._buf:
                return b""
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
            return chunk

    def reset_input_buffer(self):
        with self._cond:
            self._buf.clear()

    def close(self):
        self._closed = True
        try:
            self._ws.close()
        except Exception:
            pass


def _open_bridge_serial(cfg):
    """Build a _BridgeSerial from a serial_bridge/prompt_bridge device config.

    Shared by SerialBridgeSession and PromptBridgeSession. Raises on missing
    keys or if the gateway can't open the port.
    """
    url = cfg.get("url")
    if not url:
        raise ValueError("bridge device needs 'url' (ws://host:port/ws)")
    port = cfg.get("port")
    if not port:
        raise ValueError("bridge device needs 'port' (the COM port on the gateway)")
    ser = _BridgeSerial(url, cfg.get("token", ""), port, int(cfg.get("baud", "115200")), timeout=0.05)
    time.sleep(0.3)
    if ser.open_error:
        err = ser.open_error
        ser.close()
        raise ConnectionError("serial-bridge could not open %s: %s" % (port, err))
    return ser


class SerialBridgeSession(SerialSession):
    """Serial console reached over a serial-bridge WebSocket gateway.

    The physical serial port lives on another host running serial-bridge
    (https://github.com/Yo-gurts/serial-bridge). This connects to that
    gateway's WebSocket, opens the port remotely, then reuses SerialSession's
    entire sentinel/handshake/exec machinery via the _BridgeSerial adapter.

    For POSIX/bash serial consoles. For prompt-only shells (RT-Thread msh,
    U-Boot) that have no $?, use transport `prompt_bridge` instead.

    Config keys: url (ws://host:port/ws), token (optional), port (COM port on
    the gateway), baud (default 115200).
    Requires: pip install websocket-client
    """

    def connect(self):
        self.ser = _open_bridge_serial(self.cfg)
        self._provision()


# ==========================================================================
# SESSION: prompt / prompt_bridge  (prompt-based shells: RT-Thread msh, U-Boot…)
# ==========================================================================
DEFAULT_PROMPT = r"msh [^\r\n>]*>"  # RT-Thread msh: "msh />", "msh /mnt>", …


class PromptSession(SerialSession):
    """Persistent shell for a *prompt-based* console that has no POSIX `$?`
    (e.g. RT-Thread msh / FinSH, U-Boot). The bash sentinel protocol can't work
    here, so instead:

      - **Command boundary** = the shell prompt reappearing. This is a regex,
        configurable per device via `prompt` (default matches RT-Thread msh,
        including path changes after `cd`, e.g. `msh /mnt>`). Set it to your
        shell's prompt for others, e.g. U-Boot: `prompt: "=> "`.
      - **Exit code** = heuristic, since these shells expose no real code:
        127 when the output matches `error_pattern` (default detects
        "command not found"), else 0. Override `error_pattern` (regex) to flag
        more failures as non-zero.

    Reuses SerialSession's byte-pipe primitives (_write/_read_until/_drain);
    only the handshake/exec/clean are prompt-based rather than sentinel-based.
    """

    def _prompt(self):
        return self.cfg.get("prompt") or DEFAULT_PROMPT

    def _error_pattern(self):
        return self.cfg.get("error_pattern") or r"command not found|: not found"

    def _handshake(self):
        # No PS1/stty for these shells — just poke and sync to a prompt.
        self.ser.reset_input_buffer()
        self._write("\r")
        try:
            self._read_until(self._prompt(), timeout=10)
        except TimeoutError:
            pass  # some consoles stay silent until a command — tolerate it
        self._drain(0.3)

    def exec(self, command, timeout=DEFAULT_TIMEOUT):
        if not self.connected:
            self.connect()
        self.ser.reset_input_buffer()
        self._write(command + "\r")
        try:
            before, _ = self._read_until(self._prompt(), timeout=timeout)
        except TimeoutError:
            self._interrupt_and_resync()
            raise TimeoutError(
                "command timed out after %ss (long-running/interactive? use `rcmd raw`)" % timeout
            )
        code = 127 if re.search(self._error_pattern(), before) else 0
        return self._clean(before, command), code

    def _interrupt_and_resync(self):
        """Recover after a timeout: Ctrl-C, then resync to a fresh prompt."""
        try:
            self._write("\x03")
            time.sleep(0.3)
            self.ser.reset_input_buffer()
            self._write("\r")
            self._read_until(self._prompt(), timeout=5)
            self._drain(0.2)
        except Exception:
            self.close()

    def _clean(self, out, command):
        # Strip ANSI/CSI escapes (msh colorizes `ls`), normalize EOL, drop the
        # echoed command line and any trailing prompt fragment.
        out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)
        out = out.replace("\r\n", "\n").replace("\r", "\n")
        lines = out.split("\n")
        if lines and lines[0].strip() == command.strip():
            lines = lines[1:]
        out = re.sub(self._prompt(), "", "\n".join(lines))
        return out.strip("\n").rstrip()


class PromptBridgeSession(PromptSession):
    """Prompt-based shell (see PromptSession) reached over a serial-bridge
    WebSocket gateway. This is the transport for an RT-Thread msh / U-Boot
    device whose UART is attached to another host running serial-bridge.

    Config keys: url, token (optional), port, baud, plus PromptSession's
    `prompt` / `error_pattern`. Requires: pip install websocket-client
    """

    def connect(self):
        self.ser = _open_bridge_serial(self.cfg)
        self._provision()


# ==========================================================================
# SESSION: adb  (subprocess pipe to `adb shell`, cross-platform)
# ==========================================================================
class AdbSession:
    """One persistent remote shell over `adb shell` (subprocess pipe).

    Unlike a serial/TTY transport, `adb shell` without -t is a *pipe*: no
    PTY, so commands must end with \\n (not \\r) and stty -echo has no effect.
    We keep a persistent `adb -s <serial> shell` process and drive it with a
    reader thread + queue. The same sentinel mechanism gives us accurate
    exit codes and stateful sessions (cd persists across calls).

    Requires: adb in PATH (Android platform-tools).
    """

    def __init__(self, name, cfg):
        self.name = name
        self.cfg = cfg
        self.proc = None
        self.q = None
        self.connected = False
        self._raw_log = None

    # -- helpers ----------------------------------------------------------

    def _adb_base(self):
        """['adb', '-s', serial] or ['adb'] if no serial configured."""
        serial = self.cfg.get("serial") or self.cfg.get("device")
        if serial:
            return ["adb", "-s", serial]
        return ["adb"]

    def _write(self, text):
        """Write text to the adb shell stdin and log it."""
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("adb shell not connected")
        self.proc.stdin.write(text.encode())
        self.proc.stdin.flush()
        if self._raw_log:
            self._raw_log.write(text)
            self._raw_log.flush()

    def _read_until(self, pattern, timeout=20):
        """Read from the queue until regex pattern is found.

        Returns (before, match). Chunks may arrive split arbitrarily, so we
        accumulate into a buffer and search the whole buffer each time.
        """
        rx = re.compile(pattern)
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if chunk is None:  # EOF — adb shell exited
                raise EOFError("adb shell closed unexpectedly")
            # Null bytes from device-tree/files can glue output to the echoed
            # sentinel line; drop them so line parsing stays clean.
            chunk = chunk.replace("\x00", "")
            buf += chunk
            if self._raw_log:
                self._raw_log.write(chunk)
                self._raw_log.flush()
            m = rx.search(buf)
            if m:
                before = buf[:m.start()]
                return before, m
        raise TimeoutError(
            "adb: timed out waiting for pattern %r after %ss" % (pattern, timeout)
        )

    def _drain(self, duration=0.5):
        """Read and discard all pending output for a short duration."""
        buf = ""
        deadline = time.time() + duration
        while time.time() < deadline:
            try:
                chunk = self.q.get(timeout=0.05)
            except queue.Empty:
                continue
            if chunk is None:
                break
            buf += chunk
            if self._raw_log:
                self._raw_log.write(chunk)
                self._raw_log.flush()
        return buf

    # -- lifecycle --------------------------------------------------------

    def connect(self):
        if self.connected:
            return
        cmd = self._adb_base() + ["shell"]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self._raw_log = open(self._raw_log_path(), "a")
        self.q = queue.Queue()

        def reader():
            while True:
                chunk = self.proc.stdout.read(1024)
                if not chunk:
                    self.q.put(None)
                    break
                self.q.put(chunk.decode(errors="replace"))

        threading.Thread(target=reader, daemon=True).start()

        # Drain boot banner / initial prompt, then handshake
        time.sleep(0.5)
        self._drain(0.5)
        self._handshake()
        self.connected = True

    def _handshake(self):
        """Install clean PS1, sync on ready tokens (pipe: \\n line endings)."""
        ready = "RCMD_READY_%s" % uuid.uuid4().hex[:8]
        self._write(
            "export PS1='' PROMPT_COMMAND='' PAGER=cat GIT_PAGER=cat; "
            "cd ~; echo %s\n" % ready
        )
        self._read_until(ready + r"\r*\n", timeout=20)

        ready2 = "RCMD_SYNC_%s" % uuid.uuid4().hex[:8]
        self._write("echo %s\n" % ready2)
        self._read_until(ready2 + r"\r*\n", timeout=20)

        self._drain(0.5)

    def exec(self, command, timeout=DEFAULT_TIMEOUT):
        """Run one command, return (output, exit_code). Raises on timeout."""
        if not self.connected:
            self.connect()
        # Drain residual output so we don't match a stale sentinel
        self._drain(0.3)
        marker = "___RCMD_%s___" % uuid.uuid4().hex[:12]
        sentinel_cmd = "__rc=$?; echo %s:$__rc" % marker
        # Single write: command + sentinel, \n terminated (adb shell is a pipe)
        self._write(command + "\n" + sentinel_cmd + "\n")
        try:
            before, m = self._read_until(r"%s:(\d+)" % marker, timeout=timeout)
        except (TimeoutError, EOFError):
            self._interrupt_and_resync()
            raise TimeoutError(
                "command timed out after %ss (interactive program? use `rcmd raw`)"
                % timeout
            )
        code = int(m.group(1))
        out = self._clean(before, command)
        return out, code

    def _interrupt_and_resync(self):
        """Recover after a timeout: Ctrl-C, resync, drain."""
        try:
            self._write("\x03")
            time.sleep(0.3)
            self._drain(0.5)
            sync = "RCMD_RESYNC_%s" % uuid.uuid4().hex[:8]
            self._write("echo %s\n" % sync)
            self._read_until(sync + r"\r*\n", timeout=5)
            self._drain(0.3)
        except Exception:
            self.close()

    def _clean(self, out, command):
        # adb shell pipe echoes the command line(s); strip them like serial.
        # adb emits \r\r\n line endings — normalize to \n, collapse blank runs.
        # Output may be glued to the echoed sentinel line by \r or \x00 — cut
        # everything from the echoed "__rc=$?; echo ___RCMD_..." marker onward.
        out = out.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
        idx = out.find("__rc=$?; echo ___RCMD_")
        if idx != -1:
            out = out[:idx]
        lines = out.split("\n")
        cleaned = []
        for line in lines:
            stripped = line.strip()
            if stripped == command.strip():
                continue
            # Drop any line carrying sentinel remnants (echoed command, partial
            # markers glued by \r, or ":$__rc" tails)
            if "___RCMD_" in stripped or stripped.endswith(":$__rc") or re.match(r"^__rc=\$?; echo", stripped):
                continue
            # Skip prompt remnants like "/ #" or "root@host:/#"
            if re.match(r"^/?[^ ]* ?[#$>] $", stripped) or stripped in ("/ #", "#", "$"):
                continue
            cleaned.append(stripped)
        # Drop leading/trailing/consecutive blank lines
        while cleaned and cleaned[0] == "":
            cleaned.pop(0)
        while cleaned and cleaned[-1] == "":
            cleaned.pop()
        result = []
        for line in cleaned:
            if line == "" and result and result[-1] == "":
                continue
            result.append(line)
        return "\n".join(result)

    def raw(self, keys):
        if not self.connected:
            self.connect()
        self._write(keys)
        time.sleep(0.5)
        return self._drain(1.0)

    def _raw_log_path(self):
        return os.path.join(RUN_DIR, "session-%s.log" % self.name)

    def _adb_cmd(self, args):
        """Run `adb [-s serial] <args>`; raise on failure with adb's output."""
        r = subprocess.run(self._adb_base() + args, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("adb failed: %s" % (r.stderr or r.stdout).strip())
        return (r.stdout or "").strip()

    def push(self, local_path, remote_path):
        """adb push (native file transfer)."""
        return self._adb_cmd(["push", local_path, remote_path]) or \
            "pushed %s -> %s:%s" % (local_path, self.name, remote_path)

    def pull(self, remote_path, local_path):
        """adb pull (native file transfer)."""
        return self._adb_cmd(["pull", remote_path, local_path]) or \
            "pulled %s:%s -> %s" % (self.name, remote_path, local_path)

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.terminate()
            except Exception:
                pass
        if self._raw_log:
            try:
                self._raw_log.close()
            except Exception:
                pass
        self.connected = False


# ==========================================================================
# Session factory — route to the right transport
# ==========================================================================
def create_session(name, cfg):
    transport = cfg.get("transport", "ssh")
    if transport == "serial":
        return SerialSession(name, cfg)
    if transport == "serial_bridge":
        return SerialBridgeSession(name, cfg)
    if transport == "prompt":
        return PromptSession(name, cfg)
    if transport == "prompt_bridge":
        return PromptBridgeSession(name, cfg)
    if transport == "adb":
        return AdbSession(name, cfg)
    return Session(name, cfg)


# ==========================================================================
# DAEMON
# ==========================================================================
class Daemon:
    def __init__(self):
        self.config_path = CONFIG_PATH
        self.devices = load_config(CONFIG_PATH)
        self.config_error = None
        self.sessions = {}

    def _reload_config(self):
        """Re-read devices.yaml so edits need no daemon restart (config is tiny).

        A broken edit keeps the last good config; the error is reported by `ls`
        and by unknown-device lookups instead of breaking stop/reset/ping."""
        try:
            self.devices = load_config(self.config_path)
            self.config_error = None
        except Exception as e:
            self.config_error = "%s: %s" % (type(e).__name__, e)

    def get_session(self, name):
        if name not in self.devices:
            self._reload_config()
            if name in self.devices:
                pass
            elif self.config_error:
                raise KeyError("unknown device: %s (devices.yaml error: %s)"
                               % (name, self.config_error))
            else:
                raise KeyError("unknown device: %s" % name)
        if name not in self.sessions:
            self.sessions[name] = create_session(name, self.devices[name])
        return self.sessions[name]

    def handle(self, req):
        action = req.get("action")
        try:
            if action == "exec":
                sess = self.get_session(req["device"])
                out, code = sess.exec(req["command"], req.get("timeout", DEFAULT_TIMEOUT))
                return {"ok": True, "output": out, "exit_code": code}
            if action == "raw":
                sess = self.get_session(req["device"])
                return {"ok": True, "output": sess.raw(req["command"])}
            if action == "push":
                sess = self.get_session(req["device"])
                return {"ok": True, "output": sess.push(req["local"], req["remote"])}
            if action == "pull":
                sess = self.get_session(req["device"])
                return {"ok": True, "output": sess.pull(req["remote"], req["local"])}
            if action == "ls":
                self._reload_config()
                if self.config_error:
                    return {"ok": False, "error": self.config_error}
                items = []
                for n, c in self.devices.items():
                    s = self.sessions.get(n)
                    port = c.get("port")
                    host = c.get("host")
                    items.append(
                        {
                            "device": n,
                            "transport": c.get("transport"),
                            "host": host or port,
                            "port": port if host else None,
                            "connected": bool(s and s.connected),
                        }
                    )
                return {"ok": True, "devices": items, "config": self.config_path}
            if action == "reset":
                self._reload_config()
                if req["device"] in self.sessions:
                    self.sessions[req["device"]].close()
                    del self.sessions[req["device"]]
                return {"ok": True, "output": "session reset"}
            if action == "logs":
                sess = self.get_session(req["device"])
                path = sess._raw_log_path()
                data = ""
                if os.path.exists(path):
                    with open(path) as f:
                        data = f.read()
                n = int(req.get("lines", 200))
                return {"ok": True, "output": "\n".join(data.splitlines()[-n:])}
            if action == "ping":
                return {"ok": True, "output": "pong"}
            if action == "stop":
                return {"ok": True, "output": "stopping", "_stop": True}
            return {"ok": False, "error": "unknown action: %s" % action}
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def serve(self):
        srv = make_server_socket()
        self._log("daemon listening on %s" % ("TCP %s:%d" % (SOCK_HOST, SOCK_PORT) if IS_WINDOWS else SOCK_PATH))
        try:
            while True:
                conn, _ = srv.accept()
                try:
                    data = _recv_msg(conn)
                    req = json.loads(data)
                    resp = self.handle(req)
                    stop = resp.pop("_stop", False)
                    _send_msg(conn, json.dumps(resp))
                    if stop:
                        break
                except Exception as e:
                    try:
                        _send_msg(conn, json.dumps({"ok": False, "error": str(e)}))
                    except Exception:
                        pass
                finally:
                    conn.close()
        finally:
            for s in self.sessions.values():
                s.close()
            srv.close()
            cleanup_socket()

    def _log(self, msg):
        with open(LOG_PATH, "a") as f:
            f.write(msg + "\n")


# --------------------------------------------------------------------------
# length-prefixed socket framing
# --------------------------------------------------------------------------
def _send_msg(conn, text):
    data = text.encode()
    conn.sendall(len(data).to_bytes(4, "big") + data)


def _recv_msg(conn):
    hdr = _recv_n(conn, 4)
    n = int.from_bytes(hdr, "big")
    return _recv_n(conn, n).decode()


def _recv_n(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return buf


# ==========================================================================
# CLIENT SIDE
# ==========================================================================
def ensure_daemon():
    if _try_ping():
        return
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "daemon"],
        stdout=open(LOG_PATH, "a"),
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        # On Windows, CREATE_NEW_PROCESS_GROUP + DETACHED_PROCESS equivalent
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if IS_WINDOWS else 0,
        start_new_session=not IS_WINDOWS,
    )
    for _ in range(50):
        if _try_ping():
            return
        time.sleep(0.1)
    sys.stderr.write("rcmd: daemon failed to start (see %s)\n" % LOG_PATH)
    sys.exit(2)


def _try_ping():
    try:
        return request({"action": "ping"}, retries=0).get("ok")
    except Exception:
        return False


def request(req, retries=1):
    sock = make_client_socket()
    if req.get("action") in ("exec", "raw"):
        sock.settimeout(req.get("timeout", DEFAULT_TIMEOUT) + 10)
    try:
        _send_msg(sock, json.dumps(req))
        return json.loads(_recv_msg(sock))
    except socket.timeout:
        return {"ok": False, "error": "no response from daemon (command still running? try `rcmd reset`)"}
    finally:
        sock.close()


# ==========================================================================
# INTERACTIVE CONNECT (foreground terminal, ssh/telnet only)
#
# Unlike `exec`, an interactive session can't share the daemon's sentinel-based
# pipe: the user needs a real TTY (echo, Ctrl-C, full-screen programs). So this
# runs entirely in the client process and terminates when either side closes.
# ==========================================================================
def _ssh_argv(cfg):
    argv = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
    ]
    if cfg.get("port"):
        argv += ["-p", str(cfg["port"])]
    target = cfg["host"]
    if cfg.get("username"):
        target = "%s@%s" % (cfg["username"], target)
    return argv + [target]


def _telnet_argv(cfg):
    from shutil import which

    binary = which("telnet")
    if binary:
        argv = [binary]
    elif which("busybox"):
        argv = [which("busybox"), "telnet"]
    else:
        return None
    return argv + [str(cfg["host"]), str(cfg.get("port", "23"))]


def _relay_until_done(child):
    """Attach the user's terminal to `child`'s pty until either side closes."""
    import fcntl
    import select
    import signal
    import termios
    import tty

    fd_in = sys.stdin.fileno()
    fd_out = sys.stdout.fileno()
    child_fd = child.child_fd

    old_tty = None
    if os.isatty(fd_in):
        old_tty = termios.tcgetattr(fd_in)
        # TCSADRAIN (not the default TCSAFLUSH): keep anything the user typed
        # before the login handshake finished.
        tty.setraw(fd_in, termios.TCSADRAIN)  # no local echo/line buffering

    def _sync_window(signum, frame):
        try:
            size = fcntl.ioctl(fd_in, termios.TIOCGWINSZ, b"\0" * 8)
            fcntl.ioctl(child_fd, termios.TIOCSWINSZ, size)
        except OSError:
            pass

    prev_winch = signal.signal(signal.SIGWINCH, _sync_window)
    _sync_window(None, None)
    stdin_open = True
    try:
        while True:
            watch = [child_fd] + ([fd_in] if stdin_open else [])
            try:
                readable, _, _ = select.select(watch, [], [], 1.0)
            except (InterruptedError, OSError):
                continue
            if stdin_open and fd_in in readable:
                data = os.read(fd_in, 4096)
                if data:
                    os.write(child_fd, data)
                else:
                    # stdin is a pipe/file that hit EOF: emulate Ctrl-D so the
                    # remote shell exits instead of leaving us hanging.
                    os.write(child_fd, b"\x04")
                    stdin_open = False
            if child_fd in readable:
                try:
                    data = os.read(child_fd, 65536)
                except OSError:  # EIO once the pty's peer is gone
                    data = b""
                if not data:  # remote shell exited
                    break
                os.write(fd_out, data)
    finally:
        if old_tty is not None:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old_tty)
        signal.signal(signal.SIGWINCH, prev_winch)
        try:
            child.close(force=True)
        except Exception:
            pass
    return 0


def _spawn_and_relay(name, argv, cfg):
    """Spawn argv under a pty, optionally answer login/password, then relay."""
    import pexpect

    password = cfg.get("password")
    password_prompt = cfg.get("password_prompt", "[Pp]assword:").encode()
    shell_prompt = cfg.get("shell_prompt", "[#$] ").encode()

    try:
        # echo=False: the remote pty echoes; the local pty must not (double echo)
        child = pexpect.spawn(argv[0], argv[1:], encoding=None, timeout=20, echo=False)
    except Exception as e:
        sys.stderr.write("rcmd: cannot start %s: %s\n" % (argv[0], e))
        return 3

    try:
        if cfg.get("login_prompt"):
            child.expect(cfg["login_prompt"].encode(), timeout=20)
            child.sendline(cfg.get("username", "").encode())
        if password:
            # A key-authenticated ssh (or autologin telnet) lands on the shell
            # directly, so accept either prompt.
            idx = child.expect([password_prompt, shell_prompt], timeout=20)
            if idx == 0:
                child.sendline(password.encode())
        # Show whatever the login produced (banner + prompt); relay takes over.
        seen = (child.before or b"") + (child.after or b"")
        if seen:
            os.write(sys.stdout.fileno(), seen)
    except pexpect.TIMEOUT:
        sys.stderr.write("rcmd: %s: login prompt not seen, handing over anyway\n" % name)
        if child.before:
            os.write(sys.stdout.fileno(), child.before)
    except pexpect.EOF:
        child.close(force=True)
        sys.stderr.write("rcmd: %s: connection closed during login\n" % name)
        return 3
    return _relay_until_done(child)


def cmd_connect(name):
    try:
        devices = load_config(CONFIG_PATH)
    except OSError as e:
        sys.stderr.write("rcmd: cannot read config %s: %s\n" % (CONFIG_PATH, e))
        return 2
    if name not in devices:
        sys.stderr.write("rcmd: unknown device %r (try `rcmd ls`)\n" % name)
        return 2
    cfg = devices[name]
    transport = cfg.get("transport", "ssh")
    password = cfg.get("password")

    if transport == "ssh":
        argv = _ssh_argv(cfg)
        if password:
            from shutil import which

            if which("sshpass"):
                # `-e` keeps the password off the command line (no `ps` leak).
                os.environ["SSHPASS"] = password
                try:
                    os.execvp("sshpass", ["sshpass", "-e"] + argv)
                except OSError:
                    pass  # fall back to the pexpect path below
            return _spawn_and_relay(name, argv, cfg)
        # Key/agent auth: run ssh natively; it prompts on the TTY if needed.
        try:
            os.execvp(argv[0], argv)
        except OSError as e:
            sys.stderr.write("rcmd: cannot exec %s: %s\n" % (argv[0], e))
            return 3

    if transport == "telnet":
        argv = _telnet_argv(cfg)
        if not argv:
            sys.stderr.write("rcmd: telnet not found (install telnet or busybox)\n")
            return 3
        return _spawn_and_relay(name, argv, cfg)

    sys.stderr.write(
        "rcmd: `connect` supports ssh/telnet only (device %s uses %s)\n"
        % (name, transport)
    )
    return 2


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = argv[0]

    if cmd == "daemon":
        Daemon().serve()
        return 0

    if cmd == "stop":
        try:
            print(request({"action": "stop"}).get("output", ""))
        except Exception:
            print("daemon not running")
        return 0

    # Interactive connect owns the terminal — no daemon involved.
    if cmd == "connect":
        if len(argv) < 2:
            sys.stderr.write("usage: rcmd connect <device>\n")
            return 2
        return cmd_connect(argv[1])

    ensure_daemon()

    if cmd == "exec":
        if len(argv) < 3:
            sys.stderr.write("usage: rcmd exec <device> <command> [-t <seconds>]\n")
            return 2
        device, command = argv[1], argv[2]
        timeout = DEFAULT_TIMEOUT
        if "-t" in argv[3:]:
            timeout = int(argv[argv.index("-t") + 1])
        resp = request(
            {
                "action": "exec",
                "device": device,
                "command": command,
                "timeout": timeout,
            }
        )
        if not resp.get("ok"):
            sys.stderr.write("rcmd: %s\n" % resp.get("error"))
            return 3
        sys.stdout.write(resp["output"])
        if resp["output"] and not resp["output"].endswith("\n"):
            sys.stdout.write("\n")
        return resp["exit_code"]

    if cmd == "push":
        if len(argv) < 4:
            sys.stderr.write("usage: rcmd push <device> <local> <remote>\n")
            return 2
        # The daemon opens the file, and its cwd is fixed at spawn time —
        # resolve relative paths here, in the caller's cwd, or they break.
        local = os.path.abspath(argv[2])
        resp = request({"action": "push", "device": argv[1], "local": local, "remote": argv[3]})
        if not resp.get("ok"):
            sys.stderr.write("rcmd: %s\n" % resp.get("error"))
            return 3
        print(resp["output"])
        return 0

    if cmd == "pull":
        if len(argv) < 4:
            sys.stderr.write("usage: rcmd pull <device> <remote> <local>\n")
            return 2
        local = os.path.abspath(argv[3])
        resp = request({"action": "pull", "device": argv[1], "remote": argv[2], "local": local})
        if not resp.get("ok"):
            sys.stderr.write("rcmd: %s\n" % resp.get("error"))
            return 3
        print(resp["output"])
        return 0

    if cmd == "raw":
        device, keys = argv[1], argv[2]
        resp = request({"action": "raw", "device": device, "command": keys})
        sys.stdout.write(resp.get("output", ""))
        return 0 if resp.get("ok") else 3

    if cmd == "ls":
        resp = request({"action": "ls"})
        cfg = resp.get("config")
        if cfg:
            print("config: %s" % cfg)
        for d in resp.get("devices", []):
            state = "connected" if d["connected"] else "idle"
            target = d["host"]
            if d.get("port"):
                target = "%s:%s" % (target, d["port"])
            print("%-10s %-7s %-21s %s" % (d["device"], d["transport"], target, state))
        return 0

    if cmd == "reset":
        resp = request({"action": "reset", "device": argv[1]})
        print(resp.get("output") or resp.get("error"))
        return 0 if resp.get("ok") else 3

    if cmd == "logs":
        lines = argv[2] if len(argv) > 2 else "200"
        resp = request({"action": "logs", "device": argv[1], "lines": lines})
        print(resp.get("output") or resp.get("error"))
        return 0 if resp.get("ok") else 3

    sys.stderr.write("rcmd: unknown command %r (try `rcmd --help`)\n" % cmd)
    return 2


def _maybe_reexec_venv():
    """If a sibling `.venv` exists and we're not already running inside it,
    re-exec under that venv's Python.

    rcmd's deps (pyserial / websocket-client / pexpect) are best isolated in a
    venv to avoid clashing with system packages (e.g. yoctools pinning an older
    ruamel.yaml). Because the daemon is spawned with sys.executable, switching
    the interpreter here means both the client *and* the daemon pick up the
    venv automatically. Run `./setup_venv.sh` once to create it.
    """
    here = os.path.dirname(os.path.realpath(__file__))
    venv_dir = os.path.join(here, ".venv")
    bindir = "Scripts" if IS_WINDOWS else "bin"
    venv_py = os.path.join(venv_dir, bindir, "python.exe" if IS_WINDOWS else "python")
    if not os.path.exists(venv_py):
        return  # no venv → use the current interpreter as before
    # sys.prefix points at the venv dir when we're already inside it (reliable
    # even though venv/bin/python may symlink back to the system python).
    if os.path.realpath(sys.prefix) == os.path.realpath(venv_dir):
        return
    try:
        os.execv(venv_py, [venv_py, os.path.realpath(__file__)] + sys.argv[1:])
    except OSError:
        pass  # fall back to the current interpreter


if __name__ == "__main__":
    _maybe_reexec_venv()
    sys.exit(main(sys.argv[1:]))
