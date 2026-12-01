# Web controller

Every kiosk serves a small page on port **8080** that controls what the TV shows:

| Button | What it does |
|---|---|
| **Refresh page** | Reloads the page on the TV. |
| **Open a page** | Opens the address you type. The kiosk keeps it: after a restart or a reboot it comes back to that page. |
| **Back to the default page** | Forgets the opened page and goes back to the kiosk's default (`KIOSK_URL` in `/etc/tvwalle/kiosk.conf`, normally the TV dashboard). |
| **Restart browser** | Closes and reopens Firefox. The screen goes dark for a few seconds. Use it when the page is stuck. |
| **Check for updates** | Asks GitHub whether a newer TVWallE release is out, and says which. |
| **Update now** | Installs the latest signed release now instead of at the nightly restart. The screen restarts once it's installed (a few minutes); this page comes back by itself. See [UPDATES.md](UPDATES.md). |
| **Sound goes to** | The screen (HDMI / DisplayPort, the default) or this PC's audio jack (speakers plugged into the PC). The other one is switched off. Kept after restarts. |
| **Volume, Mute** | The volume of the output in use, 0 to 100%, and mute. Kept after restarts (each output keeps its own). The TV's remote still sets how loud on top of it. |
| **Play a test tone** | Plays a 2-second tone on the output in use, to check the sound from here. |

The top card shows what is on the screen right now (title and address) and whether that page was opened from here, with a link to the **Network** page. The **Sound** card says what the sound plays through and which screen with sound is connected. The **Software** card shows the installed TVWallE version, the last update (when, how it started, what happened) and the last check.

## The Network page

`http://<kiosk address>:8080/network`, or the link in the top card: every request the kiosk's Firefox makes, like the Network panel in Firefox's own developer tools, newest first.

- **Each row**: when it started, its status, method, domain, path, kind (page, script, fetch, xmlhttprequest, image…), size and time taken.
- **Requests still waiting** show their running time ("waiting 2 min 13 s"). Waiting more than 5 seconds, failed (with Firefox's reason, such as `NS_ERROR_NET_TIMEOUT`) and answers of 400 or more are **problems**, in red; **Problems only** shows just those.
- **Click a row** for the full address and its timing: looking up the address (DNS), connecting, securing the connection (TLS), waiting for the server, receiving the answer.
- **Filter** narrows by address, method or status; **Pause** freezes the view; **Clear** empties the list.
- It keeps the **last 1,000 requests** in the controller's memory, from the moment the controller connected to the browser (so it shows what happened before you opened the page); a controller restart starts a new list.
- **No secrets**: no request or answer contents and no headers are kept, a user name or password in an address is dropped, and values of token-like parameters (`token`, `key`, `code`, `sig`, `auth`, `session`, `sid`…) show as `…`.

Three row states besides waiting, done and failed come from how Firefox reports requests:

- **started before recording**: it was already under way when the controller connected (a controller start), so Firefox may never report its end. Not a problem.
- **no answer recorded**: still waiting when the browser connection ended (a browser restart, usually).
- A request Firefox started but never reported as finished (it does that for the page itself and its preloaded scripts) is checked after 5 seconds against the page's own record of finished downloads; if the page has it, the row shows done, with a note in its details. A request that is really stuck isn't in that record, so it stays waiting.

Tested on the test VM by silently dropping the traffic to BobPublic's address (`iptables … -j DROP`): the dashboard's request showed "waiting" with its running time and as a problem, and completed about 20 seconds after the traffic came back.

## Set the password (once per kiosk)

On the kiosk, or from the Mac over SSH:

```bash
ssh -t tvwalle-vm sudo tvwalle-passwd
```

It asks for the password twice (8 characters at least). Run it again any time to change it. The page refuses every sign-in until a password is set.

## Open it

In a browser on the office network: `http://<kiosk address>:8080` (the setup script prints the address at the end; for the dev VM it's http://192.168.64.3:8080). Sign in with the password. You stay signed in for 12 hours, or until you sign out or the controller restarts.

**Without the password, from a computer with SSH access to the kiosk:**

```bash
ssh -N -L 8080:127.0.0.1:8080 tvwalle-vm
```

Then open http://localhost:8080. Requests that reach the controller from the kiosk itself skip the password, since anyone who can SSH in already has full control of the machine.

## How it works

- **Firefox runs with WebDriver BiDi on** (`--remote-debugging-port 9222`), Firefox's standard remote-control protocol, listening on 127.0.0.1:9222 only. `kiosk-session` also writes `user_pref("remote.prefs.recommended", false)` so it doesn't switch on the preferences meant for automated tests. (Until 1.3 it was Marionette on port 2828.)
- **The controller** is one Python file using only the standard library (`/usr/local/lib/tvwalle/controller.py`), run by `tvwalle-controller.service` as the user `tvwalle-ctl`. It keeps **one BiDi session** open for as long as both run: the session records the network traffic (the Network page) and carries the buttons (refresh, open a page, what's on screen). One session because Firefox allows only one at a time: a second is refused, and a Marionette session ends the BiDi one (measured on Firefox ESR 153).
- **Only "session.end" ends a session.** A connection that drops (the controller killed) leaves it open until Firefox restarts, and Firefox refuses a new one. So the controller ends its session whenever it stops (systemd, an update), and a controller that finds the browser held by a session it can't reach restarts the browser itself, at most once every 10 minutes (the time is kept in `/var/lib/tvwalle/stuck-session-restart`, so a controller that keeps crashing can't restart the browser each time). In between, the page says so and **Restart browser** frees it at once.
- **Sound** runs in the kiosk user's session, which the controller can't reach. Each sound action (`status`, `volume-75`, `mute-on`, `output-pc`, `tone`…) starts `tvwalle-sound@<action>.service`, which runs `/usr/local/lib/tvwalle/kiosk-sound` as the kiosk user and leaves its answer in `/run/tvwalle-sound/status.json`. "This PC's audio jack" is a WirePlumber settings file in the kiosk user's settings ([SOUND.md](SOUND.md)).
- **The opened page** is saved in `/var/lib/tvwalle/url`. `kiosk-session` opens that page first, then `KIOSK_URL`, then the TV dashboard.
- **Restart browser** runs `systemctl restart tvwalle-kiosk.service`, and **Update now** `systemctl start tvwalle-update.service`. The polkit rule `/etc/polkit-1/rules.d/50-tvwalle-controller.rules` lets `tvwalle-ctl` do exactly those two things and start the listed `tvwalle-sound@….service` actions, and nothing else (checked on the VM: any other unit, and stopping the kiosk, are refused), so the service runs with `NoNewPrivileges` and a read-only system. The update itself runs as root in its own service, so it keeps going while the setup restarts the controller.
- **Check for updates** runs the updater's check (`tvwalle-update --check --json`) as `tvwalle-ctl`: it downloads the latest `release.json` and checks its signature, and changes nothing.

## Security

- **The password is stored only as a hash** (scrypt) in `/etc/tvwalle/controller-password`, readable by root and the controller only.
- **Five wrong passwords from one address in ten minutes** lock that address out for ten minutes.
- **Only this page can press the buttons.** Every action must be a JSON request from the page's own origin. Another website, including the page shown on the TV, can't trigger one.
- **Firefox's remote control is local only** (127.0.0.1:9222). It also refuses a connection naming another host and any connection a web page could make (browsers send an `Origin`, which it refuses; checked on the VM). Anyone with a shell on the kiosk can drive the browser; that is the same set of people who are admins anyway.
- **The Network page and the sound need the password too**; addresses on the Network page have token-like values hidden.
- ⚠️ **The page is plain HTTP.** On the office network the password crosses the wire unencrypted. That's fine for a trusted LAN; HTTPS can come later if the kiosk ever sits on a network you don't trust. Limiting port 8080 to the office network is part of phase 4 (firewall).

## Files

| Path | What |
|---|---|
| `/usr/local/lib/tvwalle/controller.py` | the controller (also `--set-password`, `--run-script`) |
| `/usr/local/share/tvwalle/controller/` | the pages: `index.html`, `app.js`, `style.css`, `network.html`, `network.js` |
| `/usr/local/lib/tvwalle/kiosk-sound` | the sound actions, run as the kiosk user |
| `/etc/systemd/system/tvwalle-sound@.service` | runs one sound action |
| `/usr/local/share/tvwalle/sound/pc-output.conf` | the "PC's audio jack" WirePlumber settings |
| `/run/tvwalle-sound/status.json` | the last sound action's answer |
| `/var/lib/tvwalle/stuck-session-restart` | when the controller last restarted a browser held by a lost session |
| `/usr/local/sbin/tvwalle-passwd` | sets the password |
| `/etc/systemd/system/tvwalle-controller.service` | the service |
| `/etc/polkit-1/rules.d/50-tvwalle-controller.rules` | permission to restart the kiosk, start an update and start the sound actions |
| `/var/lib/tvwalle/update-status.json` | the last update's outcome (written by the updater) |
| `/etc/tvwalle/controller-password` | password hash |
| `/var/lib/tvwalle/url` | the page opened from the controller, if any |

## Troubleshooting

- Controller log: `journalctl -u tvwalle-controller -f` (request lines only; passwords are never logged).
- "The browser isn't answering": press **Restart browser**. If that doesn't help, `journalctl -u tvwalle-kiosk -b`.
- "The browser is held by an old connection": the controller was stopped without ending its session (killed, or out of memory). Press **Restart browser**; the controller also does it by itself within 10 minutes.
- Look inside the page on the TV (any user on the kiosk can do this):

  ```bash
  python3 /usr/local/lib/tvwalle/controller.py --run-script 'return document.title'
  ```

  The script runs in the page (through the running controller, which holds the browser session) and must `return` its answer; it may use `await`.
- The sound: `sudo tvwalle-sound` ([SOUND.md](SOUND.md)).
