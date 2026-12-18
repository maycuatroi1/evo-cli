import json
import socket
import struct
import subprocess
import sys
import threading

import pytest
from click.testing import CliRunner

from evo_cli.cli import cli
from evo_cli.commands.route import _dns, _dpi, _hosts, _page, _probe, _spoofdpi

launchd_only = pytest.mark.skipif(
    sys.platform == "win32", reason="launchd domains are per POSIX uid; SpoofDPI runs on macOS only"
)


def test_route_registered():
    assert "route" in cli.commands


def test_route_subcommands_registered():
    route = cli.commands["route"]
    for name in ("check", "probe", "open", "close", "status"):
        assert name in route.commands


def test_route_help_runs():
    result = CliRunner().invoke(cli, ["route", "--help"])
    assert result.exit_code == 0
    for word in ("poisoned", "DPI", "check", "probe"):
        assert word in result.output


def test_every_subcommand_help_runs():
    for name in ("check", "probe", "open", "close", "status"):
        result = CliRunner().invoke(cli, ["route", name, "--help"])
        assert result.exit_code == 0, name


def test_is_bogus():
    assert _dns.is_bogus("127.0.0.1")
    assert _dns.is_bogus("0.0.0.0")
    assert not _dns.is_bogus("162.159.152.4")
    assert not _dns.is_bogus("203.0.113.7")


def test_encode_qname_round_trip():
    encoded = _dns._encode_qname("store.steampowered.com")
    assert encoded.startswith(b"\x05store")
    assert encoded.endswith(b"\x00")
    assert _dns._skip_name(encoded, 0) == len(encoded)


def test_query_a_parses_an_answer(monkeypatch):
    host = "example.com"
    qname = _dns._encode_qname(host)
    header = struct.pack(">HHHHHH", 0x4242, 0x8180, 1, 1, 0, 0)
    question = qname + struct.pack(">HH", 1, 1)
    answer = qname + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton("93.184.216.34")
    packet = header + question + answer

    class FakeSocket:
        def __init__(self, *a, **kw):
            pass

        def settimeout(self, _):
            pass

        def sendto(self, *_):
            pass

        def recvfrom(self, _):
            return packet, ("8.8.8.8", 53)

        def close(self):
            pass

    monkeypatch.setattr(_dns.socket, "socket", FakeSocket)
    assert _dns.query_a(host, "8.8.8.8") == ["93.184.216.34"]


def test_trusted_union_drops_bogus_and_untrusted():
    answers = {
        "google": ["1.2.3.4"],
        "doh": ["1.2.3.4", "5.6.7.8"],
        "vnpt": ["127.0.0.1", "9.9.9.9"],
        "cloudflare": ["127.0.0.1"],
    }
    trusted = _dns._trusted_union(answers)
    assert trusted == ["1.2.3.4", "5.6.7.8"]


def _probe_row(ip, tcp=True, tls=False):
    return {"ip": ip, "sni": "x", "tcp": tcp, "tls": tls, "ms": 1.0 if tls else None, "error": None, "reset": not tls}


def test_verdict_open_when_a_probe_completes():
    probes = [_probe_row("1.2.3.4", tls=True)]
    assert _probe._verdict(["1.2.3.4"], probes, probes, None, False) == _probe.OPEN


def test_verdict_dns_poisoned_when_route_works_but_answer_lied():
    probes = [_probe_row("1.2.3.4", tls=True)]
    assert _probe._verdict(["1.2.3.4"], probes, probes, None, True) == _probe.DNS_POISONED


def test_verdict_sni_blocked_when_control_name_gets_through():
    probes = [_probe_row("1.2.3.4")]
    control = _probe_row("1.2.3.4", tls=True)
    assert _probe._verdict(["1.2.3.4"], probes, [], control, False) == _probe.SNI_BLOCKED


def test_verdict_ip_blocked_when_control_name_fails_too():
    probes = [_probe_row("1.2.3.4")]
    control = _probe_row("1.2.3.4")
    assert _probe._verdict(["1.2.3.4"], probes, [], control, False) == _probe.IP_BLOCKED


def test_verdict_unreachable_without_candidates():
    assert _probe._verdict([], [], [], None, False) == _probe.UNREACHABLE


def test_verdict_unreachable_when_tcp_never_opens():
    probes = [_probe_row("1.2.3.4", tcp=False)]
    control = _probe_row("1.2.3.4", tcp=False)
    assert _probe._verdict(["1.2.3.4"], probes, [], control, False) == _probe.UNREACHABLE


def test_verdict_address_blocked_when_only_a_foreign_address_works():
    probes = [_probe_row("5.6.7.8", tls=True), _probe_row("1.2.3.4", tcp=False)]
    assert _probe._verdict(["1.2.3.4", "5.6.7.8"], probes, probes[:1], None, False, False) == _probe.ADDRESS_BLOCKED


def _fake_network(monkeypatch, system, trusted, live):
    """Resolvers answer with ``system`` and ``trusted``; only the addresses in ``live`` finish a handshake."""
    answers = {"system": system, "resolvers": {"doh": trusted}, "trusted": trusted}
    monkeypatch.setattr(_dns, "gather", lambda host, include_vn=True: answers)
    tried = []

    def tls_probe(ip, sni, timeout=6.0):
        tried.append(ip)
        return _probe_row(ip, tcp=ip in live, tls=ip in live)

    monkeypatch.setattr(_probe, "tls_probe", tls_probe)
    return tried


def test_diagnose_probes_the_address_the_system_uses(monkeypatch):
    # www.facebook.com, 2026-10: the system answer is a real Meta address that the network drops,
    # while the one DoH hands out works. Testing only the DoH address read that as open.
    tried = _fake_network(monkeypatch, ["57.144.64.1"], ["157.240.13.35"], {"157.240.13.35"})
    report = _probe.diagnose("www.facebook.com")
    assert "57.144.64.1" in tried
    assert report["verdict"] == _probe.ADDRESS_BLOCKED
    assert report["best"] == "157.240.13.35"


def test_diagnose_open_when_the_system_address_works(monkeypatch):
    _fake_network(monkeypatch, ["1.2.3.4"], ["5.6.7.8"], {"1.2.3.4", "5.6.7.8"})
    assert _probe.diagnose("example.org")["verdict"] == _probe.OPEN


def test_diagnose_without_a_system_answer_needs_a_pin(monkeypatch):
    _fake_network(monkeypatch, None, ["5.6.7.8"], {"5.6.7.8"})
    assert _probe.diagnose("example.org")["verdict"] == _probe.DNS_POISONED


def test_open_pins_a_host_whose_system_address_is_blocked(monkeypatch):
    _fake_network(monkeypatch, ["57.144.64.1"], ["157.240.13.35"], {"157.240.13.35"})
    result = CliRunner().invoke(cli, ["route", "open", "www.facebook.com", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Would pin" in result.output and "157.240.13.35" in result.output


HOSTS_SAMPLE = "127.0.0.1 localhost\n192.168.1.9 nas.local\n"


def test_pin_and_unpin_leave_the_rest_of_hosts_alone(tmp_path):
    path = tmp_path / "hosts"
    path.write_text(HOSTS_SAMPLE, encoding="utf-8")

    _hosts.pin("medium.com", "1.2.3.4", path=path, make_backup=False)
    body = path.read_text(encoding="utf-8")
    assert "127.0.0.1 localhost" in body
    assert "192.168.1.9 nas.local" in body
    assert _hosts.read_block(path) == {"medium.com": "1.2.3.4"}

    _hosts.pin("steamcommunity.com", "5.6.7.8", path=path, make_backup=False)
    assert _hosts.read_block(path) == {"medium.com": "1.2.3.4", "steamcommunity.com": "5.6.7.8"}

    _, removed = _hosts.unpin("medium.com", path=path, make_backup=False)
    assert removed
    assert _hosts.read_block(path) == {"steamcommunity.com": "5.6.7.8"}


def test_pinning_twice_does_not_stack_blocks(tmp_path):
    path = tmp_path / "hosts"
    path.write_text(HOSTS_SAMPLE, encoding="utf-8")
    _hosts.pin("a.com", "1.1.1.1", path=path, make_backup=False)
    _hosts.pin("a.com", "2.2.2.2", path=path, make_backup=False)
    body = path.read_text(encoding="utf-8")
    assert body.count(_hosts.MARK_START) == 1
    assert _hosts.read_block(path) == {"a.com": "2.2.2.2"}


def test_clear_removes_the_block_entirely(tmp_path):
    path = tmp_path / "hosts"
    path.write_text(HOSTS_SAMPLE, encoding="utf-8")
    _hosts.pin("a.com", "1.1.1.1", path=path, make_backup=False)
    _hosts.clear(path=path, make_backup=False)
    body = path.read_text(encoding="utf-8")
    assert _hosts.MARK_START not in body
    assert body.strip() == HOSTS_SAMPLE.strip()
    assert _hosts.read_block(path) == {}


def test_unpin_a_host_we_never_pinned_is_a_no_op(tmp_path):
    path = tmp_path / "hosts"
    path.write_text(HOSTS_SAMPLE, encoding="utf-8")
    _, removed = _hosts.unpin("nothing.com", path=path, make_backup=False)
    assert not removed


def test_dpi_args_never_carry_max_payload():
    """--max-payload defaults to 1200 bytes and skips a modern Chrome ClientHello.

    That is the whole reason we spell the flags out instead of using the
    bundled `-5` preset: with the ceiling on, curl gets through and Chrome does
    not, which reads like anything but a fragmentation setting.
    """
    assert "--max-payload" not in _dpi.DEFAULT_ARGS
    assert "-5" not in _dpi.DEFAULT_ARGS
    assert "--reverse-frag" in _dpi.DEFAULT_ARGS


def test_verify_download_rejects_the_wrong_size(tmp_path):
    blob = tmp_path / "goodbyedpi.zip"
    blob.write_bytes(b"not the real archive")
    ok, reason = _dpi.verify_download(blob)
    assert not ok
    assert "size mismatch" in reason


def _fake_networksetup(proxies, calls):
    """A networksetup stand-in: ``proxies`` maps (service, kind) to (enabled, server, port)."""

    def run(*args):
        calls.append(args)
        out = ""
        if args[0] == "-listallnetworkservices":
            out = "An asterisk (*) denotes that a network service is disabled.\nWi-Fi\n*Old VPN\nUSB LAN\n"
        elif args[0].startswith("-get"):
            enabled, server, port = proxies.get((args[1], args[0][4:]), (False, "", "0"))
            out = f"Enabled: {'Yes' if enabled else 'No'}\nServer: {server}\nPort: {port}\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    return run


def test_spoofdpi_host_list_round_trips_with_subdomains(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    _spoofdpi._write_hosts(["medium.com", "x.com", "medium.com"])
    assert (tmp_path / "hosts.txt").read_text() == "medium.com\n**.medium.com\nx.com\n**.x.com\n"
    assert _spoofdpi.opened() == ["medium.com", "x.com"]


def test_spoofdpi_reads_a_host_list_from_before_the_double_star(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    (tmp_path / "hosts.txt").write_text("medium.com\n*.medium.com\n")
    assert _spoofdpi.opened() == ["medium.com"]


def test_spoofdpi_config_bypasses_only_the_opened_hosts():
    """Every other name goes straight through, so names only a VPN resolves keep working."""
    config = _spoofdpi.config("https")
    assert '[dns]\nmode = "system"' in config
    assert "skip = true" in config
    assert '"file:hosts.txt"' in config
    assert 'split-mode = "chunk", chunk-size = 16' in config


@pytest.mark.parametrize("mode", ["https", "system"])
def test_spoofdpi_config_round_trips_how_the_opened_hosts_resolve(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    assert _spoofdpi.current_dns_mode() is None
    assert _spoofdpi._write_config(mode)
    assert f'https-url = "{_spoofdpi.DOH_URL}"' in (tmp_path / "spoofdpi.toml").read_text()
    assert _spoofdpi.current_dns_mode() == mode
    assert not _spoofdpi._write_config(mode)


def test_spoofdpi_reads_the_dns_mode_of_a_config_from_before_the_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    (tmp_path / "spoofdpi.toml").write_text(
        '[dns]\nmode = "system"\n\n[[rules]]\ndns = { mode = "https", cache = true }\n'
    )
    assert _spoofdpi.current_dns_mode() == "https"


class _Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def _fake_opener(monkeypatch, outcome, seen):
    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, request.get_header("Accept"), timeout))
            if isinstance(outcome, Exception):
                raise outcome
            return _Reply(outcome)

    def build_opener(*handlers):
        seen.append([type(handler).__name__ for handler in handlers])
        return Opener()

    monkeypatch.setattr(_spoofdpi.urllib.request, "build_opener", build_opener)


@pytest.mark.parametrize(
    ("outcome", "answers"),
    [
        (struct.pack(">HHHHHH", 0, 0x8180, 1, 1, 0, 0), True),
        (struct.pack(">HHHHHH", 0, 0x8185, 1, 0, 0, 0), False),
        (b"<html>blocked</html>", False),
        (TimeoutError("timed out"), False),
    ],
)
def test_doh_probe_asks_straight_and_wants_a_dns_answer(monkeypatch, outcome, answers):
    seen = []
    _fake_opener(monkeypatch, outcome, seen)
    assert _spoofdpi._doh_answers() is answers
    assert seen[0] == ["ProxyHandler"]
    url, accept, timeout = seen[1]
    assert url.startswith(f"{_spoofdpi.DOH_URL}?dns=")
    assert accept == "application/dns-message"
    assert timeout < 3


@pytest.mark.parametrize(
    ("doh", "online", "mode"),
    [(True, True, "https"), (True, False, "https"), (False, True, "system"), (False, False, None)],
)
def test_dns_mode_falls_back_to_the_system_resolver_only_while_online(monkeypatch, doh, online, mode):
    monkeypatch.setattr(_spoofdpi, "_doh_answers", lambda: doh)
    monkeypatch.setattr(_spoofdpi, "_online", lambda: online)
    assert _spoofdpi.dns_mode() == mode


def _bypass_running(tmp_path, monkeypatch, mode, starts):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    _spoofdpi._write_hosts(["youtube.com"])
    _spoofdpi._write_config("https")
    monkeypatch.setattr(_spoofdpi, "_loaded", lambda label=_spoofdpi.LABEL: True)
    monkeypatch.setattr(_spoofdpi, "_start", lambda reload: starts.append(reload) or True)
    monkeypatch.setattr(_spoofdpi, "dns_mode", lambda: mode)


def test_refresh_switches_to_the_system_resolver_where_doh_is_blocked(tmp_path, monkeypatch, capsys):
    starts = []
    _bypass_running(tmp_path, monkeypatch, "system", starts)
    assert _spoofdpi.refresh() == "system"
    assert _spoofdpi.current_dns_mode() == "system"
    assert starts == [False]
    assert "the system resolver" in capsys.readouterr().out


def test_refresh_leaves_spoofdpi_alone_when_nothing_changed(tmp_path, monkeypatch):
    starts = []
    _bypass_running(tmp_path, monkeypatch, "https", starts)
    assert _spoofdpi.refresh() == "https"
    assert starts == []


def test_refresh_keeps_the_config_while_offline(tmp_path, monkeypatch):
    starts = []
    _bypass_running(tmp_path, monkeypatch, None, starts)
    assert _spoofdpi.refresh() == "https"
    assert starts == []


def test_refresh_does_nothing_while_the_bypass_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(_spoofdpi, "dns_mode", lambda: pytest.fail("probed with the bypass off"))
    assert _spoofdpi.refresh() is None


def test_dns_agent_runs_the_watch_module_on_every_network_change(tmp_path, monkeypatch):
    import importlib.util
    import plistlib

    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    assert _spoofdpi._write_dns_agent()
    job = plistlib.loads(_spoofdpi.agent_path(_spoofdpi.DNS_LABEL).read_bytes())
    assert job["Label"] == _spoofdpi.DNS_LABEL
    assert job["ProgramArguments"][1:] == ["-m", "evo_cli.commands.route._dnswatch"]
    assert importlib.util.find_spec(job["ProgramArguments"][2]) is not None
    assert job["WatchPaths"] == ["/var/run/resolv.conf"]
    assert "KeepAlive" not in job
    assert not _spoofdpi._write_dns_agent()


def test_spoofdpi_agent_logs_errors_only(tmp_path, monkeypatch):
    import plistlib

    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    assert _spoofdpi._write_agent("/opt/homebrew/bin/spoofdpi")
    args = plistlib.loads(_spoofdpi.agent_path().read_bytes())["ProgramArguments"]
    assert args[args.index("--log-level") + 1] == "error"
    assert not _spoofdpi._write_agent("/opt/homebrew/bin/spoofdpi")


@launchd_only
def test_cap_log_truncates_in_place_and_keeps_the_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_spoofdpi, "LOG_MAX_BYTES", 100)
    monkeypatch.setattr(_spoofdpi, "LOG_TAIL_BYTES", 10)
    log = _spoofdpi.log_path()
    assert not _spoofdpi.cap_log()
    log.parent.mkdir(parents=True)
    log.write_bytes(b"x" * 95 + b"0123456789")
    with log.open("ab") as spoofdpi:
        assert _spoofdpi.cap_log()
        spoofdpi.write(b"next\n")
    assert log.read_bytes() == b"next\n"
    assert log.with_name(f"{log.name}.1").read_bytes() == b"0123456789"
    assert not _spoofdpi.cap_log()


@launchd_only
def test_remove_drops_the_dns_agent_too(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_spoofdpi, "clear_system_proxy", list)
    calls = []
    monkeypatch.setattr(_spoofdpi, "_launchctl", lambda *args: calls.append(args))
    _spoofdpi._write_dns_agent()
    _spoofdpi.remove()
    assert [call[1].rsplit("/", 1)[1] for call in calls] == [_spoofdpi.DNS_LABEL, _spoofdpi.LABEL]
    assert not _spoofdpi.agent_path(_spoofdpi.DNS_LABEL).exists()


def test_network_services_skip_the_header_and_disabled_ones(monkeypatch):
    monkeypatch.setattr(_spoofdpi, "_networksetup", _fake_networksetup({}, []))
    assert _spoofdpi.network_services() == ["Wi-Fi", "USB LAN"]


def test_ensure_refuses_to_replace_a_proxy_the_user_set(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    proxies = {("Wi-Fi", "securewebproxy"): (True, "10.0.0.1", "3128")}
    monkeypatch.setattr(_spoofdpi, "_networksetup", _fake_networksetup(proxies, []))
    with pytest.raises(RuntimeError, match=r"Wi-Fi \(10.0.0.1:3128\)"):
        _spoofdpi.ensure("medium.com")
    assert not (tmp_path / "hosts.txt").exists()


def test_clear_system_proxy_turns_off_only_ours(monkeypatch):
    ours = (True, _spoofdpi.LISTEN_HOST, str(_spoofdpi.LISTEN_PORT))
    proxies = {
        ("Wi-Fi", "webproxy"): ours,
        ("Wi-Fi", "securewebproxy"): ours,
        ("USB LAN", "webproxy"): (True, "10.0.0.1", "3128"),
    }
    calls = []
    monkeypatch.setattr(_spoofdpi, "_networksetup", _fake_networksetup(proxies, calls))
    assert _spoofdpi.clear_system_proxy() == ["Wi-Fi"]
    offs = [call for call in calls if call[0].endswith("state")]
    assert offs == [("-setwebproxystate", "Wi-Fi", "off"), ("-setsecurewebproxystate", "Wi-Fi", "off")]


def test_forgetting_the_last_host_removes_the_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    _spoofdpi._write_hosts(["medium.com"])
    removed = []
    monkeypatch.setattr(_spoofdpi, "remove", lambda: removed.append(True) or True)
    _spoofdpi.forget("medium.com")
    assert removed == [True]


def _fake_launchctl(calls, bootstrap_codes):
    """launchctl whose bootstraps answer with ``bootstrap_codes`` in turn; every other verb succeeds."""
    codes = iter(bootstrap_codes)

    def run(*args):
        calls.append(args[0])
        code = next(codes) if args[0] == "bootstrap" else 0
        stderr = "Bootstrap failed: 5: Input/output error" if code else ""
        return subprocess.CompletedProcess(["launchctl", *args], code, "", stderr)

    return run


@launchd_only
def test_bootstrap_retries_while_launchd_still_holds_the_booted_out_job(tmp_path, monkeypatch):
    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_spoofdpi.time, "sleep", lambda seconds: None)
    loaded = iter([True, False])
    monkeypatch.setattr(_spoofdpi, "_loaded", lambda label=_spoofdpi.LABEL: next(loaded))
    calls = []
    monkeypatch.setattr(_spoofdpi, "_launchctl", _fake_launchctl(calls, [5, 5, 0]))
    assert _spoofdpi._bootstrap().returncode == 0
    assert calls == ["bootstrap"] * 3


@launchd_only
def test_a_failed_restart_clears_the_system_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(_spoofdpi.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_spoofdpi, "BOOTSTRAP_SECONDS", 0)
    monkeypatch.setattr(_spoofdpi, "_loaded", lambda label=_spoofdpi.LABEL: False)
    monkeypatch.setattr(_spoofdpi, "_listening", lambda timeout=0.5: False)
    monkeypatch.setattr(_spoofdpi, "_launchctl", _fake_launchctl([], [5]))
    cleared = []
    monkeypatch.setattr(_spoofdpi, "clear_system_proxy", lambda: cleared.append(True))
    with pytest.raises(RuntimeError, match="Input/output error"):
        _spoofdpi._start(reload=True)
    assert cleared == [True]


def test_a_proxy_port_that_never_comes_back_clears_the_system_proxy(monkeypatch):
    monkeypatch.setattr(_spoofdpi, "_launch", lambda reload: False)
    cleared = []
    monkeypatch.setattr(_spoofdpi, "clear_system_proxy", lambda: cleared.append(True))
    assert _spoofdpi._start(reload=False) is False
    assert cleared == [True]


def test_a_working_restart_keeps_the_system_proxy(monkeypatch):
    monkeypatch.setattr(_spoofdpi, "_launch", lambda reload: True)
    monkeypatch.setattr(_spoofdpi, "clear_system_proxy", lambda: pytest.fail("cleared a working proxy"))
    assert _spoofdpi._start(reload=False) is True


def test_forgetting_one_host_restarts_with_the_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    _spoofdpi._write_hosts(["medium.com", "x.com"])
    starts = []
    monkeypatch.setattr(_spoofdpi, "_start", lambda reload: starts.append(reload) or True)
    _spoofdpi.forget("medium.com")
    assert _spoofdpi.opened() == ["x.com"]
    assert starts == [False]


def _one_reply_proxy(reply):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(reply)
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()


def test_proxy_probe_reports_a_refused_connect():
    proxy = _one_reply_proxy(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    row = _probe.proxy_probe("medium.com", proxy, timeout=2)
    assert not row["tcp"] and not row["tls"]
    assert "403" in row["error"]


PAGE_HTML = """
<html><head>
<link rel="canonical" href="https://other.example/">
<link rel="stylesheet" href="https://store.fastly.steamstatic.com/a.css">
<link rel="preconnect" href="//shared.fastly.steamstatic.com">
<link rel="icon" href="/favicon.ico">
<script src="https://cdn.fastly.steamstatic.com/a.js"></script>
</head><body>
<a href="https://steamcommunity.com/">a link is not a load</a>
<img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=">
<img src="https://1.2.3.4/a.png" srcset="https://img.example.org/a.png 1x, https://img2.example.org/a.png 2x">
</body></html>
"""


def test_asset_hosts_are_what_a_browser_loads_by_itself():
    assert _page.asset_hosts(PAGE_HTML, "https://store.steampowered.com/") == [
        "store.fastly.steamstatic.com",
        "shared.fastly.steamstatic.com",
        "store.steampowered.com",
        "cdn.fastly.steamstatic.com",
        "img.example.org",
        "img2.example.org",
    ]


@pytest.mark.parametrize(
    "host, family",
    [
        ("store.fastly.steamstatic.com", "steamstatic.com"),
        ("medium.com", "medium.com"),
        ("static.example.com.vn", "example.com.vn"),
        ("www.example.co.uk", "example.co.uk"),
        ("a.b.example.io", "example.io"),
    ],
)
def test_registrable(host, family):
    assert _page.registrable(host) == family


def _fake_page(monkeypatch, html, dead=(), final_url="https://store.steampowered.com/"):
    seen = []

    def reachable(name, timeout=6.0):
        seen.append(name)
        return name not in dead

    monkeypatch.setattr(_page, "fetch", lambda host, proxy=None, timeout=6.0: (final_url, html))
    monkeypatch.setattr(_probe, "reachable", reachable)
    return seen


def test_blocked_hosts_keeps_only_what_fails_and_is_not_covered(monkeypatch):
    dead = {"store.fastly.steamstatic.com", "cdn.fastly.steamstatic.com", "steampowered.com"}
    seen = _fake_page(monkeypatch, PAGE_HTML, dead)
    blocked = _page.blocked_hosts("store.steampowered.com", None, ["example.org"])
    assert blocked == ["store.fastly.steamstatic.com", "cdn.fastly.steamstatic.com", "steampowered.com"]
    # The host itself and what the bypass already covers read as blocked over a raw socket, so they are not asked.
    assert "store.steampowered.com" not in seen and "img.example.org" not in seen


def test_reachable_ignores_a_bogus_answer_and_tries_each_address(monkeypatch):
    monkeypatch.setattr(_dns, "system_resolve", lambda host: ["127.0.0.1", "1.2.3.4", "5.6.7.8"])
    monkeypatch.setattr(_probe, "tls_probe", lambda ip, sni, timeout=6.0: _probe_row(ip, tls=ip == "5.6.7.8"))
    assert _probe.reachable("example.org")
    monkeypatch.setattr(_dns, "system_resolve", lambda host: ["127.0.0.1"])
    assert not _probe.reachable("example.org")
    monkeypatch.setattr(_dns, "system_resolve", lambda host: None)
    assert not _probe.reachable("example.org")


def _fake_macos_bypass(monkeypatch, tmp_path, proxy_fails=()):
    """A sni-blocked host on macOS; ``ensure`` only records what it was asked to open."""
    opened = []

    def ensure(*hosts):
        opened.append(hosts)
        return {"running": True, "proxy": ["Wi-Fi"]}

    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(_dpi, "is_macos", lambda: True)
    monkeypatch.setattr(_dpi, "is_admin", lambda: False)
    monkeypatch.setattr(_probe, "diagnose", lambda host, timeout: {"host": host, "verdict": _probe.SNI_BLOCKED})
    monkeypatch.setattr(_spoofdpi, "ensure", ensure)
    monkeypatch.setattr(_spoofdpi, "browser_overrides", list)
    monkeypatch.setattr(
        _probe, "proxy_probe", lambda host, proxy, timeout=6.0: _probe_row(host, tls=host not in proxy_fails)
    )
    return opened


def test_open_adds_the_domains_a_page_needs_to_the_bypass(monkeypatch, tmp_path):
    opened = _fake_macos_bypass(monkeypatch, tmp_path)
    _fake_page(monkeypatch, PAGE_HTML, {"store.fastly.steamstatic.com", "cdn.fastly.steamstatic.com"})
    result = CliRunner().invoke(cli, ["route", "open", "store.steampowered.com"])
    assert result.exit_code == 0, result.output
    assert opened == [("store.steampowered.com",), ("steamstatic.com",)]


def test_open_host_only_never_reads_the_page(monkeypatch, tmp_path):
    opened = _fake_macos_bypass(monkeypatch, tmp_path)
    seen = _fake_page(monkeypatch, PAGE_HTML, {"store.fastly.steamstatic.com"})
    result = CliRunner().invoke(cli, ["route", "open", "store.steampowered.com", "--host-only"])
    assert result.exit_code == 0, result.output
    assert opened == [("store.steampowered.com",)]
    assert seen == []


def test_open_says_when_a_page_host_stays_blocked(monkeypatch, tmp_path):
    _fake_macos_bypass(monkeypatch, tmp_path, proxy_fails={"cdn.fastly.steamstatic.com"})
    _fake_page(monkeypatch, PAGE_HTML, {"cdn.fastly.steamstatic.com"})
    result = CliRunner().invoke(cli, ["route", "open", "store.steampowered.com"])
    assert result.exit_code == 0, result.output
    assert "Still failing through the bypass" in result.output


def test_open_survives_a_page_it_cannot_read(monkeypatch, tmp_path):
    opened = _fake_macos_bypass(monkeypatch, tmp_path)

    def refuse(host, proxy=None, timeout=6.0):
        raise OSError("HTTP Error 403: Forbidden")

    monkeypatch.setattr(_page, "fetch", refuse)
    result = CliRunner().invoke(cli, ["route", "open", "medium.com"])
    assert result.exit_code == 0, result.output
    assert opened == [("medium.com",)]
    assert "unchecked" in result.output


def test_open_with_a_pin_reports_the_page_hosts_it_cannot_reach(monkeypatch, tmp_path):
    monkeypatch.setenv("EVO_ROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(_dpi, "is_admin", lambda: True)
    monkeypatch.setattr(_hosts, "pin", lambda host, ip: {host: ip})
    report = {
        "host": "www.example.org",
        "verdict": _probe.ADDRESS_BLOCKED,
        "best": "5.6.7.8",
        "working": [_probe_row("5.6.7.8", tls=True)],
    }
    after = {**report, "verdict": _probe.OPEN}
    reports = iter([report, after])
    monkeypatch.setattr(_probe, "diagnose", lambda host, timeout: next(reports))
    _fake_page(monkeypatch, PAGE_HTML, {"cdn.fastly.steamstatic.com"})
    result = CliRunner().invoke(cli, ["route", "open", "www.example.org"])
    assert result.exit_code == 0, result.output
    assert "cdn.fastly.steamstatic.com" in result.output


def test_open_on_linux_names_the_supported_systems(monkeypatch):
    monkeypatch.setattr(_dpi, "is_macos", lambda: False)
    monkeypatch.setattr(_dpi, "is_windows", lambda: False)
    monkeypatch.setattr(_probe, "diagnose", lambda host, timeout: {"host": host, "verdict": _probe.SNI_BLOCKED})
    result = CliRunner().invoke(cli, ["route", "open", "medium.com"])
    assert result.exit_code == 1
    assert "Windows and macOS" in result.output


def _profile(support, browser, profile, settings, extensions=None):
    root = support / browser / profile
    root.mkdir(parents=True)
    (root / "Secure Preferences").write_text(json.dumps({"extensions": {"settings": settings}}), encoding="utf-8")
    for ext_id, name in (extensions or {}).items():
        version = root / "Extensions" / ext_id / "1.0_0"
        (version / "_locales" / "en").mkdir(parents=True)
        # Chrome writes manifests with a BOM, and most names are localised.
        (version / "manifest.json").write_text(
            "\ufeff" + json.dumps({"name": "__MSG_extName__", "default_locale": "en"}), encoding="utf-8"
        )
        (version / "_locales" / "en" / "messages.json").write_text(
            json.dumps({"extname": {"message": name}}), encoding="utf-8"
        )


def test_browser_overrides_name_enabled_proxy_extensions_only(tmp_path):
    """A VPN extension left at `direct` still hides the system proxy from Chrome."""
    _profile(
        tmp_path,
        "Google/Chrome",
        "Default",
        {
            "vpn": {"preferences": {"proxy": {"mode": "direct"}}},
            "off": {"preferences": {"proxy": {"mode": "direct"}}, "disable_reasons": [1]},
            "plain": {"preferences": {}},
        },
        {"vpn": "Windscribe", "off": "Decodo"},
    )
    _profile(tmp_path, "BraveSoftware/Brave-Browser", "Profile 1", {"x": {"preferences": {"proxy": {}}}})
    assert _spoofdpi.browser_overrides(tmp_path) == ["Chrome (Default): Windscribe", "Brave-Browser (Profile 1): x"]
