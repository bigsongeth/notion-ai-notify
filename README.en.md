# notion-ai-notify

> **Project status: Archived (2026-10-18)**
>
> Notion has introduced native notification functionality that covers this project's core use case. The project has served its purpose and is no longer actively maintained. The repository is preserved for technical reference; no further releases or feature development are planned. Thanks to everyone who used, contributed to, or learned from it.

Desktop notifications for Notion AI replies on macOS.

When this project was created, Notion's AI quick chat (`Cmd+Shift+J`) finished
**without a completion notification** — no sound or banner. After asking a question,
you had to keep switching back to check whether the answer was ready.

This is a small launchd agent that fires a native notification the moment a reply
finishes streaming.

**It keeps working after you dismiss the AI panel.** Notion continues generating in
the background, which is exactly the case where a notification matters most — and
exactly the case that window-watching approaches cannot handle.

[中文说明](README.md)

---

## Install

```bash
git clone https://github.com/bigsongeth/notion-ai-notify.git
cd notion-ai-notify
./install.sh
```

That's it. No dependencies beyond what macOS already ships — `install.sh` registers
a launchd agent that starts at login and restarts itself if it dies.

The first time a notification fires, macOS may ask you to allow notifications for
`terminal-notifier` (or `Script Editor` if you don't have terminal-notifier).
Approve it, or you'll never see anything.

```bash
./uninstall.sh   # remove the agent
```

## How it works

Notion keeps AI conversation state **server-side**. Nothing usable lands on your
machine — these are all dead ends, verified by inspection:

| Where you'd expect to find it | What's actually there |
|---|---|
| `~/Library/Logs/Notion/*.log` | Performance telemetry only. No AI request lifecycle. |
| `notion.db` → `thread`, `thread_message` | Permanently **0 rows**. |
| `notion.db` → `records` during generation | New rows appear, but their `record_value` is just `{"role":"editor"}` — permission placeholders, not content. |
| Accessibility API | Only works while the window is open. Useless for background generation. |

So the only local trace of "a reply is streaming" is **network traffic**. While the
model streams tokens, Notion's connection carries a steady downstream flow that
stops the instant generation ends. That edge is the notification trigger.

### Detection rule

| Phase | Condition |
|---|---|
| Enter "streaming" | Downstream exceeds `flow_min_bytes` for `streak_enter` consecutive seconds |
| Declare "finished" | Downstream stays below the floor for `idle_seconds` consecutive seconds |

Two design decisions, both learned the hard way:

**1. Only downstream traffic counts.** Editing a page is upstream-dominated, so
normal editing can't trigger a false alarm.

**2. Sync bursts must not count as generation.** Notion's message-sync channel
(`msgstore-*`) fires a several-tens-of-KB burst *the moment you send your question*.
An early version treated that as "reply finished" and notified instantly, before
the AI had written a single word. The real signal isn't a spike — it's a **plateau**:
`app.notion.com` streaming steadily at 4-7 KB/s for tens of seconds. Requiring a
multi-second streak is what separates them, since sync bursts last 1-3 seconds.

### Backends

Selected automatically; override with `backend` in `config.json`.

| Backend | Requires | Notes |
|---|---|---|
| `clash` | A running Clash/mihomo with a unix socket | **More precise.** Sees per-connection stats, so it can isolate `app.notion.com` from the sync channel. Used automatically when the socket exists. |
| `nettop` | Nothing — `nettop(1)` ships with macOS | **Works everywhere.** Per-process granularity only, so sync traffic is bundled in and the threshold sits higher. |

> **Implementation note if you're reusing this idea:** `nettop` must be handed a
> **pty**, not a pipe. Against a pipe its output is block-buffered, so roughly nine
> seconds of samples arrive at once as a single spike followed by silence — which
> quietly destroys any streak-based logic, because most seconds read zero and look
> like the stream ended. `-L` keeps the CSV format even on a terminal, so a pty
> costs nothing.

## Tuning

Copy `config.example.json` to `config.json`, edit, then restart:

```bash
launchctl kickstart -k gui/$(id -u)/com.notion-ai-notify
```

- **Short replies don't notify.** A two-word answer streams for less than
  `streak_enter` seconds and never crosses the bar. Lower `streak_enter` to 3 to
  catch them, at the cost of more false positives. The shipped default deliberately
  prefers *missing a short reply* over *interrupting you for nothing*.
- **Too many false alarms.** Raise `streak_enter`, or raise the `*_flow_min_bytes`
  floor.
- Every key also accepts an env var: `NOTION_AI_NOTIFY_STREAK_ENTER=3`, etc.

## Health checks

The dangerous failure mode isn't a crash — it's going **silently blind**. If the
data source breaks, you'd get no notifications and no errors, and you'd assume the
AI was just slow. So it self-checks every 10 minutes and alerts (with a distinct
`Basso` sound, versus `Glass` for normal notifications):

- data source unreadable for 30+ seconds
- clash socket file disappeared (Clash restarted?)
- **Notion is running but no traffic has been visible for 30 minutes** — on the
  clash backend this usually means Notion stopped going through the proxy

```bash
cat logs/state.json     # health, backend in use, replies detected so far
tail -f logs/watcher.log
```

Debug mode logs every sampled second — useful for retuning thresholds:

```bash
NOTION_AI_NOTIFY_DEBUG=1 /usr/bin/python3 notion_ai_notify.py
```

## Limitations

- **The notification doesn't carry the answer**, only "it's done". Extracting
  content would require decrypting traffic (mitmproxy + a trusted cert), which is
  an order of magnitude more invasive.
- **Very short replies are missed** (see Tuning).
- **Concurrent conversations aren't distinguished.** Two questions in flight
  produce one notification.
- **Untested:** loading a very large page or uploading a big attachment may produce
  a sustained download that looks like generation.
- macOS only.

## Field data

Clash backend, default thresholds, real conversations:

```
reply A   ~12s / ~590KB   → notified
reply B    ~9s / ~360KB   → notified
reply C   ~14s / ~680KB   → notified

11 sync-noise bursts in the same session  → all correctly ignored
1 miss: a two-word reply, streamed for under 5s
```

During generation `app.notion.com` holds a steady 3-15 KB/s for the whole reply,
while sync bursts spike hard but last only 1-3 seconds. That gap is what the streak
rule exploits.

### Backend cross-check

Both backends sampled the same reply simultaneously, then the recording was replayed
through the state machine at different thresholds:

```
clash  (floor 1000 B/s)  → 1 detection, 45s   
nettop (floor 3000 B/s)  → 1 detection, 41s   agrees with clash (2s sampling lag)
nettop (floor 5000 B/s)  → 2 detections       splits one reply into two
```

Per-process totals track the sum of the per-connection streams closely, which is why
`nettop` works at all despite its coarser view. Note that raising its floor makes
things *worse*: a mid-reply lull drops below the bar and gets misread as the end.
Zero false positives across the 279-second window, which contained several sync
bursts.

Sample size is still small. If you tune `nettop_flow_min_bytes`, please open an issue
with the value that worked for you.

## License

MIT
