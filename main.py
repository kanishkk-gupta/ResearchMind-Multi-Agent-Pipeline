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
from groq import APIConnectionError, APIStatusError
from pydantic import BaseModel

from agents import GroqConfigurationError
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
        except GroqConfigurationError as error:
            logger.error("%s", error)
            q.put(("error", str(error)))
        except APIStatusError as error:
            logger.error(
                "Groq request failed with HTTP %s (request ID: %s)",
                error.status_code,
                error.response.headers.get("x-request-id", "unavailable"),
            )
            if error.status_code in (401, 403):
                message = "Groq denied the request. Check the API key and model access."
            elif error.status_code == 429:
                message = "Groq's rate limit was reached. Please try again later."
            else:
                message = "Groq returned an error. Please contact the site operator if it persists."
            q.put(("error", message))
        except APIConnectionError:
            logger.error("Could not reach the Groq API")
            q.put(("error", "Could not reach Groq. Please try again."))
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
