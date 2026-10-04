"""Capture a live OpenCode turn (SSE + message dumps) from a local-tier worker.

Run on devhost with PYTHONPATH=~/agent-fleet/controller and the messenger venv.
usage: capture.py <workspace> <outdir> <context_tokens> <output_tokens> <prompt-file> [max_seconds]
"""
import asyncio, json, os, secrets, sys, time
from pathlib import Path

from fleet.opencode_config import local_model_config
from fleet.opencode_docker import start_opencode_worker
from fleet.opencode_identifier import OpenCodeIdentifier

MODEL = "nemotron-lightning:128k"
# CAPTURE_BASE_URL points a capture at another proxy (e.g. one that injects a provider error).
BASE = os.environ.get("CAPTURE_BASE_URL", "http://172.17.0.1:8787/v1")


async def main():
    workspace, outdir, ctx, out, prompt_file = sys.argv[1:6]
    max_seconds = float(sys.argv[6]) if len(sys.argv) > 6 else 900
    outdir = Path(outdir); outdir.mkdir(parents=True, exist_ok=True)
    prompt = Path(prompt_file).read_text()
    content = local_model_config(MODEL, BASE, context_tokens=int(ctx), output_tokens=int(out),
                                 api_key="headroom-local")
    name = "fleet-worker-" + secrets.token_hex(6)
    print("container", name, flush=True)
    (outdir / "container").write_text(name)
    worker = await start_opencode_worker(workspace, content, name=name, health_timeout=60)
    client = worker.client()
    sse = open(outdir / "sse.jsonl", "w")
    try:
        session = await client.create_session()
        stream = client.events(inactivity_timeout=300)
        first = await anext(stream)
        sse.write(json.dumps({"t": time.time(), "event": first}) + "\n")
        user_id = OpenCodeIdentifier.ascending("message")
        started_ms = int(time.time() * 1000)
        await client.post_prompt(session, {"messageID": user_id, "parts": [{"type": "text", "text": prompt}],
                                           "model": {"providerID": "fleet", "modelID": MODEL}})
        meta = {"session": session, "prompt_user_id": user_id, "prompt_started_epoch_ms": started_ms,
                "model": MODEL, "context": int(ctx), "output": int(out)}
        (outdir / "meta.json").write_text(json.dumps(meta, indent=1))
        deadline = time.monotonic() + max_seconds
        saw_assistant = False
        try:
            async with asyncio.timeout(max_seconds):
                async for event in stream:
                    sse.write(json.dumps({"t": time.time(), "event": event}) + "\n"); sse.flush()
                    props = event.get("properties") or {}
                    info = props.get("info") or {}
                    if event.get("type") == "message.updated" and info.get("role") == "assistant" \
                            and info.get("sessionID") == session:
                        saw_assistant = True
                    idle = event.get("type") == "session.idle" or (
                        event.get("type") == "session.status" and (props.get("status") or {}).get("type") == "idle")
                    if idle and props.get("sessionID") == session and saw_assistant:
                        print("parent idle", flush=True)
                        break
        except TimeoutError:
            print("timeout; aborting", flush=True)
            await client.abort(session)
        await stream.aclose()
        http = client._http if hasattr(client, "_http") else None
        messages = await client.messages(session)
        (outdir / "messages.json").write_text(json.dumps(messages, indent=1))
        import httpx
        async with httpx.AsyncClient(auth=httpx.BasicAuth("opencode", worker.password), timeout=15) as h:
            children = (await h.get(f"{worker.endpoint}/session/{session}/children")).json()
            (outdir / "children.json").write_text(json.dumps(children, indent=1))
            for child in children or []:
                cid = child["id"]
                msgs = (await h.get(f"{worker.endpoint}/session/{cid}/message")).json()
                (outdir / f"child-{cid}-messages.json").write_text(json.dumps(msgs, indent=1))
        print("done", len(messages), "messages", len(children or []), "children", flush=True)
    finally:
        sse.close()
        await client.aclose()
        await worker.stop()
        print("stopped", name, flush=True)


asyncio.run(main())
