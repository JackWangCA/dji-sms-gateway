# smsgate: DJI dongle SMS gateway

Receive texts sent to a China Telecom SIM in a **first-gen DJI Cellular Dongle**
while in the US, and read them in a web inbox. A Raspberry Pi on home Wi-Fi
talks to the dongle over USB. **The SIM's internet data is never used.**

```
China Telecom ──VoLTE roaming──▶ T-Mobile LTE ──▶ DJI dongle ──USB──▶ Pi (Wi-Fi) ──▶ web inbox
```

## Install (Raspberry Pi OS Bookworm or newer)

```bash
curl -fsSL https://raw.githubusercontent.com/JackWangCA/dji-sms-gateway/main/install.sh | sudo bash
sudo smsgate setup
```

`setup` walks you through:
1. **Mobile-data safeguards.** It blocks the cellular network drivers, masks
   ModemManager, and adds NetworkManager ignore rules.
2. **Inbox password.** Stored only as a hash.
3. **Web address.** Either open on your home network (`http://<pi>.local:8080`),
   or behind a reverse proxy on the Pi, with a URL path like `/sms`, so it can
   share the Pi with other services.
4. **Optional ntfy push notifications.**
5. **The dongle.** It's configured automatically if it's plugged in.

Run `sudo smsgate setup` again any time to change settings.

## Commands

| Command | What it does |
|---|---|
| `smsgate status` | Service, dongle, network, VoLTE, storage and data counter |
| `smsgate texts [-n 10]` | Latest saved texts in the terminal |
| `sudo smsgate setup` | First-run setup, or change settings |
| `sudo smsgate passwd` | Change the inbox password (signs everyone out) |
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
.venv/bin/smsgate --config dev.toml dongle check     # modem.port = "usb" on macOS
.venv/bin/smsgate --config dev.toml serve
```

Releases: bump `__version__` in `src/smsgate/__init__.py`, then tag `vX.Y.Z`
and create a GitHub release. `smsgate update` installs the latest release.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Red blinking light, `CEREG 0,0` | No service. Usually the China Telecom profile got loaded: `sudo smsgate dongle setup`. |
| Registered but VoLTE not signed in, no texts | Check `smsgate dongle check`: profile must be the CMCC one, and both APNs `ims`. Data-roaming permission must be on for the China Telecom account. |
| Long texts cut off | Parts that never arrived. They're saved with a note after 15 minutes. |
| `smsgate status` says not responding | `journalctl -u smsgate -e` |
