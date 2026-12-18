import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import rich_click as click

from evo_cli.credentials.store import CredentialError, get_value

DEFAULT_INSTANCE = "default"
USER_AGENT = "evo-cli-dokploy/1"
REQUEST_TIMEOUT_SECONDS = 120
PROCEDURE = re.compile(r"[A-Za-z][A-Za-z0-9]*\.[A-Za-z][A-Za-z0-9]*")
SECRET_TOKENS = {
    "pass", "passwd", "password", "secret", "secrets", "token", "key", "apikey", "env", "content",
    "pem", "cert", "certificate", "private", "credential", "credentials", "auth", "cookie", "dsn",
    "args", "file",
}  # fmt: skip
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
USERINFO = re.compile(r"(://)[^/@\s]+@")
MESSAGE_LIMIT = 300
TERMINAL_STATUSES = {"done", "error"}
SETTLE_POLLS = 3

EPILOG = (
    "**Examples**\n\n"
    "- `evo dokploy api GET project.all --fields 0.name`\n"
    "- `evo dokploy api GET compose.one composeId=abc --fields name,composeStatus`\n"
    "- `evo dokploy api POST compose.redeploy composeId=abc --yes`\n"
    "- `evo dokploy deploy --compose abc --wait`\n\n"
    "Keys come from env vars (`DOKPLOY_URL`/`DOKPLOY_API_KEY`, or `DOKPLOY_<INSTANCE>_*` / "
    "`<INSTANCE>_DOKPLOY_*`), else `evo cred` (`dokploy_url`/`dokploy_api_key`, "
    "`dokploy_<instance>_*`, or `<instance>.dokploy.*`). The full response goes to a 0600 file "
    "under `~/.evo/dokploy/`; stdout only gets the status, that path and the requested fields, "
    "redacted."
)


class DokployError(click.ClickException):
    pass


def _tokens(name):
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    return [t.lower() for t in re.split(r"[^A-Za-z0-9]+", spaced) if t]


def _secret_name(name):
    words = _tokens(name)
    if not words or words[-1] == "id":
        return False
    return any(w in SECRET_TOKENS for w in words) or "".join(words) in SECRET_TOKENS


def _env_names(text):
    rows = []
    for line in (text or "").splitlines():
        m = ENV_LINE.match(line)
        if m and not line.lstrip().startswith("#"):
            rows.append(m.group(1))
    return rows


def redact_string(value):
    if "-----BEGIN" in value:
        return "<redacted pem>"
    names = _env_names(value)
    if len(names) >= 2:
        return f"<env block: {len(names)} names>"
    return USERINFO.sub(r"\1<redacted>@", value)


def redact(value, name=None):
    if name is not None and _secret_name(name):
        return "<redacted>" if value not in (None, "", [], {}) else value
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_string(value)
    return value


def select(value, path):
    head, _, rest = path.partition(".")
    if head == "*":
        if not isinstance(value, list):
            return None
        return [select(v, rest) if rest else v for v in value]
    if isinstance(value, list) and head.isdigit():
        value = value[int(head)] if int(head) < len(value) else None
    elif isinstance(value, dict):
        value = value.get(head)
    else:
        return None
    return select(value, rest) if rest and value is not None else value


def _redact_field(value, path):
    names = [p for p in path.split(".") if p != "*" and not p.isdigit()]
    name = names[-1] if names else None

    def walk(v, stars):
        if stars and isinstance(v, list):
            return [walk(x, stars - 1) for x in v]
        return redact(v, name)

    return walk(value, path.split(".").count("*"))


def _type_name(value):
    kinds = {dict: "object", list: "list", str: "str", bool: "bool", int: "int", float: "float"}
    return kinds.get(type(value), "null")


def _shape(value):
    if isinstance(value, dict):
        return "keys: " + _keys_line(value)
    if isinstance(value, list):
        first = next((v for v in value if isinstance(v, dict)), None)
        line = f"list of {len(value)}"
        return line + ("; item keys: " + _keys_line(first) if first else "")
    return _type_name(value)


def _keys_line(d):
    return ", ".join(f"{k}({'secret' if _secret_name(k) else _type_name(v)})" for k, v in d.items())


def _credential(key_path):
    try:
        value = get_value(key_path)
    except CredentialError as exc:
        raise DokployError(f"credential {key_path} not found; save it with `evo cred` ({exc})") from exc
    if not isinstance(value, str) or not value.strip():
        raise DokployError(f"credential {key_path} is empty")
    return value.strip()


def _env_names_for(instance, kind):
    if instance == DEFAULT_INSTANCE:
        return ("DOKPLOY_URL",) if kind == "url" else ("DOKPLOY_API_KEY",)
    tag = re.sub(r"[^A-Za-z0-9]+", "_", instance).upper().strip("_")
    if kind == "url":
        return (f"DOKPLOY_{tag}_URL", f"{tag}_DOKPLOY_URL", f"{tag}_DOKPLOY_BASE")
    return (f"DOKPLOY_{tag}_API_KEY", f"{tag}_DOKPLOY_API_KEY")


def _cred_keys_for(instance, kind):
    suffix = "url" if kind == "url" else "api_key"
    if instance == DEFAULT_INSTANCE:
        return (f"dokploy_{suffix}",)
    return (f"dokploy_{instance}_{suffix}", f"{instance}.dokploy.{suffix}")


def _resolve_value(instance, kind, explicit_key):
    if explicit_key:
        return _credential(explicit_key)
    env_names = _env_names_for(instance, kind)
    for var in env_names:
        value = os.environ.get(var, "").strip()
        if value:
            return value
    keys = _cred_keys_for(instance, kind)
    for key_path in keys:
        try:
            value = get_value(key_path)
        except CredentialError:
            continue
        if not isinstance(value, str) or not value.strip():
            raise DokployError(f"credential {key_path} is empty")
        return value.strip()
    joined_keys = " or ".join(keys)
    joined_env = " / ".join(env_names)
    raise DokployError(f"credential {joined_keys} not found (or set {joined_env})")


def _connection(instance, url_key, key_key):
    url = _resolve_value(instance, "url", url_key)
    key = _resolve_value(instance, "api_key", key_key)
    base = url.rstrip("/")
    if not base.endswith("/api"):
        base += "/api"
    return base + "/", key


def _request(base, key, method, procedure, params=None, body=None):
    url = base + procedure
    data = None
    if method == "GET" and params:
        url += "?" + urllib.parse.urlencode(params)
    if method == "POST":
        data = json.dumps(body if body is not None else params or {}).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "x-api-key": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise DokployError(f"request to {procedure} failed: {type(exc).__name__}") from exc


def _store_body(procedure, raw):
    directory = Path.home() / ".evo" / "dokploy"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{procedure}-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    os.chmod(path, 0o600)
    return path


def _parse_json(raw):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _pairs(pairs):
    params = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            raise DokployError(f"expected name=value, got {pair!r}")
        params[name] = value
    return params


def _echo_result(status, procedure, path, raw, fields):
    data = _parse_json(raw)
    click.echo(f"HTTP {status} {procedure} -> {path}")
    if data is None:
        click.echo(f"body: {len(raw)} bytes, not JSON")
    elif fields:
        for f in fields:
            click.echo(f"{f}: {json.dumps(_redact_field(select(data, f), f), ensure_ascii=False)}")
    else:
        click.echo(f"shape: {_shape(data)}")
    if not 200 <= status < 300 and isinstance(data, dict) and isinstance(data.get("message"), str):
        click.echo(f"message: {redact_string(data['message'])[:MESSAGE_LIMIT]}")


instance_options = [
    click.option("--instance", default=DEFAULT_INSTANCE, show_default=True, help="Dokploy instance name in evo cred."),
    click.option(
        "--url-key",
        help="Credential key of the panel URL (default dokploy_url, dokploy_INSTANCE_url, or INSTANCE.dokploy.url).",
    ),
    click.option(
        "--key-key",
        help="Credential key of the API key (default dokploy_api_key, dokploy_INSTANCE_api_key, or INSTANCE.dokploy.api_key).",
    ),
]


def _with_instance(func):
    for option in reversed(instance_options):
        func = option(func)
    return func


@click.group("dokploy", help="Call a Dokploy panel and deploy apps without printing secrets.", epilog=EPILOG)
def dokploy_group():
    pass


@dokploy_group.command("api", epilog=EPILOG)
@click.argument("method", type=click.Choice(["GET", "POST"], case_sensitive=False))
@click.argument("endpoint")
@click.argument("pairs", nargs=-1)
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False), help="JSON body for POST.")
@click.option("--fields", help="Comma-separated dotted paths to print, e.g. name,mounts.*.mountPath.")
@click.option("--yes", is_flag=True, help="Required for POST, which changes the panel.")
@_with_instance
def api_command(method, endpoint, pairs, body_file, fields, yes, instance, url_key, key_key):
    """Call a procedure; the body is saved to a private file, never printed."""
    method = method.upper()
    if not PROCEDURE.fullmatch(endpoint):
        raise DokployError(f"endpoint must look like router.name, got {endpoint!r}")
    params = _pairs(pairs)
    body = None
    if body_file:
        try:
            body = json.loads(Path(body_file).read_text(encoding="utf-8"))
        except ValueError as exc:
            raise DokployError(f"{body_file} is not valid JSON") from exc
    if method == "POST" and not yes:
        sent = body if body is not None else params
        names = sorted(sent) if isinstance(sent, dict) else _type_name(sent)
        click.echo(f"would POST {endpoint} with fields {names}; add --yes to send", err=True)
        raise click.exceptions.Exit(2)
    base, key = _connection(instance, url_key, key_key)
    status, raw = _request(base, key, method, endpoint, params, body)
    path = _store_body(endpoint, raw)
    wanted = [f.strip() for f in fields.split(",") if f.strip()] if fields else []
    _echo_result(status, endpoint, path, raw, wanted)
    if not 200 <= status < 300:
        raise click.exceptions.Exit(1)


@dokploy_group.command("deploy", epilog=EPILOG)
@click.option("--compose", "compose_id", help="Compose id to deploy.")
@click.option("--app", "app_id", help="Application id to deploy.")
@click.option("--wait", is_flag=True, help="Poll until the deploy is done or failed.")
@click.option("--timeout", default=600, show_default=True, type=int, help="Seconds to wait with --wait.")
@click.option("--interval", default=5.0, show_default=True, type=float, help="Seconds between polls.")
@_with_instance
def deploy_command(compose_id, app_id, wait, timeout, interval, instance, url_key, key_key):
    """Trigger a deploy of a compose stack or an application."""
    if bool(compose_id) == bool(app_id):
        raise DokployError("give exactly one of --compose or --app")
    kind, ident = ("compose", compose_id) if compose_id else ("application", app_id)
    id_field, status_field = f"{kind}Id", f"{kind}Status"
    base, key = _connection(instance, url_key, key_key)
    status, raw = _request(base, key, "POST", f"{kind}.deploy", body={id_field: ident})
    path = _store_body(f"{kind}.deploy", raw)
    click.echo(f"HTTP {status} {kind}.deploy -> {path}")
    if not 200 <= status < 300:
        data = _parse_json(raw)
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            click.echo(f"message: {redact_string(data['message'])[:MESSAGE_LIMIT]}")
        raise click.exceptions.Exit(1)
    if not wait:
        return
    deadline = time.monotonic() + timeout
    seen_running = False
    polls = 0
    while True:
        status, raw = _request(base, key, "GET", f"{kind}.one", {id_field: ident})
        data = _parse_json(raw) if 200 <= status < 300 else None
        current = data.get(status_field) if isinstance(data, dict) else None
        polls += 1
        click.echo(f"{status_field}: {current}")
        seen_running = seen_running or current == "running"
        if current in TERMINAL_STATUSES and (seen_running or polls >= SETTLE_POLLS):
            if current == "error":
                raise click.exceptions.Exit(1)
            return
        if time.monotonic() >= deadline:
            raise DokployError(f"timed out after {timeout}s waiting for {kind} {ident}")
        time.sleep(interval)
