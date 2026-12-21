"""Tailscale integration: free HTTPS address for the phone app.

serve  -> https://<pi>.<tailnet>.ts.net/<path>, reachable only from your own
          Tailscale devices (install the Tailscale app on the phone).
funnel -> the same address, reachable from the public internet (login page
          protects it); no Tailscale app needed on the phone.
"""
import json
import shutil
import subprocess


def installed():
    return shutil.which("tailscale") is not None


def status():
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=15).stdout
        return json.loads(out or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def logged_in():
    return status().get("BackendState") == "Running"


def dns_name():
    return (status().get("Self", {}).get("DNSName") or "").rstrip(".")


def configure(mode, port, base_path, interactive):
    """Set up `tailscale serve|funnel`. Returns the HTTPS URL, or None."""
    if not installed():
        if interactive:
            ans = input("     Tailscale isn't installed. Install it now from tailscale.com? (Y/n): ").strip().lower()
        else:
            ans = "n"
        if ans.startswith("n"):
            print("     Install later:  curl -fsSL https://tailscale.com/install.sh | sh  then  sudo smsgate setup")
            return None
        if subprocess.run("curl -fsSL https://tailscale.com/install.sh | sh", shell=True).returncode != 0:
            print("     Tailscale install failed.")
            return None
    if not logged_in():
        if not interactive:
            print("     Tailscale isn't logged in. Run: sudo tailscale up   then  sudo smsgate setup")
            return None
        print("     Log this Pi in to Tailscale: open the link below on any device.")
        subprocess.run(["tailscale", "up"])
        if not logged_in():
            print("     Not logged in; skipping. Re-run setup once `sudo tailscale up` works.")
            return None

    target = f"http://127.0.0.1:{port}"
    cmd = ["tailscale", mode, "--bg"]
    if base_path != "/":
        cmd.append(f"--set-path={base_path.rstrip('/')}")
    cmd.append(target)
    # Not captured: the first time, tailscale prints a link to approve Serve/Funnel
    # for the tailnet and waits until it's approved in the browser.
    print(f"     Running: {' '.join(cmd)}")
    print("     If a login.tailscale.com link appears below, open it, approve, and setup will continue.")
    try:
        r = subprocess.run(cmd, timeout=600)
    except subprocess.TimeoutExpired:
        print("     Timed out waiting for approval. Run `sudo smsgate setup` again when ready.")
        return None
    if r.returncode != 0:
        print("     If it mentions HTTPS certificates: enable MagicDNS and HTTPS in the Tailscale admin")
        print("     console (DNS page), then run `sudo smsgate setup` again.")
        if mode == "funnel":
            print("     Funnel also needs the 'funnel' attribute in your tailnet policy (the admin console offers it).")
        return None
    name = dns_name()
    if not name:
        return None
    url = f"https://{name}{base_path}"
    print(f"     Phone address: {url}")
    if mode == "serve":
        print("     Install the Tailscale app on your iPhone and sign in with the same account to open it.")
    return url


def remove(mode, base_path):
    if not installed() or mode not in ("serve", "funnel"):
        return
    cmd = ["tailscale", mode]
    if base_path != "/":
        cmd.append(f"--set-path={base_path.rstrip('/')}")
    subprocess.run(cmd + ["off"], capture_output=True)
