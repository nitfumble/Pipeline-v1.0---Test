"""slskd plumbing that broke on 30 Nov 2026:
- the web app checked slskd at 127.0.0.1 from inside WSL (NAT mode: that is WSL's own
  loopback, never Windows), so a running slskd looked 'not running';
- slskd.yml wrote the Soulseek login unquoted (a '#'/': ' in a password breaks YAML).
Run with the pipeline venv (has PyYAML):  python tests/test_slskd_launch.py"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import dj_paths  # noqa: E402


def _app_func(name):
    """Pull one small pure function out of app.py without importing the web app."""
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            ns = {}
            exec(compile(ast.Module([node], []), "app.py", "exec"), ns)
            return ns[name]
    raise AssertionError(f"{name} not found in app.py")


def test_yaml_quoting_roundtrips():
    import yaml
    yq = _app_func("_yaml_str")
    for s in ["plain", "p#ss word", "a: b", "*star", "it's", "&amp", "!bang", "'quoted'",
              "100", "true", "", "C:\\Users\\x\\slskd\\incomplete", "E:\\Pipeline v1.0 - Test\\source"]:
        doc = yaml.safe_load(f"soulseek:\n  password: {yq(s)}\n")
        assert doc["soulseek"]["password"] == s, (s, doc)


def test_powershell_quoting():
    q = _app_func("_ps_str")
    assert q("E:\\Pipeline v1.0 - Test\\slskd\\slskd.exe") == "'E:\\Pipeline v1.0 - Test\\slskd\\slskd.exe'"
    assert q("O'Brien") == "'O''Brien'"


def test_windows_service_urls(monkeypatch=None):
    orig = dj_paths.wsl_host_ip
    try:
        dj_paths.wsl_host_ip = lambda: "172.30.160.1"
        assert dj_paths.windows_service_urls("http://127.0.0.1:5030") == \
            ["http://127.0.0.1:5030", "http://172.30.160.1:5030"]
        assert dj_paths.windows_service_urls("http://localhost:5030/") == \
            ["http://localhost:5030/", "http://172.30.160.1:5030/"]
        # not a loopback URL -> left alone
        assert dj_paths.windows_service_urls("http://192.168.1.5:5030") == ["http://192.168.1.5:5030"]
        assert dj_paths.windows_service_urls("http://localhost.example:5030") == ["http://localhost.example:5030"]
        dj_paths.wsl_host_ip = lambda: ""            # not in WSL
        assert dj_paths.windows_service_urls("http://127.0.0.1:5030") == ["http://127.0.0.1:5030"]
    finally:
        dj_paths.wsl_host_ip = orig


def test_reachable_service_url_picks_answering_candidate():
    import http.server, threading
    srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)  # answers 501
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    orig = dj_paths.windows_service_urls
    try:
        dead = "http://127.0.0.1:1"                  # nothing listens on port 1
        live = f"http://127.0.0.1:{port}"
        dj_paths.windows_service_urls = lambda u: [dead, live]
        assert dj_paths.reachable_service_url("x", "/api/v0/application", timeout=1) == live
        dj_paths.windows_service_urls = lambda u: [dead]
        assert dj_paths.reachable_service_url("x", "/", timeout=1) is None
    finally:
        dj_paths.windows_service_urls = orig
        srv.shutdown()


if __name__ == "__main__":
    n = 0
    for k, v in list(globals().items()):
        if k.startswith("test_") and callable(v):
            v(); n += 1; print("ok", k)
    print(f"{n} passed")
