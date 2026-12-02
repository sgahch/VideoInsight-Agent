import os

import pytest


@pytest.mark.parametrize("tls", [False, True])
def test_local_startup_uses_port_8000_for_the_configured_protocol(monkeypatch, tls):
    from app import serve_local

    monkeypatch.setattr(serve_local, "load_dotenv", lambda: None)
    monkeypatch.delenv("VIDEOINSIGHT_LOCAL_HTTPS_ORIGIN", raising=False)
    files = {"ssl_certfile": "local-cert.pem", "ssl_keyfile": "local-key.pem"} if tls else {}
    for name, option in [("CERTFILE", "ssl_certfile"), ("KEYFILE", "ssl_keyfile")]:
        setting = "VIDEOINSIGHT_LOCAL_TLS_" + name
        if tls:
            monkeypatch.setenv(setting, files[option])
        else:
            monkeypatch.delenv(setting, raising=False)
    monkeypatch.setattr(serve_local.ssl.SSLContext, "load_cert_chain", lambda *_: None)
    calls = []
    monkeypatch.setattr(serve_local.uvicorn, "run", lambda module, **kw: calls.append((module, kw)))
    servers = []

    class LocalServer:
        def __init__(self, config, context):
            self.config = config
            self.context = context

        def run(self):
            servers.append(self)

    monkeypatch.setattr(serve_local, "LocalWorkspaceServer", LocalServer, raising=False)

    serve_local.main(["--check"])
    assert not calls and not servers
    serve_local.main([])
    if tls:
        assert not calls and len(servers) == 1
        assert (servers[0].config.host, servers[0].config.port) == ("127.0.0.1", 8000)
        assert servers[0].config.proxy_headers is False
        assert os.environ["VIDEOINSIGHT_LOCAL_HTTPS_ORIGIN"] == "https://localhost:8000"
    else:
        assert calls == [("app.main:app", {"host": "127.0.0.1", "port": 8000})] and not servers
