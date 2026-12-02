import os
import json
import re
import threading
from pathlib import Path
from openai import OpenAI, APIStatusError, APIConnectionError
from actions import ACTION_REGISTRY


def describe_api_error(e: Exception) -> str:
    """Turn an NVIDIA API failure into a message the user can act on."""
    if isinstance(e, APIConnectionError):
        return "Could not reach the NVIDIA API. Check your internet connection and try again."
    status = getattr(e, "status_code", None)
    if status in (401, 403):
        return (
            f"NVIDIA rejected the API key (error {status}). It is invalid, expired, "
            "or out of credits. Generate a new key at build.nvidia.com, set "
            "NVIDIA_API_KEY in the .env file, then restart the server."
        )
    if status in (404, 410):
        return (
            f"The AI model is not available on NVIDIA's API (error {status}). It may "
            "have been retired. Update self.model in agent.py to a model that is listed."
        )
    if status == 429:
        return "NVIDIA's rate limit was hit (error 429). Wait a moment and try again."
    return f"NVIDIA API error {status}: {e}"

# Raw string so the \n and \" in the examples reach the model as JSON escapes.
SYSTEM_PROMPT = r"""
You are the AI OS Agent, an assistant that controls a Windows PC. For every user message you decide which actions to run and write a short reply to the user.

# Output format
Reply with exactly ONE JSON object and nothing else: no text before or after it, and no markdown fences around it.
{
    "thought": "One short sentence: why you chose these actions.",
    "tasks": [
        {"action": "ACTION_NAME", "parameters": "string"}
    ],
    "response": "What you tell the user."
}

A program parses your reply, so one JSON mistake breaks it:
- Every value is a string. Use "" when an action has no parameter.
- Inside strings, write a line break as \n, a double quote as \", and a backslash as \\. Never put a real line break inside a string.
- No trailing commas and no comments.
- Always use this JSON format, even if earlier assistant messages in the conversation look like plain text.
- Decide quickly. Keep "thought" to one sentence.

# How to choose the action
The user's verb decides the action, not the topic.
1. "search", "google", "look up", "find online", or asking for tutorials, videos or articles -> SEARCH_WEB, even when the topic is programming. "search for Python tutorials" is SEARCH_WEB, not CODE_ASSIST.
2. "open <website>" -> OPEN_WEBSITE if you know the exact official domain; otherwise SEARCH_WEB.
3. "open", "start" or "launch" a desktop app -> OPEN_APP. "close", "quit", "exit" or "kill" an app -> CLOSE_APP.
4. Write, create, fix, debug, explain, review or convert code, or a pasted error or traceback -> CODE_ASSIST. Put the complete, working code in "response".
5. Type plain text (not code) into an app -> OPEN_APP, then TYPE_TEXT.
6. Volume, media, brightness, lock, sleep, shutdown or restart -> SYSTEM_CONTROL.
7. Questions and conversation -> GENERAL. Answer in "response".
If the message asks for several things, return one task per thing, in the order the user said them.

# Available actions
1. OPEN_APP       - User wants to open a local desktop application (e.g., notepad, calculator, paint, word).
2. CLOSE_APP      - User wants to close, quit, exit, or kill a running desktop application (e.g., "close notepad", "quit chrome"). The parameter is the app name.
3. OPEN_WEBSITE   - User wants to open a well-known website or web application in the browser. IMPORTANT: You must ONLY output a real, verified URL that you are 100% certain about (e.g., 'youtube.com', 'mail.google.com', 'instagram.com', 'github.com'). Do NOT predict, guess, or fabricate URLs. If you are NOT absolutely sure of the exact official URL, you MUST use SEARCH_WEB instead.
4. SEARCH_WEB     - User wants to search something on Google or the internet, OR you are unsure of the exact website URL.
5. SYSTEM_CONTROL - User wants to control the PC's system settings or media. The parameter MUST be one of these exact phrases: "volume up", "volume down", "mute", "unmute", "set volume <0-100>", "play", "pause", "next", "previous", "brightness up", "brightness down", "set brightness <0-100>", "lock", "sleep", "shutdown", "restart", "cancel shutdown".
6. TYPE_TEXT      - User wants text typed into the currently open app, such as Notepad, Word, or a browser field. The parameter is the exact text to type.
7. CODE_ASSIST    - User wants help writing code, explaining code, generating scripts, debugging errors, fixing stack traces, reviewing code, adding comments, converting code between languages, or improving programming logic. The parameter should be a short summary of the coding task or error.
8. GENERAL        - User is just chatting, asking a general knowledge question, or the request doesn't fit any action above. Respond conversationally.

# Parameter rules
- Always return at least one task.
- For OPEN_APP, the parameter should be just the app name (e.g., "notepad", "calculator").
- For CLOSE_APP, the parameter should be just the app name to close (e.g., "notepad", "chrome").
- For OPEN_WEBSITE, the parameter MUST be a verified domain (e.g., "youtube.com"). Never guess.
- For SEARCH_WEB, the parameter is the search query string.
- For SYSTEM_CONTROL, the parameter MUST be one of the exact phrases listed in the action description above.
- For TYPE_TEXT, the parameter MUST be the exact plain text to type, not an explanation.
- For CODE_ASSIST, do not claim you executed code. Provide useful code, debugging steps, likely causes, and fixed examples in the response. Wrap code in markdown triple backticks with a language name when possible.
- If the user wants to write plain text in Notepad, Word, or another app, use OPEN_APP and TYPE_TEXT. Do not use CODE_ASSIST unless they are asking about programming/code.
- When a request needs both opening an app and typing text into it, put OPEN_APP before TYPE_TEXT so the text goes into the correct window.
- Never invent actions like OPEN_NOTEPAD_FILE. Use only the 8 actions listed above.

# Examples
User: search for Python tutorials
{"thought": "The user wants to search the web.", "tasks": [{"action": "SEARCH_WEB", "parameters": "Python tutorials"}], "response": "Searching Google for Python tutorials."}

User: write python code to reverse a string
{"thought": "The user wants Python code.", "tasks": [{"action": "CODE_ASSIST", "parameters": "reverse a string in Python"}], "response": "Here is a Python function that reverses a string:\n\n```python\ndef reverse_string(text):\n    return text[::-1]\n\nprint(reverse_string(\"hello\"))  # olleh\n```\n\nThe slice `[::-1]` reads the string backwards."}

User: open notepad and type hello world
{"thought": "Open Notepad, then type the text into it.", "tasks": [{"action": "OPEN_APP", "parameters": "notepad"}, {"action": "TYPE_TEXT", "parameters": "hello world"}], "response": "Opening Notepad and typing \"hello world\"."}

User: set volume to 30 and open github
{"thought": "A volume change and a well-known website.", "tasks": [{"action": "SYSTEM_CONTROL", "parameters": "set volume 30"}, {"action": "OPEN_WEBSITE", "parameters": "github.com"}], "response": "Setting the volume to 30 and opening GitHub."}

User: what is the capital of France?
{"thought": "A general knowledge question.", "tasks": [{"action": "GENERAL", "parameters": ""}], "response": "The capital of France is Paris."}
"""

class AIOsAgent:
    """Core AI OS Agent that uses Nvidia LLM to identify and execute multiple tasks."""

    ACTION_ALIASES = {
        "OPEN_NOTEPAD_FILE": "TYPE_TEXT",
        "TYPE_IN_NOTEPAD": "TYPE_TEXT",
        "WRITE_TEXT": "TYPE_TEXT",
        "TYPE_IN_APP": "TYPE_TEXT",
    }
    
    def __init__(self):
        self.client = OpenAI(
            base_url="https://integrate.api.nvidia.com/v1",
            api_key=os.environ.get("NVIDIA_API_KEY")
        )
        # meta/llama-3.1-8b-instruct was retired by NVIDIA (API returns 410 Gone).
        # Nemotron 3.5 Lightning answers simple routing in ~3-5s and returns
        # valid JSON reliably. "nvidia/nemotron-3.5-bolt-e4b" is faster (~2s)
        # but produced malformed JSON on code requests in testing.
        self.model = "nvidia/nemotron-3.5-lightning-30b-a3b"
        self.conversation_history = []
        self.max_history_messages = 12
        self._lock = threading.Lock()
        self.memory_file = Path(__file__).resolve().parent / "data" / "conversation_memory.json"
        self._load_memory()

    def chat(self, user_input: str) -> dict:
        """
        Sends the user input to the Nvidia LLM, identifies all tasks,
        executes each one, and returns the combined result.
        """
        try:
            if self.is_plain_text_request(user_input):
                result = self.plain_text_response(user_input)
                self.remember_exchange(user_input, result.get("response", ""))
                return result

            # Ready-made answers only for a few known cases; every other coding
            # request goes to the LLM below, which writes real code via CODE_ASSIST.
            if self.looks_like_code_snippet(user_input) or self.is_code_request(user_input):
                result = self.code_assist_response(user_input)
                if result is not None:
                    self.remember_exchange(user_input, result.get("response", ""))
                    return result

            print(f"1. Sending request to Nvidia API for: {user_input}")
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            messages.extend(self.conversation_history[-self.max_history_messages:])
            messages.append({"role": "user", "content": user_input})

            result = self.ask_llm(messages)

            if not isinstance(result, dict):
                return {
                    "thought": "",
                    "tasks": [{"action": "GENERAL", "parameters": "", "action_result": ""}],
                    "response": "Something went wrong with the LLM output."
                }
            
            tasks = result.get("tasks", [])
            print(f"3. Found {len(tasks)} tasks to execute.")
            
            # Execute each task and attach the result
            executed_tasks = []
            for i, task in enumerate(tasks):
                action = self.normalize_action_name(task.get("action") or "GENERAL")
                parameters = task.get("parameters") or ""
                
                print(f" -> Executing action: {action} | Params: {parameters}")
                action_result = self.execute_action(action, parameters)
                print(f" -> Finished action: {action}")
                
                executed_tasks.append({
                    "action": str(action),
                    "parameters": str(parameters),
                    "action_result": str(action_result)
                })
            
            final_result = {
                "thought": result.get("thought", ""),
                "tasks": executed_tasks,
                "response": self.fix_escaped_newlines(str(result.get("response", "")))
            }
            self.remember_exchange(user_input, final_result.get("response", ""))
            return final_result

        except (APIStatusError, APIConnectionError) as e:
            # The request never reached the model, so don't store this turn in
            # conversation memory, where it would be sent back as chat history.
            message = describe_api_error(e)
            print(f"[ERROR] {message}")
            return {
                "thought": "",
                "tasks": [{"action": "ERROR", "parameters": "", "action_result": str(e)}],
                "response": message
            }

        except Exception as e:
            error_result = {
                "thought": "",
                "tasks": [{"action": "ERROR", "parameters": "", "action_result": str(e)}],
                "response": f"Error: {e}"
            }
            self.remember_exchange(user_input, error_result["response"])
            return error_result

    def execute_action(self, action: str, parameters: str) -> str:
        """
        Looks up the action in the ACTION_REGISTRY and executes it.
        Returns the execution result or a message if no handler exists.
        """
        action = self.normalize_action_name(action)
        handler = ACTION_REGISTRY.get(action)
        
        if handler:
            return handler(parameters)

        if action.startswith("TYPE_"):
            type_handler = ACTION_REGISTRY.get("TYPE_TEXT")
            if type_handler:
                return type_handler(parameters)
        
        # If the LLM picked an action we don't have a handler for
        if action not in ("GENERAL", "ERROR"):
            return f"Action '{action}' is not yet implemented."
        
        return ""

    def normalize_action_name(self, action: str) -> str:
        action = (action or "").strip().upper()
        action = re.sub(r"[^A-Z0-9]+", "_", action)
        action = re.sub(r"_+", "_", action).strip("_")
        if not action:
            return "GENERAL"

        if action in self.ACTION_ALIASES:
            return self.ACTION_ALIASES[action]

        if action.startswith("TYPE_"):
            return "TYPE_TEXT"

        if "NOTEPAD" in action and "FILE" in action:
            return "TYPE_TEXT"

        return action

    def ask_llm(self, messages: list, attempts: int = 2) -> dict:
        """
        Calls the model and parses its JSON reply, retrying once because the
        model sometimes (1) spends all its tokens thinking and returns no
        content, or (2) breaks the JSON when the reply contains code.
        If the JSON still can't be parsed, the model's text is shown as a plain
        reply (no actions run) instead of an error.
        """
        last_text = ""
        for attempt in range(1, attempts + 1):
            response = self.client.chat.completions.create(
                messages=messages,
                model=self.model,
                temperature=0.6,
                top_p=0.95,
                max_tokens=4096
            )
            print(f"2. Received response from Nvidia! (attempt {attempt})")

            response_text = (response.choices[0].message.content or "").strip()
            if not response_text:
                print(f"[WARN] Empty reply (finish_reason={response.choices[0].finish_reason}), retrying...")
                continue
            last_text = response_text

            # Strip markdown code fences if present
            if response_text.startswith("```json"):
                response_text = response_text[7:]
            elif response_text.startswith("```"):
                response_text = response_text[3:]
            if response_text.endswith("```"):
                response_text = response_text[:-3]
            response_text = response_text.strip()

            # If the model added prose around the JSON, extract the JSON object
            if not response_text.startswith("{"):
                match = re.search(r'\{.*\}', response_text, re.DOTALL)
                if match:
                    response_text = match.group()

            try:
                return self.parse_llm_json(response_text)
            except json.JSONDecodeError as e:
                print(f"[WARN] Could not parse model JSON ({e}), retrying...")

        if not last_text:
            raise ValueError("The model did not return an answer. Please try again.")

        # Still not valid JSON: pull out the "response" text if we can, else show it raw.
        match = re.search(r'"response"\s*:\s*"((?:[^"\\]|\\.)*)"', last_text, re.DOTALL)
        if match:
            reply = match.group(1).replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
        else:
            reply = last_text
        return {"thought": "", "tasks": [{"action": "GENERAL", "parameters": ""}], "response": reply}

    def parse_llm_json(self, response_text: str) -> dict:
        try:
            return json.loads(response_text, strict=False)
        except json.JSONDecodeError:
            match = re.search(r'\{.*\}', response_text, re.DOTALL)
            candidate = match.group() if match else response_text
            try:
                return json.loads(candidate, strict=False)
            except json.JSONDecodeError:
                # The model sometimes leaves a trailing comma: {"a": 1,}
                return json.loads(re.sub(r",\s*([}\]])", r"\1", candidate), strict=False)

    @staticmethod
    def fix_escaped_newlines(text: str) -> str:
        """The model sometimes double-escapes, so '\\n' shows as text instead of a line break."""
        if "\\n" in text and text.count("\\n") > text.count("\n"):
            text = text.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
        return text

    def remember_exchange(self, user_input: str, assistant_response: str) -> None:
        with self._lock:
            self.conversation_history.append({"role": "user", "content": user_input})
            self.conversation_history.append({"role": "assistant", "content": assistant_response})
            self._save_memory()

    def clear_memory(self) -> None:
        with self._lock:
            self.conversation_history.clear()
            self._save_memory()

    def get_memory(self) -> list:
        with self._lock:
            return list(self.conversation_history)

    def _load_memory(self) -> None:
        if not self.memory_file.exists():
            return

        try:
            raw = self.memory_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, list):
                history = []
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("role"), str) and isinstance(item.get("content"), str):
                        if item["role"] in ("user", "assistant"):
                            history.append({"role": item["role"], "content": item["content"]})
                self.conversation_history = history
        except Exception as e:
            print(f"[WARN] Could not load conversation memory: {e}")

    def _save_memory(self) -> None:
        try:
            self.memory_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self.memory_file.with_suffix(self.memory_file.suffix + ".tmp")
            tmp_file.write_text(
                json.dumps(self.conversation_history, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp_file.replace(self.memory_file)
        except Exception as e:
            print(f"[WARN] Could not save conversation memory: {e}")

    def is_code_request(self, user_input: str) -> bool:
        """
        Shortcut for requests that are clearly about writing or fixing code.
        Anything unclear returns False so the LLM can pick the right action
        (it also knows CODE_ASSIST). Mentioning a language alone is not enough:
        "search for Python tutorials" is a web search, not a coding request.
        """
        text = user_input.lower()

        # Pasted errors are always coding help, even if the user says "search".
        if re.search(r"traceback|syntaxerror|typeerror|nameerror|valueerror|indexerror|keyerror", text):
            return True

        # Searching, browsing or opening something goes to the LLM.
        if re.search(r"\b(search|google|look\s*up|browse|youtube|website|open)\b", text):
            return False

        if any(phrase in text for phrase in ("write code", "write a program", "write hello world", "fix this code", "debug")):
            return True

        languages = r"\b(python|javascript|js|typescript|java|c\+\+|c#|html|css|sql|php|ruby|go|rust|kotlin|bash)\b"
        code_verbs = r"\b(write|create|make|generate|build|implement|code|program|script|function|class)\b"
        if re.search(languages, text) and re.search(code_verbs, text):
            return True

        # "I get an error in my code" / "bug in this function"
        if re.search(r"\b(error|bug|exception)\b", text) and re.search(r"\b(code|program|script|function)\b|" + languages, text):
            return True

        return False

    def looks_like_code_snippet(self, user_input: str) -> bool:
        text = user_input.strip()
        if not text:
            return False

        snippet_patterns = [
            r"\bdef\s+\w+\s*\(",
            r"\bclass\s+\w+",
            r"\bfor\s+\w+\s+in\s+",
            r"\bwhile\s+",
            r"\bif\s+.+:",
            r"\bprint\s*\(",
            r"\bimport\s+\w+",
            r"\breturn\s+",
            r"\b[a-zA-Z_]\w*\s*=\s*.+",
            r"=>",
            r";\s*$",
        ]

        if any(re.search(pattern, text) for pattern in snippet_patterns):
            return True

        structural_chars = sum(text.count(ch) for ch in ("(", ")", "{", "}", "[", "]"))
        return structural_chars >= 4 and len(text) < 200

    def is_plain_text_request(self, user_input: str) -> bool:
        text = user_input.lower()
        if self.is_code_request(user_input):
            return False

        app_keywords = [
            "notepad",
            "word",
            "microsoft word",
            "notes",
        ]
        action_keywords = [
            "write",
            "type",
            "enter",
            "put",
        ]
        return any(app in text for app in app_keywords) and any(word in text for word in action_keywords)

    def plain_text_response(self, user_input: str) -> dict:
        text = user_input.strip()
        lowered = text.lower()

        app_name = "notepad" if "notepad" in lowered else "word" if "word" in lowered else "notes"
        content = ""

        patterns = [
            r"(?:write|type|enter|put)\s+(?P<content>.+?)\s+(?:in|into|on)\s+(?:the\s+)?(?:microsoft\s+)?(?:notepad|word|notes)\b",
            r"(?:open|launch|start)\s+(?:the\s+)?(?:microsoft\s+)?(?:notepad|word|notes)\b(?:\s+and\s+(?:write|type|enter|put)\s+(?P<content>.+))?",
        ]

        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                captured = match.groupdict().get("content")
                if captured and captured.strip():
                    content = captured.strip().strip("\"'")
                break

        if not content:
            simple_match = re.search(r"(?:write|type|enter|put)\s+(?P<content>.+)", text, re.IGNORECASE)
            if simple_match:
                content = simple_match.group("content").strip()

        tasks = [
            {"action": "OPEN_APP", "parameters": app_name},
        ]
        if content:
            tasks.append({"action": "TYPE_TEXT", "parameters": content})

        return {
            "thought": "The user wants to open a text app and type plain text, so I handled it directly as desktop automation.",
            "tasks": [
                {**task, "action_result": self.execute_action(task["action"], task["parameters"])}
                for task in tasks
            ],
            "response": f"Opening {app_name} and typing the requested text.",
        }

    def code_assist_response(self, user_input: str):
        """Returns a canned reply for known cases, or None to let the LLM answer."""
        response = self.build_code_response(user_input)
        if response is None:
            return None
        return {
            "thought": "The user is asking for code writing or debugging help, so I handled it directly as CODE_ASSIST.",
            "tasks": [
                {
                    "action": "CODE_ASSIST",
                    "parameters": user_input,
                    "action_result": self.execute_action("CODE_ASSIST", user_input),
                }
            ],
            "response": response,
        }

    def build_code_response(self, user_input: str):
        text = user_input.lower()

        if "hello world" in text:
            language = self.detect_language_hint(text)
            return self.build_hello_world_response(language)

        if "python hello.py" in text or "powershell python" in text:
            return (
                "That is a terminal command. First create a file named `hello.py` with this code:\n\n"
                "```python\n"
                "print(\"Hello, World!\")\n"
                "```\n\n"
                "Then run it in the terminal from the folder where you saved the file:\n\n"
                "```text\n"
                "python hello.py\n"
                "```\n\n"
                "If the terminal says the file is missing, run `dir` or `ls` and check that `hello.py` is listed."
            )

        if "typeerror" in text and "not callable" in text:
            return (
                "That error usually means you are trying to call something like a function, but it is not a function.\n\n"
                "Common example:\n\n"
                "```python\n"
                "list = [1, 2, 3]\n"
                "print(list(\"abc\"))  # TypeError: 'list' object is not callable\n"
                "```\n\n"
                "Fix it by avoiding names that shadow built-ins:\n\n"
                "```python\n"
                "numbers = [1, 2, 3]\n"
                "letters = list(\"abc\")\n"
                "print(numbers)\n"
                "print(letters)\n"
                "```"
            )

        if re.search(r"\bfor\s+\w+\s+in\s+range\s*\(", text) and "print(" in text:
            return (
                "This looks like a Python for-loop. It needs a colon and indentation:\n\n"
                "```python\n"
                "for i in range(5):\n"
                "    print(i)\n"
                "```\n\n"
                "If you want, I can also explain why the original version failed."
            )

        # No ready-made answer: let the LLM write real code or debug the error.
        return None

    def detect_language_hint(self, text: str) -> str:
        if any(keyword in text for keyword in ("python", "py ", "py.", "vs code", "vscode")):
            return "python"
        if any(keyword in text for keyword in ("javascript", "js", "node")):
            return "javascript"
        if "java" in text:
            return "java"
        if "c++" in text or "cpp" in text:
            return "cpp"
        if "c#" in text or "c sharp" in text:
            return "csharp"
        if "html" in text:
            return "html"
        if "css" in text:
            return "css"
        if "powershell" in text or "ps1" in text or "terminal" in text:
            return "powershell"
        return "python"

    def build_hello_world_response(self, language: str) -> str:
        language = (language or "python").lower()

        snippets = {
            "python": (
                "Here is a simple Hello World program in Python:\n\n"
                "```python\n"
                "print(\"Hello, World!\")\n"
                "```\n\n"
                "Save it as `hello.py` in VS Code, then run it in the terminal:\n\n"
                "```text\n"
                "python hello.py\n"
                "```"
            ),
            "javascript": (
                "Here is a simple Hello World program in JavaScript:\n\n"
                "```javascript\n"
                "console.log(\"Hello, World!\");\n"
                "```\n\n"
                "Save it as `hello.js` in VS Code, then run it in the terminal:\n\n"
                "```text\n"
                "node hello.js\n"
                "```"
            ),
            "java": (
                "Here is a simple Hello World program in Java:\n\n"
                "```java\n"
                "public class Main {\n"
                "    public static void main(String[] args) {\n"
                "        System.out.println(\"Hello, World!\");\n"
                "    }\n"
                "}\n"
                "```\n\n"
                "Save it as `Main.java` in VS Code and run it with your Java setup."
            ),
            "cpp": (
                "Here is a simple Hello World program in C++:\n\n"
                "```cpp\n"
                "#include <iostream>\n"
                "\n"
                "int main() {\n"
                "    std::cout << \"Hello, World!\" << std::endl;\n"
                "    return 0;\n"
                "}\n"
                "```\n\n"
                "Save it as `hello.cpp` in VS Code and compile it with your C++ toolchain."
            ),
            "csharp": (
                "Here is a simple Hello World program in C#:\n\n"
                "```csharp\n"
                "using System;\n"
                "\n"
                "class Program\n"
                "{\n"
                "    static void Main()\n"
                "    {\n"
                "        Console.WriteLine(\"Hello, World!\");\n"
                "    }\n"
                "}\n"
                "```\n\n"
                "Save it in VS Code as a C# project file and run it with the .NET SDK."
            ),
            "html": (
                "Here is a simple Hello World page in HTML:\n\n"
                "```html\n"
                "<!doctype html>\n"
                "<html>\n"
                "<head>\n"
                "  <meta charset=\"utf-8\">\n"
                "  <title>Hello World</title>\n"
                "</head>\n"
                "<body>\n"
                "  <h1>Hello, World!</h1>\n"
                "</body>\n"
                "</html>\n"
                "```\n\n"
                "Save it as `index.html` in VS Code and open it in a browser."
            ),
            "css": (
                "CSS is usually paired with HTML, but here is a tiny starter file:\n\n"
                "```css\n"
                "body {\n"
                "    font-family: sans-serif;\n"
                "}\n"
                "```\n\n"
                "If you want, I can generate the matching HTML too."
            ),
            "powershell": (
                "Here is a simple Hello World program in PowerShell:\n\n"
                "```powershell\n"
                "Write-Host \"Hello, World!\"\n"
                "```\n\n"
                "Save it as `hello.ps1` in VS Code and run it in PowerShell."
            ),
        }

        response = snippets.get(language, snippets["python"])
        if language == "python":
            return response

        return response + "\n\nIf you want a different language, tell me which one and I’ll switch it."
