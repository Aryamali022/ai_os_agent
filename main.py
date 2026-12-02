import os
import sys
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from agent import AIOsAgent

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CODE_WORKSPACE = BASE_DIR / "code_workspace"
# Pre-built browser extension archive served on the Browser Agent page.
EXTENSION_ZIP = BASE_DIR / "downloads" / "dist.zip"

# Load environment variables
load_dotenv()

if not os.environ.get("NVIDIA_API_KEY"):
    print("[ERROR] NVIDIA_API_KEY not found in environment variables.")
    print("Please create a .env file and add your NVIDIA_API_KEY.")
    sys.exit(1)

app = FastAPI(
    title="AI OS Agent API",
    description="An API to interface with the AI OS Agent using Nvidia Nemotron 3.5 Lightning model.",
    version="1.0.0"
)

# Allow frontend on any port (e.g. Live Server) to call the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize agent once at startup
agent = AIOsAgent()


@app.middleware("http")
async def no_cache_local_assets(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response

# --- Pydantic Models ---

class ChatRequest(BaseModel):
    message: str

class MemoryMessage(BaseModel):
    role: str
    content: str

class TaskResult(BaseModel):
    action: str
    parameters: str
    action_result: str

class ChatResponse(BaseModel):
    thought: str
    tasks: List[TaskResult]
    response: str

class MemoryResponse(BaseModel):
    messages: List[MemoryMessage]

class CodeActionRequest(BaseModel):
    code: str
    language: str = "text"
    filename: Optional[str] = None

class CodeActionResponse(BaseModel):
    ok: bool
    message: str
    path: Optional[str] = None
    output: Optional[str] = None

# --- API Routes (defined BEFORE static mount) ---

@app.get("/download/browser-agent")
def download_browser_agent():
    """Serve the pre-built browser extension archive (dist.zip)."""
    if not EXTENSION_ZIP.exists():
        raise HTTPException(status_code=404, detail="Browser agent file not found.")

    return FileResponse(
        str(EXTENSION_ZIP),
        media_type="application/zip",
        filename="dist.zip",
    )

@app.post("/chat", response_model=ChatResponse)
def chat_endpoint(request: ChatRequest):
    """
    Send a message to the AI OS Agent and get a response.
    Supports multiple tasks in a single message.
    Defined synchronously (def instead of async def) so FastAPI runs it in a background thread automatically.
    """
    try:
        result = agent.chat(request.message)
        return ChatResponse(**result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/code/save", response_model=CodeActionResponse)
def save_code_endpoint(request: CodeActionRequest):
    path = save_code_file(request)
    return CodeActionResponse(ok=True, message=f"Saved to {path}", path=str(path))

@app.post("/code/run", response_model=CodeActionResponse)
def run_code_endpoint(request: CodeActionRequest):
    path = save_code_file(request)
    command = command_for_language(request.language, path)

    if not command:
        return CodeActionResponse(
            ok=False,
            message=f"Running {request.language or 'this language'} is not supported yet. The code was saved.",
            path=str(path),
        )

    try:
        completed = subprocess.run(
            command,
            cwd=str(CODE_WORKSPACE),
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        return CodeActionResponse(
            ok=completed.returncode == 0,
            message="Run finished." if completed.returncode == 0 else f"Run failed with exit code {completed.returncode}.",
            path=str(path),
            output=output.strip() or "(no output)",
        )
    except subprocess.TimeoutExpired:
        return CodeActionResponse(ok=False, message="Run timed out after 10 seconds.", path=str(path))
    except Exception as e:
        return CodeActionResponse(ok=False, message=f"Could not run code: {e}", path=str(path))

@app.post("/code/open-vscode", response_model=CodeActionResponse)
def open_code_in_vscode_endpoint(request: CodeActionRequest):
    path = save_code_file(request)
    code_command = shutil.which("code") or shutil.which("code.cmd")

    if not code_command:
        return CodeActionResponse(
            ok=False,
            message="VS Code command 'code' was not found in PATH. The code was saved.",
            path=str(path),
        )

    try:
        subprocess.Popen([code_command, str(path)], cwd=str(CODE_WORKSPACE))
        return CodeActionResponse(ok=True, message="Opened in VS Code.", path=str(path))
    except Exception as e:
        return CodeActionResponse(ok=False, message=f"Could not open VS Code: {e}", path=str(path))

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "agent": "online"}

@app.post("/memory/clear")
def clear_memory_endpoint():
    agent.clear_memory()
    return {"status": "ok", "message": "Conversation memory cleared."}

@app.get("/memory", response_model=MemoryResponse)
def get_memory_endpoint():
    return {"messages": agent.get_memory()}


def save_code_file(request: CodeActionRequest) -> Path:
    CODE_WORKSPACE.mkdir(exist_ok=True)
    language = normalize_language(request.language)
    filename = safe_filename(request.filename, language)
    path = (CODE_WORKSPACE / filename).resolve()

    if CODE_WORKSPACE.resolve() not in path.parents and path != CODE_WORKSPACE.resolve():
        raise HTTPException(status_code=400, detail="Invalid file path.")

    path.write_text(request.code, encoding="utf-8")
    return path


def safe_filename(filename: Optional[str], language: str) -> str:
    extension = extension_for_language(language)
    if not filename or not filename.strip():
        return f"snippet{extension}"

    clean = Path(filename.strip()).name
    clean = "".join(char for char in clean if char.isalnum() or char in ("-", "_", "."))
    if not clean:
        clean = f"snippet{extension}"

    if "." not in clean and extension:
        clean += extension

    return clean


def normalize_language(language: str) -> str:
    return (language or "text").strip().lower()


def extension_for_language(language: str) -> str:
    extensions = {
        "python": ".py",
        "py": ".py",
        "javascript": ".js",
        "js": ".js",
        "html": ".html",
        "css": ".css",
        "powershell": ".ps1",
        "ps1": ".ps1",
        "text": ".txt",
        "code": ".txt",
    }
    return extensions.get(normalize_language(language), ".txt")


def command_for_language(language: str, path: Path) -> Optional[List[str]]:
    language = normalize_language(language)
    if language in ("python", "py"):
        return [sys.executable, str(path)]
    if language in ("javascript", "js") and shutil.which("node"):
        return ["node", str(path)]
    if language in ("powershell", "ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
    return None


@app.get("/")
async def serve_frontend():
    """Serve the frontend chat interface."""
    return FileResponse(str(STATIC_DIR / "index.html"))

@app.get("/browser-agent")
async def serve_browser_agent():
    """Serve the Browser Agent setup / guide page."""
    return FileResponse(str(STATIC_DIR / "browser-agent.html"))

# Mount static files at /static for CSS, JS, images etc.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=5000, reload=True)
