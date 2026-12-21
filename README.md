# smsgate: DJI dongle SMS gateway

Receive texts sent to a China Telecom SIM in a **first-gen DJI Cellular Dongle**
while in the US. Read and reply in a phone web app with notifications. A
Raspberry Pi on home Wi-Fi talks to the dongle over USB. **The SIM's internet
data is never used.**

```
China Telecom ──VoLTE roaming──▶ T-Mobile LTE ──▶ DJI dongle ──USB──▶ Pi (Wi-Fi) ──Tailscale HTTPS──▶ iPhone app
```

## Install (Raspberry Pi OS Bookworm or newer)

```bash
curl -fsSL https://raw.githubusercontent.com/JackWangCA/dji-sms-gateway/main/install.sh | sudo bash
sudo smsgate setup
```

`setup` walks you through:
1. **Mobile-data safeguards.** It blocks the cellular network drivers, masks
   ModemManager, and adds NetworkManager ignore rules.
2. **App password.** Stored only as a hash.
3. **Web address.** Port, and an optional URL path like `/sms` so the Pi can
   host other services too.
4. **Phone access over HTTPS** through Tailscale (free). It installs Tailscale
   if you agree, logs the Pi in, and runs `tailscale serve`, or `tailscale funnel`
   for a public link. You get a free `https://<pi>.<tailnet>.ts.net/` address.
5. **Sending.** Allow replies from the app or not, and set an hourly cap.
   Optional ntfy notifications.
6. **The dongle.** It's configured automatically if it's plugged in.

## The phone app

Open the address from setup in Safari on your iPhone, sign in, then
**Share → Add to Home Screen** and open **Texts** from the Home Screen.

- **Look:** uses Anthropic's published palette (warm grays, clay accent) with
  open-licence fonts bundled for offline use: Source Serif 4 and Hanken Grotesk.
- **Conversations:** search, pin, mute, rename, mark read, and delete. Texts
  from `+8610001` and `10001` are merged into one thread. Senders are named
  from their 【brand】.
- **Verification codes:** the latest code (from the last 15 minutes) sits at
  the top of the inbox with a Copy button. Each text has its own copy chip.
- **Notifications:** turn them on in Settings, which needs iOS 16.4+ and the
  Home Screen app. They're sent straight from the Pi with Web Push, with no
  third-party account. The notification title shows the code. To keep text off
  the lock screen, set iPhone Settings → Notifications → Texts → Show Previews
  → When Unlocked. The app's own "hide" switch removes text from every
  notification.
- **Sending:** start a new message or reply in a thread. It shows a segment
  counter, and a failed text can be retried. By default there's no limit on how
  many texts you can send. You can set an hourly cap in the app's Settings.
  Carriers may charge for texts sent while roaming.
- **Fast:** the app opens from the copy saved on the phone and refreshes in the
  background. Recent conversations are preloaded. A new text reaches the app
  about a second after the dongle gets it.
- **Status:** network, signal, VoLTE, SIM storage, data counter, and gateway stats.
- **Works offline:** the app opens without a connection and shows the texts
  saved on the phone. It says clearly that the Pi can't be reached, so the
  dongle's state is unknown, and sending is disabled until it reconnects.
- **Staying signed in:** each use renews your sign-in, so you're only asked for
  the password again after 90 days without opening the app.
- **Passkeys:** in Settings, create a passkey to sign in with Face ID or Touch ID.
  Saved to iCloud Keychain, it works on all your Apple devices; the password
  keeps working too. Passkeys need the app's `https://` address (Tailscale).
- **Security:** you can change the password, sign out everywhere, and you're
  locked out after 5 failed logins. With the private `tailscale serve` option,
  only your own Tailscale devices can reach the app at all, so the phone needs
  the Tailscale app.

Run `sudo smsgate setup` again any time to change settings.

## Commands

| Command | What it does |
|---|---|
| `sudo smsgate status` | Service, dongle, network, VoLTE, storage and data counter |
| `sudo smsgate texts [-n 10]` | Latest saved texts in the terminal |
| `sudo smsgate setup` | First-run setup, or change settings |
| `sudo smsgate passwd` | Reset the app password (signs everyone out) |
| `sudo smsgate dongle check\|setup\|revert` | Modem status / apply the working config / restore its original settings |
| `sudo smsgate update [--check] [--to vX.Y.Z]` | Install the latest release. Keeps settings and texts, and rolls back if the new version doesn't start |
| `sudo smsgate uninstall [--purge] [--restore-dongle]` | Remove. Settings and texts are kept unless you add `--purge` |

Files: settings in `/etc/smsgate/config.toml`, texts in `/var/lib/smsgate/sms.db`,
program in `/opt/smsgate/venv`. Logs: `journalctl -u smsgate -f`.

## Running other services on the same Pi

A Pi Zero 2 W (512 MB) runs a handful of light services fine. smsgate uses
about 25 MB. To share it, choose **"behind a reverse proxy"** in setup and give
smsgate a path such as `/sms`. For example, with Caddy:

```
:80 {
    handle /sms/* { reverse_proxy 127.0.0.1:8080 }
    handle /other/* { reverse_proxy 127.0.0.1:8081 }
}
```

smsgate uses `X-Forwarded-For` for login rate limiting, and marks its cookie
`Secure` when the proxy sends `X-Forwarded-Proto: https`.

## How it works

China Telecom delivers roaming texts **only over VoLTE**, since 2G and 3G are
being shut down. `smsgate dongle setup` configures the dongle's Quectel module
(QDC507, an EG25-G variant):

| Setting | Value | Why |
|---|---|---|
| USB identity | `2c7c:0125` (Quectel EC25), `usbnet 0` | Standard AT port. No USB network adapter. Works from factory DJI mode (`2ca3:4006`) too. |
| Carrier profile (MBN) | auto-select **off**, `Volte_OpenMkt-Commercial-CMCC` | China Telecom's own profile (`VoLTE_OPNMKT_CT`) won't join networks abroad. `ROW_Generic_3GPP` joins but never signs in to VoLTE. |
| IMS | on (`AT+QCFG="ims",1`) | VoLTE. |
| APN, slots 1 and 2 | `ims` | Reaches only the carrier's VoLTE system, **never the internet**. |
| Text storage | SIM (`AT+CPMS="SM","SM","SM"`) | 40 slots. The dongle's own storage holds only 23 under this profile. |

The gateway saves each text to SQLite **before** deleting it from the dongle,
so storage never fills. It joins multi-part texts even when parts arrive across
polls, and saves incomplete ones with a note after 15 minutes. It also checks
every minute that both APNs are still `ims`, and fixes them if not.

### Mobile data

- The modem has no internet APN, the Pi has no cellular network interface
  (its drivers are blocked), and ModemManager is masked.
- Expect a small amount of VoLTE signaling, tens of KB a day, on the `ims`
  APN. China Telecom requires the international data-roaming permission on
  the account for VoLTE roaming.

## Development (macOS or Linux)

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[usb]"
.venv/bin/python -m unittest discover -s tests       # PDU, Web Push (RFC 8291), storage tests
.venv/bin/smsgate --config dev.toml dongle check     # modem.port = "usb" on macOS
.venv/bin/smsgate --config dev.toml serve
```

Releases: bump `__version__` in `src/smsgate/__init__.py`, then tag `vX.Y.Z`
and create a GitHub release. `smsgate update` installs the latest release.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Red blinking light, `CEREG 0,0` | No service. Usually the China Telecom profile got loaded: `sudo smsgate dongle setup`. |
| Registered but VoLTE not signed in, no texts | Check `sudo smsgate dongle check`: profile must be the CMCC one, and both APNs `ims`. Data-roaming permission must be on for the China Telecom account. |
| Long texts cut off | Parts that never arrived. They're saved with a note after 15 minutes. |
| `sudo smsgate status` says not responding | `journalctl -u smsgate -e` |
| No notifications on iPhone | Open the app from the Home Screen, not a Safari tab, then turn them on in Settings. iOS 16.4 or newer is needed, over HTTPS. |
| `tailscale serve` fails about certificates | In the Tailscale admin console, turn on MagicDNS and HTTPS certificates (DNS page), then run `sudo smsgate setup` again. |
