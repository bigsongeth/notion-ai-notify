#!/usr/bin/env python3
"""
notion-ai-notify — desktop notifications for Notion AI replies on macOS.

Notion's AI quick chat (Cmd+Shift+J) finishes silently: no sound, no banner,
nothing. This watches network traffic to detect when a reply has finished
streaming, and fires a native notification.

Because it watches traffic rather than the window, it still works when you
dismiss the AI panel and let the answer finish in the background — which is
exactly when a notification matters most.

Why traffic? Notion keeps AI conversation state server-side. Nothing usable
lands locally: the desktop logs contain only telemetry, and the local
notion.db keeps its `thread` / `thread_message` tables permanently empty.
Network traffic is the only local trace of "the reply is streaming".

Two backends, auto-selected:
  · clash  — reads per-connection stats from a Clash/mihomo unix socket.
             More precise: can isolate app.notion.com from the message-sync
             channel. Used automatically when the socket is present.
  · nettop — reads per-process traffic via macOS's built-in nettop(1).
             Zero dependencies, works for everyone, slightly noisier.

License: MIT
"""
import json
import os
import pty
import re
import select
import socket
import subprocess
import sys
import threading
import time

VERSION = "1.0.0"
BASE = os.path.dirname(os.path.abspath(__file__))

# ── Configuration ────────────────────────────────────────────────────────────
# Defaults below are overridden by config.json next to this file, which is in
# turn overridden by NOTION_AI_NOTIFY_* environment variables.
DEFAULTS = {
    # Detection thresholds. See "Tuning" in the README.
    "flow_min_bytes": 1000,   # per-second downstream above this counts as "streaming"
    "streak_enter": 5,        # consecutive streaming seconds before we trust it
    "idle_seconds": 5,        # consecutive quiet seconds that mean "finished"
    "poll_interval": 1.0,

    # nettop is noisier than clash because per-process traffic bundles the
    # message-sync channel in with the reply stream, so it gets its own floor.
    "nettop_flow_min_bytes": 3000,

    "backend": "auto",        # auto | clash | nettop
    "clash_socket": "/tmp/verge/verge-mihomo.sock",

    "health_check_seconds": 600,
    "no_traffic_alert_seconds": 1800,
    "alert_cooldown_seconds": 3600,

    "notify_sound": "Glass",
    "alert_sound": "Basso",
    "debug": False,
}


def load_config():
    cfg = dict(DEFAULTS)
    path = os.path.join(BASE, "config.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"config.json is not valid JSON, using defaults: {e}", file=sys.stderr)
    for key in list(cfg):
        env = os.environ.get("NOTION_AI_NOTIFY_" + key.upper())
        if env is None:
            continue
        default = DEFAULTS[key]
        try:
            if isinstance(default, bool):
                cfg[key] = env.lower() in ("1", "true", "yes")
            elif isinstance(default, int):
                cfg[key] = int(env)
            elif isinstance(default, float):
                cfg[key] = float(env)
            else:
                cfg[key] = env
        except ValueError:
            pass
    return cfg


CFG = load_config()
LOG_PATH = os.path.join(BASE, "logs", "watcher.log")
STATE_PATH = os.path.join(BASE, "logs", "state.json")
LOG_MAX_BYTES = 2 * 1024 * 1024


# ── Logging / notifications ──────────────────────────────────────────────────
def log(msg):
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}\n"
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX_BYTES:
            with open(LOG_PATH) as f:
                tail = f.readlines()[-2000:]
            with open(LOG_PATH, "w") as f:
                f.writelines(tail)
        with open(LOG_PATH, "a") as f:
            f.write(line)
    except Exception:
        pass
    if CFG["debug"]:
        sys.stdout.write(line)
        sys.stdout.flush()


def _find_terminal_notifier():
    for p in ("/opt/homebrew/bin/terminal-notifier", "/usr/local/bin/terminal-notifier"):
        if os.path.exists(p):
            return p
    try:
        r = subprocess.run(["/usr/bin/which", "terminal-notifier"],
                           capture_output=True, timeout=5)
        if r.returncode == 0:
            return r.stdout.decode().strip()
    except Exception:
        pass
    return None


TERMINAL_NOTIFIER = _find_terminal_notifier()


def notify(title, message, sound=None):
    """Prefer terminal-notifier; fall back to osascript so there are no
    required dependencies."""
    sound = sound or CFG["notify_sound"]
    try:
        if TERMINAL_NOTIFIER:
            subprocess.run([TERMINAL_NOTIFIER, "-title", title, "-message", message,
                            "-sound", sound, "-group", "notion-ai-notify"],
                           capture_output=True, timeout=10)
        else:
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(["/usr/bin/osascript", "-e",
                            f'display notification "{esc(message)}" '
                            f'with title "{esc(title)}" sound name "{esc(sound)}"'],
                           capture_output=True, timeout=10)
    except Exception as e:
        log(f"failed to post notification: {e}")


_alerted = {}


def alert(key, title, message):
    """Alerts are deduplicated per key so a persistent fault can't spam."""
    now = time.time()
    if now - _alerted.get(key, 0) < CFG["alert_cooldown_seconds"]:
        return
    _alerted[key] = now
    log(f"ALERT[{key}] {message}")
    notify(title, message, sound=CFG["alert_sound"])


def save_state(**kv):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w") as f:
            json.dump(kv, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def notion_running():
    try:
        return subprocess.run(["/usr/bin/pgrep", "-x", "Notion"],
                              capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


# ── Backends ─────────────────────────────────────────────────────────────────
# Each backend exposes take() -> (primary, extra, ok):
#   primary — downstream bytes since the last call, used for detection
#   extra   — downstream bytes on secondary channels, logged only
#   ok      — False when the data source is unreachable this round
class ClashBackend:
    """Reads per-connection counters from a Clash/mihomo unix socket.

    Precise enough to isolate app.notion.com (the reply stream) from the
    message-sync channel, whose bursts fire the moment you *send* a question
    and would otherwise be mistaken for a finished reply.
    """
    name = "clash"

    def __init__(self, sock_path):
        self.sock_path = sock_path
        self.prev = {}
        self.fails = 0

    @staticmethod
    def available(sock_path):
        if not os.path.exists(sock_path):
            return False
        try:
            ClashBackend(sock_path)._query()
            return True
        except Exception:
            return False

    def _query(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect(self.sock_path)
            s.sendall(b"GET /connections HTTP/1.1\r\nHost: localhost\r\n"
                      b"Connection: close\r\n\r\n")
            buf = b""
            while True:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        body = buf.split(b"\r\n\r\n", 1)[1]
        if not body.startswith(b"{"):          # chunked transfer, strip size lines
            parts, out = body.split(b"\r\n"), b""
            for i, p in enumerate(parts):
                if i % 2 == 1:
                    out += p
            body = out
        return json.loads(body)["connections"]

    def take(self):
        try:
            conns = self._query()
            if self.fails >= 3:
                log("clash socket recovered")
            self.fails = 0
        except Exception as e:
            self.fails += 1
            self.prev = {}      # counters are stale; drop the baseline
            if self.fails == 3:
                log(f"clash socket unreadable x3: {e}")
            return 0, 0, False

        now, primary, extra, seen = {}, 0, 0, False
        for c in conns:
            host = c["metadata"].get("host") or c["metadata"].get("destinationIP") or ""
            if "notion" not in host or "splunk" in host:   # splunk = telemetry upload
                continue
            seen = True
            cid = c["id"]
            now[cid] = c["download"]
            delta = c["download"] - self.prev.get(cid, c["download"])
            if delta <= 0:
                continue
            if host.startswith("app.notion"):
                primary += delta
            else:
                extra += delta
        self.prev = now
        return primary, extra, seen or bool(conns)


class NettopBackend:
    """Reads per-process traffic from macOS's built-in nettop(1).

    No proxy required, so this works on any Mac. The tradeoff is granularity:
    per-process totals bundle the reply stream together with message sync, so
    the threshold has to sit higher. The streak rule still separates the two,
    because sync bursts last 1-3 seconds while a real reply streams for tens
    of seconds.

    nettop -d emits per-interval deltas; a reader thread accumulates them and
    take() drains the accumulator.

    nettop must be given a pty rather than a pipe. Writing to a pipe, its
    output is block-buffered, so ~9 seconds of samples arrive at once as a
    single spike with silence in between — which destroys the streak logic
    (most seconds read zero and look like the reply finished). A pty makes it
    line-buffered, and `-L` keeps the CSV format even on a terminal.
    """
    name = "nettop"

    # "Notion Helper.79046,1387,1462," — Notion Calendar is a separate app.
    LINE = re.compile(r"^(?P<proc>[^,]+)\.(?P<pid>\d+),(?P<in>\d+),(?P<out>\d+),")

    def __init__(self):
        self.lock = threading.Lock()
        self.acc_in = 0
        self.proc = None
        self.master_fd = None
        self.alive = False
        self._start()

    @staticmethod
    def available():
        return os.path.exists("/usr/bin/nettop")

    def _start(self):
        master_fd, slave_fd = pty.openpty()
        self.proc = subprocess.Popen(
            ["/usr/bin/nettop", "-P", "-x", "-d", "-L", "0", "-s", "1",
             "-J", "bytes_in,bytes_out"],
            stdout=slave_fd, stderr=subprocess.DEVNULL, close_fds=True)
        os.close(slave_fd)
        self.master_fd = master_fd
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def _iter_lines(self):
        buf = b""
        while True:
            try:
                r, _, _ = select.select([self.master_fd], [], [], 5)
            except Exception:
                return
            if not r:
                if self.proc.poll() is not None:
                    return
                continue
            try:
                chunk = os.read(self.master_fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield line.decode(errors="ignore").strip()

    def _reader(self):
        first_seen = set()
        try:
            for line in self._iter_lines():
                m = self.LINE.match(line)
                if not m:
                    continue
                proc = m.group("proc")
                if "Notion" not in proc or "Calendar" in proc:
                    continue
                key = proc + m.group("pid")
                if key not in first_seen:
                    # nettop's first row per process is a cumulative total,
                    # not a delta — discard it or it lands as a huge spike.
                    first_seen.add(key)
                    continue
                with self.lock:
                    self.acc_in += int(m.group("in"))
        except Exception as e:
            log(f"nettop reader stopped: {e}")
        finally:
            self.alive = False
            try:
                if self.master_fd is not None:
                    os.close(self.master_fd)
            except OSError:
                pass
            try:
                self.proc.terminate()
            except Exception:
                pass

    def take(self):
        if not self.alive:
            log("nettop exited, restarting")
            try:
                self._start()
            except Exception as e:
                log(f"failed to restart nettop: {e}")
                return 0, 0, False
            return 0, 0, True
        with self.lock:
            v, self.acc_in = self.acc_in, 0
        return v, 0, True


def pick_backend(cfg):
    want = cfg["backend"]
    if want == "clash":
        return ClashBackend(cfg["clash_socket"])
    if want == "nettop":
        return NettopBackend()
    if ClashBackend.available(cfg["clash_socket"]):
        log(f"backend=clash (socket at {cfg['clash_socket']})")
        return ClashBackend(cfg["clash_socket"])
    if NettopBackend.available():
        log("backend=nettop (no clash socket found)")
        return NettopBackend()
    raise RuntimeError("no usable backend: nettop is missing and clash is unreachable")


# ── Detection state machine ──────────────────────────────────────────────────
def main():
    log(f"══ notion-ai-notify v{VERSION} starting ══")
    if not TERMINAL_NOTIFIER:
        log("terminal-notifier not found, falling back to osascript")

    backend = pick_backend(CFG)
    flow_min = (CFG["nettop_flow_min_bytes"] if backend.name == "nettop"
                else CFG["flow_min_bytes"])
    streak_enter, idle_max = CFG["streak_enter"], CFG["idle_seconds"]
    log(f"thresholds: enter={streak_enter}s over {flow_min}B/s, "
        f"finish={idle_max}s quiet")

    state, streak, idle, total, secs = "idle", 0, 0, 0, 0
    start_ts = None
    down_rounds = 0
    last_health, last_traffic = 0, time.time()
    done_count, last_done = 0, None

    while True:
        primary, extra, ok = backend.take()

        if not ok:
            down_rounds += 1
            state, streak = "idle", 0
            if down_rounds == 30:
                alert("source_down",
                      "Notion AI notifier is blind",
                      f"Cannot read the {backend.name} data source. "
                      "Reply notifications are not working.")
                save_state(healthy=False, reason=f"{backend.name}_unreachable",
                           backend=backend.name, updated=time.strftime("%F %T"))
            time.sleep(CFG["poll_interval"])
            continue
        if down_rounds >= 30:
            log("data source recovered")
        down_rounds = 0
        if primary or extra:
            last_traffic = time.time()

        streaming = primary > flow_min

        if state == "idle":
            if streaming:
                streak += 1
                total += primary + extra
                if streak == 1:
                    start_ts, secs = time.strftime("%H:%M:%S"), 0
                if CFG["debug"]:
                    log(f"  warmup {streak}/{streak_enter} down={primary} extra={extra}")
                if streak >= streak_enter:
                    state, idle = "busy", 0
                    log(f"▶ reply streaming (started {start_ts})")
            else:
                if streak and CFG["debug"]:
                    log(f"  warmup aborted at {streak} (down={primary})")
                streak, total = 0, 0
        else:
            secs += 1
            total += primary + extra
            if streaming:
                idle = 0
                if CFG["debug"]:
                    log(f"  down={primary} extra={extra} total={total}")
            else:
                idle += 1
                if idle >= idle_max:
                    dur = secs - idle_max
                    kb = total // 1024
                    log(f"■ reply finished: {dur}s, {kb}KB")
                    notify("Notion AI reply is ready",
                           f"Finished in about {dur}s ({kb} KB)")
                    done_count += 1
                    last_done = time.strftime("%F %T")
                    state, streak, total = "idle", 0, 0

        # ── Health self-check ──
        if time.time() - last_health > CFG["health_check_seconds"]:
            last_health = time.time()
            healthy, reason = True, "ok"
            if backend.name == "clash" and not os.path.exists(CFG["clash_socket"]):
                healthy, reason = False, "clash_socket_missing"
                alert("sock_missing", "Notion AI notifier is blind",
                      f"{CFG['clash_socket']} no longer exists. Did Clash restart?")
            elif notion_running() and time.time() - last_traffic > CFG["no_traffic_alert_seconds"]:
                # The dangerous failure mode: everything looks fine, but no
                # Notion traffic is visible, so replies will never be detected.
                healthy, reason = False, "no_notion_traffic"
                mins = CFG["no_traffic_alert_seconds"] // 60
                alert("no_traffic", "Notion AI notifier sees no traffic",
                      f"Notion is running but no traffic has been visible for "
                      f"{mins} minutes. On the clash backend this usually means "
                      "Notion stopped going through the proxy.")
            save_state(healthy=healthy, reason=reason, backend=backend.name,
                       state=state, done_count=done_count, last_done=last_done,
                       version=VERSION, updated=time.strftime("%F %T"))

        time.sleep(CFG["poll_interval"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("══ stopped ══")
    except Exception as e:
        log(f"!! crashed: {e!r}")
        raise
