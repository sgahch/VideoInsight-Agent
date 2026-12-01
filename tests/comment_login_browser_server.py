"""Isolated local UI fixture: synthetic login and real service DB APIs, no external requests."""
from pathlib import Path
import os
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = ROOT / "output" / "comment-login-browser" / uuid4().hex
os.environ.update(PYTHON_DOTENV_DISABLED="1", VIDEOINSIGHT_AUTH_PASSWORD_HASH="", VIDEOINSIGHT_AUTH_TOKEN="",
                  VIDEOINSIGHT_DB_PATH=str(DATA/"main.db"), COMMENT_CRAWLER_STATE=str(DATA/"service"),
                  COMMENT_CRAWLER_TOKEN="synthetic-service-token", COMMENT_CRAWLER_URL="http://fixture.invalid")

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from app import comments_api
from app.comment_login import login_manager
from app.comment_login_api import router as login_router, bilibili_router
from crawler_service import api as service
from crawler_service.credentials import CredentialStore

class SyntheticBrowser:
    def open(self, cancelled): self.ready = time.monotonic()+2
    def cookies(self):
        return [{"name": "sessionid", "value": "synthetic-browser-only", "domain": ".douyin.com", "expires": time.time()+300}] if time.monotonic() >= self.ready else []
    def close(self): pass

login_manager.browser_factory = SyntheticBrowser
state = {"offline": False}
client = TestClient(service.app, headers={"Authorization": "Bearer synthetic-service-token"})
def upstream(method, path, **kwargs):
    if state["offline"] and method == "PUT": raise HTTPException(503, "Synthetic offline")
    response = client.request(method, path, **{key: value for key, value in kwargs.items() if key in {"json", "params"}})
    if not response.is_success: raise HTTPException(response.status_code, "Fixture request failed")
    return response.json()
comments_api.service_request = upstream
app = FastAPI()
app.include_router(comments_api.router)
app.include_router(login_router)
app.include_router(bilibili_router)
app.mount("/static", StaticFiles(directory=ROOT/"web"))

@app.post("/fixture/expire")
def expire():
    CredentialStore(service.STATE/"comments.db").expire("", "dy")
    return {"expired": True}

@app.post("/fixture/offline/{value}")
def offline(value: int):
    state["offline"] = bool(value)
    return state

@app.get("/fixture/facts")
def facts():
    return {"main": CredentialStore(DATA/"main.db").public("local", "dy"),
            "service": CredentialStore(service.STATE/"comments.db").public("", "dy"),
            "plaintext_files": len(list(DATA.rglob("*.txt")))}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8024)
