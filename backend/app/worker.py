"""The AI reader: runs on the computer that has Ollama (the laptop) and reads the jobs of a hosted InfraSight server.

    python -m app.worker            (settings from .env: INFRASIGHT_SERVER, WORKER_KEY, optional WORKER_NAME)

It only connects out (HTTPS), so it works behind home and campus routers. Every few seconds it tells the server it is
online, takes the oldest queued job, downloads the file, reads it here (OCR, the local Qwen models, activity
matching with the local embedding model) and sends the reading back. The server does everything else. If the laptop
sleeps or closes in the middle of a job, the server puts the job back in the queue after WORKER_STALE_S.
Nothing is read from or written to a database here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import signal
import time
from typing import Any

import httpx

from app import pipeline, qwen_service
from app.documents import UnsupportedDocument

log = logging.getLogger("infrasight.worker")
VERSION = "0.8.0"
POLL_S = float(os.getenv("WORKER_POLL_S", "8"))
HEARTBEAT_S = 30


def _trust_windows_certificates() -> None:
    """Use the operating system's certificate store (e.g. a campus network's own certificate) instead of Python's
    bundled list. Certificates are still checked."""
    try:
        import truststore

        truststore.inject_into_ssl()
    except ImportError:
        pass


class Server:
    def __init__(self, url: str, key: str, name: str):
        self.client = httpx.AsyncClient(base_url=url.rstrip("/") + "/api", timeout=httpx.Timeout(120, connect=30),
                                        headers={"X-Worker-Key": key, "X-Worker-Name": name, "User-Agent": f"InfraSight-worker/{VERSION}"})

    async def call(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        if response.status_code == 401:
            raise SystemExit("The server refused the worker key: check WORKER_KEY in .env (it must match the server's).")
        return response


async def heartbeat(server: Server) -> dict[str, Any]:
    status = await qwen_service.status()
    response = await server.call("POST", "/worker/heartbeat", json={"ai": status, "version": VERSION})
    response.raise_for_status()
    return response.json()


async def process(server: Server, claim: dict[str, Any]) -> None:
    info, activities = claim["job"], claim["activities"]
    job_id = info["id"]
    log.info("job %s (%s): %s", job_id, info["purpose"], info["filename"])
    last = {"stage": "", "sent": 0.0}

    async def send_stage(stage: str, method: str | None = None) -> str:
        response = await server.call("POST", f"/worker/jobs/{job_id}/stage", json={"stage": stage, "method": method})
        return response.json().get("status", "running") if response.status_code == 200 else "running"

    loop = asyncio.get_running_loop()

    def on_stage(stage: str, method: str) -> None:   # called from the reading code; never blocks it
        if stage != last["stage"]:
            last.update(stage=stage, sent=time.monotonic())
            loop.create_task(send_stage(stage, method))

    async def keep_alive() -> None:   # a single model call can take many minutes: keep telling the server
        while True:
            await asyncio.sleep(60)
            await send_stage(last["stage"] or "Reading")

    alive = asyncio.create_task(keep_alive())
    try:
        response = await server.call("GET", f"/worker/jobs/{job_id}/file")
        response.raise_for_status()
        data = response.content
        if info["purpose"] == "dpr":
            reading = await pipeline.read_dpr(info, data, on_stage)
        elif info["purpose"] == "plan":
            reading = await pipeline.read_plan(info, data, on_stage, activities=activities)
        else:
            reading = await pipeline.read_report(info, data, on_stage, activities=activities)
        body = json.dumps({"reading": reading}, default=str)   # dates and the like as text, as the server stores them
        result = await server.call("POST", f"/worker/jobs/{job_id}/result", content=body,
                                   headers={"Content-Type": "application/json"})
        if result.status_code == 409:
            log.warning("job %s: %s", job_id, result.json().get("detail"))
        else:
            result.raise_for_status()
            log.info("job %s finished: %s", job_id, result.json().get("status"))
    except pipeline.READ_ERRORS as exc:
        log.warning("job %s failed: %s", job_id, exc)
        await server.call("POST", f"/worker/jobs/{job_id}/fail", json={"error": str(exc)})
    except httpx.HTTPError:
        raise   # the server is unreachable: the job is requeued there after WORKER_STALE_S
    except Exception as exc:   # pragma: no cover - a bug in reading one file must not stop the reader
        log.exception("job %s crashed", job_id)
        await server.call("POST", f"/worker/jobs/{job_id}/fail", json={"error": f"Unexpected error on the AI reader: {exc}"})
    finally:
        alive.cancel()


async def run(url: str, key: str, name: str, once: bool = False, server: Server | None = None) -> None:
    server = server or Server(url, key, name)
    next_beat = 0.0
    log.info("AI reader '%s' working for %s", name, url)
    while True:
        try:
            if time.monotonic() >= next_beat:
                info = await heartbeat(server)
                next_beat = time.monotonic() + HEARTBEAT_S
                if info.get("queued"):
                    log.info("%s job(s) waiting", info["queued"])
            response = await server.call("POST", "/worker/claim")
            if response.status_code == 200:
                await process(server, response.json())
                next_beat = 0.0
                continue   # look for the next job straight away
            response.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("server not reachable (%s); trying again", exc.__class__.__name__)
        except UnsupportedDocument as exc:   # pragma: no cover
            log.warning("%s", exc)
        if once:
            return
        await asyncio.sleep(POLL_S)


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    _trust_windows_certificates()
    url, key = os.getenv("INFRASIGHT_SERVER"), os.getenv("WORKER_KEY")
    if not url or not key:
        raise SystemExit("Set INFRASIGHT_SERVER (e.g. https://infrasight.onrender.com) and WORKER_KEY in .env first.")
    name = os.getenv("WORKER_NAME") or platform.node() or "AI reader"
    signal.signal(signal.SIGINT, lambda *_: os._exit(0))
    asyncio.run(run(url, key, name))


if __name__ == "__main__":
    main()
