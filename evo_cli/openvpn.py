"""OpenVPN profiles, TOTP and a persistent, unprivileged management client."""

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import selectors
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from evo_cli.credentials.store import CredentialError, compile_flat, read_flat, set_value

APP = Path("/Applications/OpenVPN Connect/OpenVPN Connect.app/Contents/MacOS/OpenVPN Connect")
# OpenVPN 2.6's default --data-ciphers.
DATA_CIPHERS = ("AES-256-GCM", "AES-128-GCM", "CHACHA20-POLY1305")
INLINE = {"ca", "cert", "key", "tls-auth", "tls-crypt", "tls-crypt-v2", "extra-certs"}
# Only self-contained client profiles: never execute scripts/plugins or follow includes as root.
OPTIONS = {
    "client",
    "tls-client",
    "push-peer-info",
    "dev",
    "dev-type",
    "proto",
    "remote",
    "remote-random",
    "remote-random-hostname",
    "nobind",
    "lport",
    "rport",
    "port",
    "persist-key",
    "persist-tun",
    "resolv-retry",
    "connect-retry",
    "connect-retry-max",
    "connect-timeout",
    "server-poll-timeout",
    "float",
    "tun-mtu",
    "mssfix",
    "topology",
    "auth",
    "cipher",
    "data-ciphers",
    "data-ciphers-fallback",
    "key-direction",
    "remote-cert-tls",
    "remote-cert-ku",
    "remote-cert-eku",
    "verify-x509-name",
    "tls-version-min",
    "tls-version-max",
    "tls-cipher",
    "tls-ciphersuites",
    "reneg-sec",
    "reneg-bytes",
    "reneg-pkts",
    "auth-user-pass",
    "static-challenge",
    "auth-nocache",
    "pull",
    "pull-filter",
    "route",
    "route-ipv6",
    "route-gateway",
    "route-metric",
    "redirect-gateway",
    "redirect-private",
    "route-nopull",
    "dhcp-option",
    "explicit-exit-notify",
    "keepalive",
    "ping",
    "ping-restart",
    "ping-exit",
    "sndbuf",
    "rcvbuf",
    "verb",
    "mute",
    "allow-compression",
    "comp-lzo",
    "compress",
    "setenv",
}


def profile_name(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", name):
        raise CredentialError("Profile names must be 1-48 letters, digits, underscores or hyphens.")
    return name


def profiles():
    from evo_cli.credentials.registry import config_path

    if not config_path().exists():
        return {}
    result = read_flat().get("openvpn", {}).get("profiles", {})
    if not isinstance(result, dict):
        raise CredentialError("Invalid openvpn.profiles in evo cred.")
    return result


def get_profile(name):
    profile_name(name)
    result = profiles().get(name)
    if not isinstance(result, dict):
        raise CredentialError(f"Unknown profile '{name}'. Run evo openvpn list.")
    return result


def save_profile(name, data):
    profile_name(name)
    previous_umask = os.umask(0o077)
    try:
        set_value(f"openvpn.profiles.{name}", data)
        compile_flat()
    finally:
        os.umask(previous_umask)


def _directives(text):
    """Yield (line number, words) per directive; inline blocks are skipped, never parsed."""
    block = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if block:
            if line == f"</{block}>":
                block = None
            continue
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("<") and line.endswith(">"):
            block = line[1:-1]
            if block not in INLINE:
                raise CredentialError(f"Unsupported inline block at line {number}.")
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            raise CredentialError(f"Invalid OpenVPN syntax at line {number}.") from None
        yield number, words
    if block:
        raise CredentialError("Unclosed inline block in OpenVPN profile.")


def validate_config(text):
    """Validate without exposing private key material in errors; return endpoint metadata."""
    remotes = []
    for number, words in _directives(text):
        option = words[0].removeprefix("--")
        if option not in OPTIONS:
            raise CredentialError(
                f"Unsupported OpenVPN directive at line {number}; use a self-contained client profile."
            )
        if option == "setenv" and words[1:] != ["CLIENT_CERT", "0"]:
            raise CredentialError(f"Unsupported setenv at line {number}.")
        if option == "auth-user-pass" and len(words) != 1:
            raise CredentialError("auth-user-pass must not refer to a file; use evo openvpn credentials.")
        if option == "dev" and (len(words) != 2 or not re.fullmatch(r"(?:tun|utun)\d*", words[1])):
            raise CredentialError("Only TUN client profiles are supported.")
        if option == "remote":
            if len(words) not in (2, 3, 4):
                raise CredentialError(f"Invalid remote at line {number}.")
            remotes.append(" ".join(words[1:]))
    if not remotes:
        raise CredentialError("No remote endpoint in OpenVPN profile.")
    return remotes


def uses_credentials(text):
    """Whether OpenVPN will ask for a username and password; a certificate-only profile never does."""
    return any(words[0].removeprefix("--") == "auth-user-pass" for _, words in _directives(text))


def data_ciphers(text):
    """The --data-ciphers to pass for a profile that names only --cipher, else None.

    OpenVPN 2.5 and Connect offer that cipher too; 2.6 no longer does, so a server that accepts nothing else
    (Access Server profiles carry "cipher AES-256-CBC") ends with "no shared cipher". The defaults stay first.
    """
    cipher = None
    for _, words in _directives(text):
        option = words[0].removeprefix("--")
        if option == "data-ciphers":
            return None
        if option == "cipher" and len(words) == 2:
            cipher = words[1]
    if not cipher or cipher.upper() in DATA_CIPHERS:
        return None
    return ":".join([*DATA_CIPHERS, cipher])


def takes_default_route(text):
    """Whether a profile may take the default route. Only split-tunnel profiles can run beside another VPN.

    Split means route-nopull, or a pull-filter that ignores a pushed redirect-gateway; anything else might
    receive one, so it counts as full-tunnel.
    """
    split, filtered = False, False
    for _, words in _directives(text):
        option = words[0].removeprefix("--")
        if option == "redirect-gateway":
            return True
        if option == "route-nopull":
            split = True
        # OpenVPN applies only the first pull-filter whose text starts the pushed option.
        elif option == "pull-filter" and not filtered and len(words) == 3 and words[2]:
            filtered = "redirect-gateway".startswith(words[2])
            split = split or (filtered and words[1] == "ignore")
    return not split


def default_gateway():
    """The physical IPv4 gateway of the 0/0 route, which def1 VPN routes (0/1, 128/1) leave in place."""
    if sys.platform == "darwin":
        command, pattern = ["route", "-n", "get", "default"], r"gateway:\s*(\S+)[\s\S]*?interface:\s*(\S+)"
    else:
        command, pattern = ["ip", "-4", "route", "show", "default"], r"via\s+(\S+)\s+dev\s+(\S+)"
    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(pattern, output)
    if not match or match.group(2).startswith(("tun", "utun")):
        return None
    try:
        return str(ipaddress.IPv4Address(match.group(1)))
    except ValueError:
        return None


def gateway_to(address):
    """The gateway ``address`` is routed through now, or None when it is on-link or the lookup fails."""
    if sys.platform == "darwin":
        command, pattern = ["route", "-n", "get", address], r"gateway:\s*(\S+)"
    else:
        command, pattern = ["ip", "-4", "route", "get", address], r"\bvia\s+(\S+)"
    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(pattern, output)
    return match.group(1) if match else None


BYPASS_PORT = 443
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def parse_bypass(value):
    """A host to keep off the tunnel while the LAN reaches it: "host" or "host:port" (the port its probe uses)."""
    host, colon, port = value.strip().lower().partition(":")
    if colon and not (port.isdigit() and 0 < int(port) < 65536):
        raise CredentialError(f"Invalid port in '{value}'.")
    if len(host) > 253 or not re.fullmatch(rf"{_LABEL}(?:\.{_LABEL})*", host):
        raise CredentialError(f"'{value}' is not a host name or IPv4 address.")
    return f"{host}:{int(port)}" if colon and int(port) != BYPASS_PORT else host


def lan_bypass(entries, timeout=1.5):
    """The addresses of ``entries`` that the LAN reaches now through the physical gateway, to pin there.

    Called before OpenVPN starts, so a probe that answers went over the LAN. On a network that reaches the
    host by itself (inside the network the VPN leads to), a pushed route would only send it into a tunnel
    that may not carry it. Elsewhere the probe fails and the host goes through the VPN as before. Names
    resolve now, with the system's DNS; an address that changes during the session is not followed.
    """
    gateway = default_gateway() if entries else None
    if not gateway:
        return []
    targets = []
    for entry in entries:
        host, _, port = parse_bypass(entry).partition(":")
        for address in remote_addresses([host]):
            if (address, int(port or BYPASS_PORT)) not in targets:
                targets.append((address, int(port or BYPASS_PORT)))

    def answers(target):
        if gateway_to(target[0]) != gateway:
            return False
        try:
            with socket.create_connection(target, timeout=timeout):
                return True
        except OSError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        reached = list(pool.map(answers, targets))
    return list(dict.fromkeys(address for (address, _), ok in zip(targets, reached) if ok))


def lan_resolvers(path="/var/run/resolv.conf"):
    """The system's DNS servers that are reached through the physical gateway (macOS).

    mDNSResponder sends each query out of the interface its server came from, so the system's own lookups
    still work when a VPN pushes a route that covers the LAN's DNS server. A program with its own resolver
    reads this file and follows the routing table instead, into a tunnel that does not answer: SpoofDPI
    behind `evo route` then fails every name, and the browser shows ERR_TUNNEL_CONNECTION_FAILED. Pinning
    these servers to the gateway keeps such resolvers where mDNSResponder already is. On-link servers need
    no pin: a pushed route is never more specific than the link's own.
    """
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    candidates = []
    for line in lines:
        words = line.split()
        if len(words) < 2 or words[0] != "nameserver":
            continue
        try:
            address = ipaddress.IPv4Address(words[1])
        except ValueError:
            continue
        if not (address.is_loopback or address.is_link_local) and str(address) not in candidates:
            candidates.append(str(address))
    gateway = default_gateway() if candidates else None
    return [address for address in candidates if gateway and gateway_to(address) == gateway]


def remote_addresses(remotes):
    """IPv4 addresses of the profile's servers, resolved just before OpenVPN resolves them itself."""
    addresses = []
    for remote in remotes:
        try:
            infos = socket.getaddrinfo(remote.split()[0], None, socket.AF_INET)
        except OSError:
            continue
        for *_, (address, _) in infos:
            address = str(ipaddress.IPv4Address(address))
            if address not in addresses:
                addresses.append(address)
    return addresses


GATEWAY_POLL_SECONDS = 5


def pin_remotes(command, remotes):
    """Wrap OpenVPN so the given hosts (a remote's first word) stay on the physical gateway while it runs.

    A split-tunnel profile adds no host route for its own server, so a full-tunnel VPN that is (or later comes)
    up would carry this handshake inside itself and break it on either side's reconnect. The same holds for
    an OTP URL's host, which a reconnect needs while the routes still lead into the tunnel that is down. The
    wrapper runs as root with OpenVPN: pin each host, run OpenVPN, unpin after it exits. When the machine moves to
    another network, a background loop moves the pins to the new gateway; pins left on the old one would fail
    every reconnect (connection-failed) until the next connect. Addresses are validated IPs and a gateway read
    at runtime is checked to be digits and dots, so both are safe in the script; the OpenVPN command is passed
    as arguments, never interpolated.
    """
    gateway, addresses = default_gateway(), remote_addresses(remotes)
    if not gateway or not addresses:
        return command
    if sys.platform == "darwin":
        pin = "route -n delete -host {0} >/dev/null 2>&1; route -n add -host {0} {1} >/dev/null"
        unpin = "route -n delete -host {0} >/dev/null 2>&1"
        current = (
            "route -n get default 2>/dev/null"
            ' | awk \'$1=="gateway:"{g=$2} $1=="interface:"{i=$2} END{if (i !~ /^u?tun/) print g}\''
        )
    else:
        pin, unpin = "ip route replace {0}/32 via {1}", "ip route del {0}/32 2>/dev/null"
        current = "ip -4 route show default 2>/dev/null | awk '$2==\"via\" && $5 !~ /^u?tun/ {print $3; exit}'"
    follow = "; ".join(
        [
            # TERM during `wait` ends the loop at once; during a re-pin, only after it, so the unpin comes last.
            f"( trap 'exit 0' TERM; last={gateway}",
            f"while kill -0 $$ 2>/dev/null; do sleep {GATEWAY_POLL_SECONDS} & wait $!",
            f"g=$({current})",
            'case $g in "$last"|""|*[!0-9.]*) continue ;; esac',
            *(pin.format(address, "$g") for address in addresses),
            "last=$g; done ) </dev/null >/dev/null 2>&1 &",
        ]
    )
    script = "\n".join(
        [
            *(pin.format(address, gateway) for address in addresses),
            follow,
            "follow=$!",
            # Survive the signals relayed by sudo so the unpin still runs; OpenVPN handles its own.
            "trap : HUP INT TERM",
            '"$@"',
            "code=$?",
            'kill "$follow" 2>/dev/null; wait "$follow" 2>/dev/null',
            *(unpin.format(address) for address in addresses),
            'exit "$code"',
        ]
    )
    return ["sh", "-c", script, "sh", *command]


# Run by OpenVPN as root (--route-up, --down) from a root-owned copy. It gives each domain a server resolves
# (pushed "dns server N resolve-domains") an /etc/resolver file naming that server, so macOS sends only those
# names into the tunnel. Files carry a tag line; a file without this profile's tag is never touched. Values come
# from the server, so only plain domains and addresses on port 53 are used, and eval sees only digits.
DNS_HOOK = r"""
umask 022
tag={tag}
dir={directory}
for f in "$dir"/*; do
  [ -f "$f" ] && [ "$(head -n 1 "$f")" = "$tag" ] && rm -f "$f"
done
if [ "$1" = up ]; then
  mkdir -p "$dir"
  for n in $(env | sed -n 's/^dns_server_\([0-9]\{{1,3\}}\)_address_1=.*/\1/p' | sort -n); do
    servers= m=1
    while [ $m -le 8 ]; do
      eval "a=\${{dns_server_${{n}}_address_$m-}} p=\${{dns_server_${{n}}_port_$m-53}}"
      case $a$p in *[!0-9A-Fa-f:.]*) ;; *) [ -n "$a" ] && [ "$p" = 53 ] && servers="$servers $a" ;; esac
      m=$((m + 1))
    done
    m=1
    while eval "d=\${{dns_server_${{n}}_resolve_domain_$m-}}"; [ -n "$d" ]; do
      m=$((m + 1))
      [ -n "$servers" ] || continue
      case $d in .*|*.|*..*|*[!A-Za-z0-9.-]*) continue ;; esac
      [ -e "$dir/$d" ] || printf '%s\n' "$tag" > "$dir/$d"
      [ "$(head -n 1 "$dir/$d")" = "$tag" ] || continue
      for a in $servers; do printf 'nameserver %s\n' "$a" >> "$dir/$d"; done
    done
  done
fi
killall -HUP mDNSResponder 2>/dev/null
exit 0
"""


def split_dns(command, name, hooks=Path("/var/run"), resolver=Path("/etc/resolver")):
    """Wrap OpenVPN so the split DNS its server pushes applies while it runs, and is undone however it ends.

    OpenVPN 2.6 leaves pushed DNS to scripts on macOS. The wrapper runs as root: it writes the hook where only
    root can write (never a user-writable file run as root), lets OpenVPN call it after routes are up and on
    close, and runs it once more after OpenVPN exits, so a crash leaves no resolver pointing into the tunnel.
    """
    hook = shlex.quote(str(hooks / f"evo-openvpn-{session_path(name).name}.sh"))
    script = DNS_HOOK.format(tag=shlex.quote(f"# evo openvpn {name}"), directory=shlex.quote(str(resolver)))
    wrapper = "; ".join(
        [
            f'rm -f {hook} && (umask 077 && printf "%s" "$1" > {hook}) || exit 1',
            "shift",
            # Leftovers of a run that died with its wrapper would send the remote's name into a tunnel not up.
            f"/bin/sh {hook} down",
            "trap : HUP INT TERM",
            '"$@"',
            "code=$?",
            f"/bin/sh {hook} down",
            f"rm -f {hook}",
            'exit "$code"',
        ]
    )
    hooked = list(command)
    hooked[hooked.index("--script-security") + 1] = "2"
    hooked += ["--route-up", f"/bin/sh {hook} up", "--down", f"/bin/sh {hook} down"]
    return ["sh", "-c", wrapper, "sh", script, *hooked]


def parse_totp(value):
    value = value.strip()
    settings = {"secret": value, "algorithm": "SHA1", "digits": 6, "period": 30}
    if value.startswith("otpauth:"):
        uri = urlparse(value)
        if uri.scheme != "otpauth" or uri.netloc != "totp":
            raise CredentialError("Only otpauth://totp enrollment is supported.")
        query = parse_qs(uri.query)
        if any(len(v) != 1 for v in query.values()):
            raise CredentialError("Ambiguous OTP enrollment parameters.")
        settings["secret"] = query.get("secret", [""])[0]
        settings["algorithm"] = query.get("algorithm", ["SHA1"])[0].upper()
        try:
            settings["digits"] = int(query.get("digits", ["6"])[0])
            settings["period"] = int(query.get("period", ["30"])[0])
        except ValueError:
            raise CredentialError("Invalid OTP digits or period.") from None
    settings["secret"] = settings["secret"].upper().replace(" ", "").rstrip("=")
    totp(settings, at=0)
    return settings


def totp(settings, at=None):
    algorithm = settings.get("algorithm", "SHA1")
    digits, period = settings.get("digits", 6), settings.get("period", 30)
    if algorithm not in ("SHA1", "SHA256", "SHA512") or digits not in (6, 8):
        raise CredentialError("OTP requires SHA1/SHA256/SHA512 and 6 or 8 digits.")
    if not isinstance(period, int) or not 1 <= period <= 300:
        raise CredentialError("OTP period must be 1-300 seconds.")
    secret = settings.get("secret", "")
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    except (ValueError, binascii.Error):
        raise CredentialError("Invalid base32 OTP secret.") from None
    if not key:
        raise CredentialError("OTP secret is empty.")
    counter = int(time.time() if at is None else at) // period
    digest = hmac.new(key, struct.pack(">Q", counter), algorithm.lower()).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % (10**digits)).zfill(digits)


def parse_otp_url(value):
    """An https link that answers with the current OTP as bare digits; checked by fetching one code.

    The link alone yields valid codes, so it is a secret: errors never echo it.
    """
    value = value.strip()
    uri = urlparse(value)
    if uri.scheme != "https" or not uri.hostname:
        raise CredentialError("The OTP URL must be an https:// link.")
    fetch_otp(value)
    return value


def fetch_otp(url):
    import http.client
    import urllib.request

    # Cloudflare answers the default Python-urllib agent with 403.
    request = urllib.request.Request(url, headers={"User-Agent": "evo-cli"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code = response.read(64).decode(errors="replace").strip()
    except (OSError, ValueError, http.client.HTTPException):
        raise CredentialError("Cannot fetch the OTP from its URL; check the network and the link.") from None
    if not re.fullmatch(r"\d{6,8}", code):
        raise CredentialError("The OTP URL did not answer with a 6-8 digit code.")
    return code


def current_otp(profile):
    if profile.get("totp"):
        return totp(profile["totp"])
    if profile.get("otp_url"):
        return fetch_otp(profile["otp_url"])
    raise CredentialError("This profile needs OTP; run evo openvpn credentials PROFILE --otp or --otp-url.")


def qr_totp(path):
    decoder = shutil.which("zbarimg")
    if not decoder:
        raise CredentialError("QR decoding needs zbarimg (brew install zbar), or enter the secret without --qr.")
    result = subprocess.run(
        [decoder, "--quiet", "--raw", str(Path(path).resolve())],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    values = [line for line in result.stdout.splitlines() if line.startswith("otpauth://")]
    if result.returncode or len(values) != 1:
        raise CredentialError("Expected exactly one otpauth QR code in the image.")
    return parse_totp(values[0])


def app_profiles():
    if not APP.exists():
        return []
    result = subprocess.run([str(APP), "--list-profiles"], capture_output=True, text=True, timeout=15, check=False)
    if result.returncode:
        raise CredentialError("Cannot list OpenVPN Connect profiles.")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise CredentialError("Unexpected OpenVPN Connect profile list response.") from None


def runtime_dir():
    root = Path(os.environ.get("EVO_OPENVPN_HOME", str(Path.home() / ".evo" / "openvpn")))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or root.stat().st_uid != os.getuid():
        raise CredentialError("OpenVPN runtime directory must be owned by the current user, not a symlink.")
    root.chmod(0o700)
    return root


def session_path(name):
    profile_name(name)
    return runtime_dir() / hashlib.sha256(name.encode()).hexdigest()[:12]


def private_write(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)


def remember(name):
    private_write(runtime_dir() / "last", profile_name(name))


def last_profile():
    try:
        return (runtime_dir() / "last").read_text().strip()
    except OSError:
        return None


def _worker_alive(base):
    """The worker holds its lock for life, and the kernel releases it however the worker dies."""
    import fcntl

    try:
        with open(str(base) + ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _config_pids(base):
    """PIDs whose command line names this session's config (OpenVPN, its sudo or wrapper); None if unknown."""
    config = str(base) + ".ovpn"
    try:
        output = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "args="], capture_output=True, text=True, timeout=5, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [line.split(None, 1)[0] for line in output.splitlines() if config in line]


def _reap(name, last):
    """Finish the cleanup of a worker that died without it (SIGKILL, SIGTERM), once nothing of it runs.

    Otherwise its last published state would read as UNKNOWN forever, blocking connect and disconnect.
    """
    base = session_path(name)
    if _worker_alive(base):
        return {"profile": name, "state": "UNKNOWN", "error": "Worker unavailable; inspect OpenVPN processes."}
    pids = _config_pids(base)
    if pids is None:
        return {"profile": name, "state": "UNKNOWN", "error": "Worker gone; cannot list processes to confirm."}
    if pids:
        listed = " ".join(pids)
        error = f"OpenVPN still runs without its worker (PID {listed}); stop it with: sudo kill {listed}"
        return {"profile": name, "state": "UNKNOWN", "error": error}
    for suffix in (".sock", ".mgmt", ".ovpn"):
        Path(str(base) + suffix).unlink(missing_ok=True)
    state = {
        "profile": name,
        "state": "STOPPED",
        "error": f"Worker exited unexpectedly (last state {last['state']}); no OpenVPN process was left running.",
    }
    private_write(Path(str(base) + ".json"), json.dumps(state))
    return state


def _saved_state(name):
    path = Path(str(session_path(name)) + ".json")
    if path.exists():
        last = json.loads(path.read_text())
        if last["state"] not in ("FAILED", "STOPPED") or last.get("cleanup_failed"):
            return _reap(name, last)
        if last.get("error"):
            return {"profile": name, "state": "STOPPED", "error": last["error"]}
    return {"profile": name, "state": "STOPPED"}


def request(name, command="status"):
    endpoint = str(session_path(name)) + ".sock"
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        try:
            client.connect(endpoint)
        except (FileNotFoundError, ConnectionRefusedError):
            return _saved_state(name)
        # The worker closes after one reply; a log reply spans several reads.
        chunks = []
        try:
            client.sendall(command.encode() + b"\n")
            while chunk := client.recv(65536):
                chunks.append(chunk)
        except (BrokenPipeError, ConnectionResetError):
            chunks = []
    if not chunks:
        # A worker that is shutting down publishes its final state, then closes the control socket with
        # this request still queued (EOF on macOS, reset on Linux). Its outcome is in the saved state.
        return _saved_state(name)
    return json.loads(b"".join(chunks))


def quote(value):
    if any(c in value for c in "\r\n\x00"):
        raise CredentialError("Credentials must not contain newlines or NUL characters.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def rejection_reason(line):
    """The server's text in a Verification Failed notice, for the user; a dynamic challenge keeps only its prompt.

    OpenVPN writes >PASSWORD:Verification Failed: 'Auth' ['REASON'] (the brackets are its own). A CRV1 challenge
    carries a state ID and the username besides its prompt, so neither is shown.
    """
    reason = line.partition("['")[2].rpartition("']")[0]
    if reason.startswith("CRV1:"):
        return "dynamic challenge, not supported: " + reason.split(":", 4)[-1]
    return reason


def auth_commands(line, profile):
    # OpenVPN itself caches server-issued session tokens. This notification needs no reply.
    if line.startswith(">PASSWORD:Auth-Token:"):
        return ""
    if "Verification Failed" in line:
        reason = rejection_reason(line)
        detail = f": {reason}" if reason else "; check password/OTP enrollment before retrying"
        raise CredentialError(f"VPN authentication rejected{detail}.")
    if "Need 'Auth' username/password" not in line:
        raise CredentialError("Unsupported authentication challenge (private-key password or dynamic challenge).")
    username, password = profile.get("username", ""), profile.get("password", "")
    if not username or not password:
        raise CredentialError("Missing username/password; run evo openvpn credentials PROFILE.")
    if "SC:" in line:
        code = current_otp(profile)
        password = f"SCRV1:{base64.b64encode(password.encode()).decode()}:{base64.b64encode(code.encode()).decode()}"
    elif profile.get("totp") or profile.get("otp_url"):
        # PIN+OTP servers take the code appended to the password; no challenge announces it.
        password += current_otp(profile)
    return f'username "Auth" {quote(username)}\npassword "Auth" {quote(password)}\n'


def web_auth_url(message):
    """The sign-in URL of a pending-auth INFOMSG (WEB_AUTH:flags:url or the older OPEN_URL:url), else None."""
    if message.startswith("WEB_AUTH:"):
        # No proxy is announced, so flags hold no colon.
        url = message[9:].partition(":")[2]
    elif message.startswith("OPEN_URL:"):
        url = message[9:]
    else:
        return None
    if urlparse(url).scheme != "https" or any(c.isspace() or not c.isprintable() for c in url):
        raise CredentialError("VPN server sent an unusable sign-in URL.")
    return url


def open_url(url):
    """Open the sign-in page in the user's browser; the worker runs as the user, never as root."""
    opener = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
    if opener:
        try:
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def worker(name, timeout):
    """Keep the management channel alive for reauthentication; never persist raw VPN logs."""
    import fcntl

    sudo_password = sys.stdin.readline().rstrip("\n")
    base = session_path(name)
    state_path = Path(str(base) + ".json")
    config = Path(str(base) + ".ovpn")
    control_path, management_path = str(base) + ".sock", str(base) + ".mgmt"
    state = {"profile": name, "state": "STARTING"}
    # Served over the control socket for diagnosis; kept in memory only, gone with the worker.
    log = deque(maxlen=200)
    # One worker per profile; connect decides whether profiles may run side by side.
    # Held for the worker's whole life (flock) and closed in the outer finally.
    lock = open(str(base) + ".lock", "a")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return
    process, management = None, None
    selector = selectors.DefaultSelector()
    control, listener = socket.socket(socket.AF_UNIX), socket.socket(socket.AF_UNIX)

    def publish():
        private_write(state_path, json.dumps(state))

    try:
        profile = get_profile(name)
        remotes = validate_config(profile["config"])
        private_write(config, profile["config"])
        for path, server in ((control_path, control), (management_path, listener)):
            Path(path).unlink(missing_ok=True)
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen(2)
        selector.register(control, selectors.EVENT_READ, "control")
        selector.register(listener, selectors.EVENT_READ, "accept")
        publish()
        binary = shutil.which("openvpn")
        if not binary:
            raise CredentialError("OpenVPN binary missing; install openvpn first.")
        command = [
            binary,
            "--config",
            str(config),
            "--script-security",
            "1",
            "--remote-cert-tls",
            "server",
            "--management",
            management_path,
            "unix",
            "--management-client",
            "--management-query-passwords",
            "--management-hold",
            # No --remap-usr1/--connect-retry-max: soft restarts (ping-restart, connection-reset,
            # tls-error) must reconnect, not exit. The worker's deadline bounds the first connect,
            # and --management-client already exits OpenVPN if the worker goes away.
            "--auth-nocache",
            "--auth-retry",
            "none",
            "--connect-timeout",
            str(timeout),
            # Keep idle TCP sessions alive through NAT/firewalls; a server-pushed keepalive overrides it.
            "--ping",
            "10",
            "--verb",
            "3",
        ]
        if not uses_credentials(profile["config"]):
            # With no password to ask for, a server can add a sign-in step only through the browser (Access
            # Server SAML); announce it, or such a server refuses the client.
            command += ["--setenv", "IV_SSO", "openurl,webauth"]
        if ciphers := data_ciphers(profile["config"]):
            command += ["--data-ciphers", ciphers]
        if sys.platform == "darwin":
            command = split_dns(command, name)
        pinned = [] if takes_default_route(profile["config"]) else remotes
        if profile.get("otp_url"):
            pinned = [*pinned, urlparse(profile["otp_url"]).hostname]
        if sys.platform == "darwin":
            pinned = [*pinned, *lan_resolvers()]
        if bypass := lan_bypass(profile.get("bypass") or []):
            log.append(f"{time.strftime('%H:%M:%S')}  evo: kept on the LAN: {', '.join(bypass)}")
            pinned = [*pinned, *bypass]
        if pinned:
            command = pin_remotes(command, pinned)
        if os.geteuid() != 0:
            command = ["sudo", "-S", "-p", "", "--"] + command
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        process.stdin.write((sudo_password + "\n").encode())
        process.stdin.close()
        sudo_password = ""
        deadline = time.monotonic() + timeout
        buffer = b""
        stopping = False
        while process.poll() is None:
            if time.monotonic() > deadline:
                raise CredentialError("VPN connection timed out." if not stopping else "VPN shutdown timed out.")
            for key, _ in selector.select(0.2):
                if key.data == "control":
                    with control.accept()[0] as client:
                        client.settimeout(1)
                        try:
                            command = client.recv(64).strip()
                            if command == b"disconnect":
                                if management:
                                    management.sendall(b"signal SIGTERM\n")
                                stopping = True
                                state["state"] = "STOPPING"
                                deadline = time.monotonic() + 15
                                publish()
                            reply = {**state, "log": list(log)} if command == b"log" else state
                            client.sendall(json.dumps(reply).encode())
                        except (OSError, TimeoutError):
                            pass
                elif key.data == "accept":
                    management = listener.accept()[0]
                    management.settimeout(2)
                    selector.unregister(listener)
                    selector.register(management, selectors.EVENT_READ, "management")
                    # The hold flag survives restarts and OpenVPN resets the release on each one: without
                    # "hold off" every reconnect would wait forever for another "hold release".
                    management.sendall(b"state on\nlog on\nbytecount 2\nhold off\nhold release\n")
                    if stopping:
                        management.sendall(b"signal SIGTERM\n")
                else:
                    chunk = management.recv(8192)
                    if not chunk:
                        selector.unregister(management)
                        if not stopping:
                            state["state"] = "STOPPING"
                            deadline = time.monotonic() + 15
                        continue
                    buffer += chunk
                    if len(buffer) > 131072:
                        raise CredentialError("Unexpected management response size.")
                    while b"\n" in buffer:
                        raw, buffer = buffer.split(b"\n", 1)
                        line = raw.decode(errors="replace").strip()
                        if line.startswith(">PASSWORD:"):
                            management.sendall(auth_commands(line, get_profile(name)).encode())
                        elif line.startswith(">BYTECOUNT:"):
                            # Served live over the control socket; not worth a disk write every 2s.
                            received, _, sent = line[11:].partition(",")
                            if received.isdigit() and sent.isdigit():
                                state["bytes_in"], state["bytes_out"] = int(received), int(sent)
                        elif line.startswith(">LOG:"):
                            stamp, _, rest = line[5:].partition(",")
                            if stamp.isdigit():
                                clock = time.strftime("%H:%M:%S", time.localtime(int(stamp)))
                                log.append(f"{clock}  {rest.partition(',')[2]}")
                        elif line.startswith(">INFOMSG:"):
                            url = web_auth_url(line[9:])
                            if url:
                                state["auth_url"] = url
                                publish()
                                open_url(url)
                        elif line.startswith(">FATAL:"):
                            raise CredentialError("OpenVPN reported a fatal error; check config, TLS and permissions.")
                        elif line.startswith(">STATE:"):
                            fields = line[7:].split(",")
                            if len(fields) >= 4:
                                state["state"] = fields[1]
                                if fields[1] == "CONNECTED" and fields[2] == "SUCCESS":
                                    state["vpn_ip"] = fields[3]
                                    state["since"] = time.time()
                                    state.pop("auth_url", None)
                                    state.pop("auth_expires", None)
                                    # Once up, let OpenVPN retry for as long as the network is gone.
                                    deadline = float("inf")
                                elif fields[1] != "CONNECTED":
                                    state.pop("vpn_ip", None)
                                    state.pop("since", None)
                                if fields[1] == "AUTH_PENDING":
                                    # Signing in happens in the browser: allow the time the server gives it.
                                    # "timeout 180" in OpenVPN 2.6, a bare number in older notes.
                                    wait = fields[2].split()[-1] if fields[2] else ""
                                    wait = int(wait) if wait.isdigit() else 300
                                    deadline = max(deadline, time.monotonic() + wait)
                                    state["auth_expires"] = time.time() + wait
                                if fields[1] == "RECONNECTING":
                                    state["reconnects"] = state.get("reconnects", 0) + 1
                                if fields[1] in ("RECONNECTING", "EXITING"):
                                    state["last_reason"] = fields[2]
                                publish()
        if stopping:
            state = {"profile": name, "state": "STOPPED"}
        elif management is None:
            # --management-client connects back before OpenVPN touches the network, so it never ran.
            raise CredentialError(
                "OpenVPN never started: sudo refused the password (run connect again and retype it), "
                "or OpenVPN rejected its options."
            )
        else:
            reason = f" ({state['last_reason']})" if state.get("last_reason") else ""
            raise CredentialError(
                f"OpenVPN exited{reason}; check authentication, profile options, network and sudo access."
            )
    except Exception as exc:
        state = {
            "profile": name,
            "state": "FAILED",
            "error": str(exc)
            if isinstance(exc, CredentialError)
            else "OpenVPN worker failed; check local permissions and configuration.",
        }
    finally:
        if management:
            try:
                management.sendall(b"signal SIGTERM\n")
            except OSError:
                pass
            management.close()
        # Closing management triggers SIGTERM in OpenVPN, including if the worker crashes.
        if process:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                state = {
                    "profile": name,
                    "state": "FAILED",
                    "cleanup_failed": True,
                    "error": "OpenVPN did not exit; inspect processes manually.",
                }
        publish()
        selector.close()
        control.close()
        listener.close()
        for path in (control_path, management_path, config):
            Path(path).unlink(missing_ok=True)
        lock.close()


if __name__ == "__main__":
    worker(sys.argv[1], int(sys.argv[2]))
