import json
import os
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from click.testing import CliRunner

from evo_cli.cli import cli
from evo_cli.commands import dokploy
from evo_cli.credentials.store import CredentialError

API_KEY = "dpk-super-secret-value"
ENV_BLOCK = "DATABASE_URL=postgres://u:pw@db/x\nSECRET_TOKEN=abc123\nMODE=prod"

PROJECTS = [{"name": "alpha", "env": ENV_BLOCK, "registryPassword": "hunter2", "projectId": "p1"}]


class Stub:
    def __init__(self):
        self.requests = []
        self.statuses = []


@pytest.fixture
def stub():
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, payload):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            state.requests.append(
                (method, self.path, self.headers.get("x-api-key"), body, self.headers.get("User-Agent"))
            )
            route = self.path.split("?")[0]
            if route == "/api/project.all":
                self._send(200, PROJECTS)
            elif route == "/api/compose.deploy":
                self._send(200, {"success": True})
            elif route == "/api/compose.one":
                current = state.statuses.pop(0) if len(state.statuses) > 1 else state.statuses[0]
                self._send(200, {"composeStatus": current, "env": ENV_BLOCK})
            else:
                self._send(404, {"message": "no such procedure"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def home(stub, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in list(os.environ):
        if "DOKPLOY" in var:
            monkeypatch.delenv(var, raising=False)
    creds = {
        "dokploy_lab_url": stub.url,
        "dokploy_lab_api_key": API_KEY,
        "nested.dokploy.url": stub.url,
        "nested.dokploy.api_key": API_KEY,
    }

    def fake_get(path):
        if path not in creds:
            raise CredentialError(f"key not found: {path}")
        return creds[path]

    monkeypatch.setattr(dokploy, "get_value", fake_get)
    return tmp_path


def invoke(*args):
    return CliRunner().invoke(cli, ["dokploy", *args, "--instance", "lab"])


def test_dokploy_is_listed_in_help():
    result = CliRunner().invoke(cli, ["--help"])
    assert "dokploy" in result.output


def test_get_with_fields_prints_no_key_and_no_env_block(home, stub):
    result = invoke("api", "GET", "project.all", "--fields", "0.name,0.env,0.registryPassword")
    assert result.exit_code == 0, result.output
    assert '0.name: "alpha"' in result.output
    assert API_KEY not in result.output
    for leaked in ("postgres://u:pw", "SECRET_TOKEN", "abc123", "hunter2"):
        assert leaked not in result.output
    assert stub.requests[0][2] == API_KEY
    assert stub.requests[0][4] == dokploy.USER_AGENT
    saved = list((home / ".evo" / "dokploy").glob("project.all-*.json"))
    assert len(saved) == 1
    if sys.platform != "win32":
        assert stat.S_IMODE(saved[0].stat().st_mode) == 0o600
    assert json.loads(saved[0].read_text()) == PROJECTS


def test_env_block_in_non_secret_field_is_summarised():
    value = dokploy.redact({"settings": ENV_BLOCK, "url": "https://u:pw@host/x"})
    assert value["settings"] == "<env block: 3 names>"
    assert value["url"] == "https://<redacted>@host/x"


def test_without_fields_only_the_shape_is_printed(home):
    result = invoke("api", "GET", "project.all")
    assert result.exit_code == 0
    assert "env(secret)" in result.output
    assert "SECRET_TOKEN" not in result.output


def test_http_error_exits_nonzero_with_message(home):
    result = invoke("api", "GET", "nope.thing")
    assert result.exit_code == 1
    assert "HTTP 404" in result.output
    assert "no such procedure" in result.output


def test_missing_credential_is_reported(home):
    result = CliRunner().invoke(cli, ["dokploy", "api", "GET", "project.all", "--instance", "other"])
    assert result.exit_code != 0
    assert "dokploy_other_url" in result.output


def test_deploy_wait_reaches_done(home, stub):
    stub.statuses = ["running", "running", "done"]
    result = invoke("deploy", "--compose", "c1", "--wait", "--interval", "0")
    assert result.exit_code == 0, result.output
    assert "composeStatus: done" in result.output
    assert stub.requests[0][3] == {"composeId": "c1"}
    assert API_KEY not in result.output


def test_deploy_wait_error_exits_nonzero(home, stub):
    stub.statuses = ["running", "error"]
    result = invoke("deploy", "--compose", "c1", "--wait", "--interval", "0")
    assert result.exit_code == 1
    assert "composeStatus: error" in result.output


def test_deploy_requires_exactly_one_target(home):
    assert invoke("deploy").exit_code != 0
    assert invoke("deploy", "--compose", "a", "--app", "b").exit_code != 0


def test_post_requires_yes_guard(home, stub):
    result = invoke("api", "POST", "compose.deploy", "composeId=c1")
    assert result.exit_code == 2
    assert "would POST compose.deploy" in result.output
    assert "--yes" in result.output
    assert stub.requests == []


def test_post_with_yes_sends_request(home, stub):
    result = invoke("api", "POST", "compose.deploy", "composeId=c1", "--yes")
    assert result.exit_code == 0, result.output
    assert stub.requests[0][0] == "POST"
    assert stub.requests[0][3] == {"composeId": "c1"}


def test_dotted_instance_credentials_fallback(home, stub):
    result = CliRunner().invoke(
        cli, ["dokploy", "api", "GET", "project.all", "--instance", "nested", "--fields", "0.name"]
    )
    assert result.exit_code == 0, result.output
    assert '0.name: "alpha"' in result.output


def test_env_var_override_for_default_and_named_instance(home, stub, monkeypatch):
    def fail_cred(path):
        raise CredentialError(f"should not read {path}")

    monkeypatch.setattr(dokploy, "get_value", fail_cred)
    monkeypatch.setenv("DOKPLOY_URL", stub.url)
    monkeypatch.setenv("DOKPLOY_API_KEY", API_KEY)
    default_res = CliRunner().invoke(cli, ["dokploy", "api", "GET", "project.all", "--fields", "0.name"])
    assert default_res.exit_code == 0, default_res.output
    assert '0.name: "alpha"' in default_res.output

    monkeypatch.setenv("REMOTE_DOKPLOY_BASE", stub.url + "/api/")
    monkeypatch.setenv("REMOTE_DOKPLOY_API_KEY", API_KEY)
    named_res = CliRunner().invoke(
        cli, ["dokploy", "api", "GET", "project.all", "--instance", "remote", "--fields", "0.name"]
    )
    assert named_res.exit_code == 0, named_res.output
    assert '0.name: "alpha"' in named_res.output


def test_explicit_key_flags_bypass_env_override(home, stub, monkeypatch):
    monkeypatch.setenv("DOKPLOY_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("DOKPLOY_API_KEY", "wrong-key")
    result = CliRunner().invoke(
        cli,
        [
            "dokploy",
            "api",
            "GET",
            "project.all",
            "--url-key",
            "dokploy_lab_url",
            "--key-key",
            "dokploy_lab_api_key",
            "--fields",
            "0.name",
        ],
    )
    assert result.exit_code == 0, result.output
    assert stub.requests[0][2] == API_KEY
