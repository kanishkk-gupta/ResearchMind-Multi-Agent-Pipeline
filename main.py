import asyncio
import contextlib
import json
import logging
import queue
import sys
import threading

from fastapi import FastAPI
from fastapi.responses import StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from httpx import HTTPStatusError
from pydantic import BaseModel

from pipeline import run_research_pipeline

app = FastAPI()
logger = logging.getLogger(__name__)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve the UI folder statically
app.mount("/ui", StaticFiles(directory="ui", html=True), name="ui")

@app.get("/")
async def root():
    return RedirectResponse(url="/ui")

class TopicRequest(BaseModel):
    topic: str

class StreamCapture:
    def __init__(self, q: queue.Queue):
        self.q = q
        # Keep original stdout so it still prints to terminal!
        self.original_stdout = sys.__stdout__
        
    def write(self, data):
        if data:
            self.q.put(("stdout", data))
            self.original_stdout.write(data)
            self.original_stdout.flush()
            
    def flush(self):
        self.original_stdout.flush()

@app.post("/api/research")
async def research_endpoint(req: TopicRequest):
    q = queue.Queue()
    
    def run_pipeline():
        capture = StreamCapture(q)
        try:
            # Redirect stdout to capture everything printed by pipeline.py
            with contextlib.redirect_stdout(capture):
                result = run_research_pipeline(req.topic)
                q.put(("result", result))
        except HTTPStatusError as error:
            response = error.response
            ray_id = response.headers.get("cf-ray")
            logger.error(
                "Research upstream request to %s failed with HTTP %s (Cloudflare Ray ID: %s)",
                error.request.url.host,
                response.status_code,
                ray_id or "unavailable",
            )
            if (
                error.request.url.host == "api.mistral.ai"
                and response.status_code == 403
                and "text/html" in response.headers.get("content-type", "").lower()
                and (ray_id or "cloudflare" in response.text.lower())
            ):
                message = (
                    "Mistral's security service blocked the server's request. "
                    "Please contact the site operator."
                )
            else:
                message = (
                    "A research provider returned an error. "
                    "Please contact the site operator if it persists."
                )
            q.put(("error", message))
        except Exception:
            logger.exception("Research pipeline failed")
            q.put(("error", "The research pipeline failed. Please try again."))
        finally:
            q.put(("done", None))
            
    thread = threading.Thread(target=run_pipeline)
    thread.start()
    
    async def event_generator():
        while True:
            try:
                # wait for items from the queue
                item_type, data = await asyncio.to_thread(q.get, timeout=1.0)
                if item_type == "done":
                    break
                elif item_type == "stdout":
                    yield f"event: stdout\ndata: {json.dumps(data)}\n\n"
                elif item_type == "result":
                    # Make sure the result dictionary is sent correctly
                    yield f"event: result\ndata: {json.dumps(data)}\n\n"
                elif item_type == "error":
                    yield f"event: error\ndata: {json.dumps(data)}\n\n"
            except queue.Empty:
                # Send a keep-alive comment to prevent connection timeout
                yield ": keep-alive\n\n"
            
    return StreamingResponse(event_generator(), media_type="text/event-stream")
