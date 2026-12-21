# DJI dongle SMS gateway

Receive texts sent to a China Telecom SIM in a **first-gen DJI Cellular Dongle**
while in the US, and read them in a web inbox. A Raspberry Pi Zero 2 W on home
Wi-Fi talks to the dongle over USB. **The SIM's internet data is never used.**

```
China Telecom ──VoLTE roaming──▶ T-Mobile LTE ──▶ DJI dongle ──USB──▶ Pi (Wi-Fi) ──▶ inbox :8080
```

## How it works

China Telecom delivers roaming texts **only over VoLTE**, since 2G and 3G are
being shut down. The dongle's Quectel module (QDC507, an EG25-G variant) does
this when it's configured like so:

| Setting | Value | Why |
|---|---|---|
| USB identity | `2c7c:0125` (Quectel EC25), `usbnet 0` | Standard AT port. No USB network adapter. |
| Carrier profile (MBN) | auto-select **off**, `Volte_OpenMkt-Commercial-CMCC` | China Telecom's own profile (`VoLTE_OPNMKT_CT`, auto-picked from the SIM) won't join networks abroad. `ROW_Generic_3GPP` joins but never signs in to VoLTE. |
| IMS | on (`AT+QCFG="ims",1`) | VoLTE. |
| APN, slots 1 and 2 | `ims` | Reaches only the carrier's VoLTE system, **never the internet**. |
| Text storage | SIM (`AT+CPMS="SM","SM","SM"`) | 40 slots. The dongle's own storage holds only 23 under this profile. |

`dongle_setup.py` applies all of this. Each step is skipped if it's already set.

### Mobile data safeguards

- Both APN slots are `ims`: the modem has no internet APN to connect with. The
  gateway re-checks every minute and puts them back if anything changes them.
- `install.sh` blocks the Linux cellular network drivers (`qmi_wwan`, `cdc_mbim`),
  masks ModemManager, and tells NetworkManager to ignore modem interfaces. The Pi
  has no cellular network interface at all.
- Expect a small amount of VoLTE signaling (tens of KB a day) on the `ims` APN.
  Your China Telecom account needs the international data-roaming permission
  turned on for VoLTE roaming. That's China Telecom's requirement. The `ims`
  APN is what keeps internet traffic off the dongle.

## Files

| File | What it is |
|---|---|
| `smsgate.py` | The service: polls the modem, saves texts to SQLite, then deletes them from the dongle. Joins multi-part texts, guards the APNs, serves the inbox. |
| `inbox.html` | Mobile inbox. Verification codes get one-tap copy buttons. Add it to your iPhone Home Screen. |
| `modem.py` | AT-command layer (serial on the Pi, pyusb on a Mac) and SMS PDU decoder. |
| `dongle_setup.py` | One-time modem setup, with `--check` (read-only) and `--revert`. |
| `install.sh` | Pi installer: data safeguards, udev name `/dev/dongle-at`, systemd service, password. |

Everything uses the Python standard library on the Pi. `python3-usb` is only
needed by `dongle_setup.py` for a dongle still in factory DJI mode.

## Setup on the Pi

1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In its
   settings, set the hostname to `smsgate`, turn on SSH, and enter your Wi-Fi.
2. Copy this folder to the Pi and install:
   ```bash
   scp -r dji-sms-gateway smsgate.local:
   ssh smsgate.local
   cd dji-sms-gateway && sudo ./install.sh      # prints the inbox password
   ```
3. Plug in the dongle (micro-USB OTG → USB-C **data** cable, 5 V 2.5 A supply),
   then run the one-time setup:
   ```bash
   sudo python3 /opt/smsgate/dongle_setup.py
   ```
   It works from factory DJI mode or from an already-converted dongle. It
   reboots the module if needed and waits for "registered (roaming)" and
   VoLTE `"ims",1,1` (2–3 minutes).
4. Start the gateway: `sudo systemctl start smsgate`
5. Open `http://smsgate.local:8080` on your phone (any user name, plus the
   password from step 2).

## Day to day

- Status and settings: `sudo systemctl stop smsgate; sudo python3 /opt/smsgate/dongle_setup.py --check; sudo systemctl start smsgate`
- Logs: `journalctl -u smsgate -f`
- Database: `/var/lib/smsgate/sms.db` (`sqlite3 … "select * from messages"`)
- Password and options: `/etc/smsgate.env`, then `sudo systemctl restart smsgate`

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `CEREG 0,0` (not trying) | China Telecom profile loaded. Re-run `dongle_setup.py`. |
| Registered but `"ims",1,0` and no texts | VoLTE not signed in. Check the profile is the CMCC one and both APNs are `ims`. Check data roaming permission is on for the China Telecom account. |
| Long texts cut off | Storage filled before the gateway read it. The gateway deletes as it saves; parts that never arrive are saved with a note after 15 min. |
| Red blinking light | Searching / no service. Green = registered. |

## Undo

`sudo python3 /opt/smsgate/dongle_setup.py --revert` restores the settings
backed up on the first run (`/var/lib/smsgate/dongle_backup.json`). The
dongle's settings from before any of this work (2026-12-20) are profile
auto-select on, IMS off, APN slot 1 `CTNET`, and usbnet 0.

## Planned

Tailscale Funnel for a stable HTTPS address, and iPhone web push to replace ntfy.
