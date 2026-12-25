import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TMS_RPM", "100000")
os.environ.setdefault("MOCK_FAIL_RATE", "0.0")
os.environ.setdefault("MOCK_LOSE_RATE", "0.0")
os.environ.setdefault("MOCK_RPM", "600")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="session")
def tms_server():
    import uvicorn
    from mock_tms import server

    port = _free_port()
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", server
    srv.should_exit = True


@pytest.fixture()
def env(tms_server, tmp_path, monkeypatch):
    import httpx
    from app import config
    from app.agent import Agent
    from app.store import Store
    from app.tms import TMS

    base, server = tms_server
    key = httpx.post(base + "/v1/sandbox/tenants", json={"name": "t"}).json()["api_key"]
    server.FAIL_RATE = 0.0
    server.LOSE_RATE = 0.0
    server.RPM = 600
    monkeypatch.setattr(config, "TMS_BASE_URL", base)
    store = Store(str(tmp_path / "t.db"))
    agent = Agent(store, llm=_NoLLM(), tms_factory=lambda k: TMS(api_key=k, base_url=base, sleep=lambda s: None))

    def new_ndr(reason, lang="en", name="Test Person", remark=None):
        r = httpx.post(base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"},
                       json={"reason_code": reason, "language": lang, "customer_name": name, "courier_remark": remark}).json()
        for n in server.tenants[key]["ndrs"]:
            if n["awb"] == r["awb"]:
                n["brand"] = "boAt"      # keep brand rules out of the way unless a test sets one
        return r["awb"]

    class E:
        pass

    e = E()
    e.base, e.key, e.server, e.store, e.agent, e.new_ndr = base, key, server, store, agent, new_ndr
    e.ship = lambda awb: server.tenants[key]["ship"][awb]
    return e


class _NoLLM:
    enabled = False

    def interpret(self, *a, **k):
        return None