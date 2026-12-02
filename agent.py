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

SYSTEM_PROMPT = """
You are an advanced AI OS Agent running on a Windows PC. Your job is to understand the user's request, identify ALL the actions needed, and respond helpfully.
A user may request multiple tasks in a single message. You must identify each task separately.
You must always respond in valid JSON format.

Available Actions:
1. OPEN_APP       - User wants to open a local desktop application (e.g., notepad, calculator, paint, word).
2. CLOSE_APP      - User wants to close, quit, exit, or kill a running desktop application (e.g., "close notepad", "quit chrome"). The parameter is the app name.
3. OPEN_WEBSITE   - User wants to open a well-known website or web application in the browser. IMPORTANT: You must ONLY output a real, verified URL that you are 100% certain about (e.g., 'youtube.com', 'mail.google.com', 'instagram.com', 'github.com'). Do NOT predict, guess, or fabricate URLs. If you are NOT absolutely sure of the exact official URL, you MUST use SEARCH_WEB instead.
4. SEARCH_WEB     - User wants to search something on Google or the internet, OR you are unsure of the exact website URL.
5. SYSTEM_CONTROL - User wants to control the PC's system settings or media. The parameter MUST be one of these exact phrases: "volume up", "volume down", "mute", "unmute", "set volume <0-100>", "play", "pause", "next", "previous", "brightness up", "brightness down", "set brightness <0-100>", "lock", "sleep", "shutdown", "restart", "cancel shutdown".
6. TYPE_TEXT      - User wants text typed into the currently open app, such as Notepad, Word, or a browser field. The parameter is the exact text to type.
7. CODE_ASSIST    - User wants help writing code, explaining code, generating scripts, debugging errors, fixing stack traces, reviewing code, adding comments, converting code between languages, or improving programming logic. The parameter should be a short summary of the coding task or error.
8. GENERAL        - User is just chatting, asking a general knowledge question, or the request doesn't fit any action above. Respond conversationally.

Your JSON response must have the following structure:
{
    "thought": "Your reasoning about the user's request and why you chose these actions.",
    "tasks": [
        {
            "action": "ACTION_NAME",
            "parameters": "The relevant parameter (app name, verified URL, search query, or file name). Use empty string if none."
        }
    ],
    "response": "Your helpful response to the user explaining what you will do."
}

IMPORTANT RULES:
- If the user asks for multiple things (e.g., "open notepad and calculator"), return multiple items in the "tasks" array.
- If the user asks for only one thing, return a single item in the "tasks" array.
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
- Never invent actions like OPEN_NOTEPAD_FILE. If the user wants plain text entered into Notepad, use TYPE_TEXT.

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

            if self.looks_like_code_snippet(user_input):
                result = self.code_assist_response(user_input)
                self.remember_exchange(user_input, result.get("response", ""))
                return result

            if self.is_code_request(user_input):
                result = self.code_assist_response(user_input)
                self.remember_exchange(user_input, result.get("response", ""))
                return result

            print(f"1. Sending request to Nvidia API for: {user_input}")
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            messages.extend(self.conversation_history[-self.max_history_messages:])
            messages.append({"role": "user", "content": user_input})

            response = self.client.chat.completions.create(
                messages=messages,
                model=self.model,
                temperature=0.6,
                top_p=0.95,
                max_tokens=4096
            )
            print("2. Received response from Nvidia!")
            
            response_text = response.choices[0].message.content

            # Strip markdown code fences if present
            response_text = response_text.strip()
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

            result = self.parse_llm_json(response_text)
            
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
                "response": result.get("response", "")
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

    def parse_llm_json(self, response_text: str) -> dict:
        try:
            return json.loads(response_text, strict=False)
        except json.JSONDecodeError:
            match = re.search(r'\{.*\}', response_text, re.DOTALL)
            if match:
                return json.loads(match.group(), strict=False)
            raise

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
        text = user_input.lower()
        code_keywords = [
            "write code",
            "write a program",
            "write hello world",
            "program in",
            "code in",
            "python",
            "javascript",
            "java ",
            "c++",
            "html",
            "css",
            "debug",
            "error",
            "exception",
            "traceback",
            "fix this code",
            "syntaxerror",
            "typeerror",
            "nameerror",
        ]
        return any(keyword in text for keyword in code_keywords)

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

    def code_assist_response(self, user_input: str) -> dict:
        response = self.build_code_response(user_input)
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

    def build_code_response(self, user_input: str) -> str:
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

        if "python" in text:
            return (
                "Here is a Python starting point for your request:\n\n"
                "```python\n"
                "def main():\n"
                "    # Add your logic here\n"
                "    print(\"Hello from Python\")\n"
                "\n"
                "\n"
                "if __name__ == \"__main__\":\n"
                "    main()\n"
                "```\n\n"
                "Send me the exact requirements or the error traceback, and I can make it more specific."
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

        if "debug" in text or "error" in text or "exception" in text or "traceback" in text:
            return (
                "Paste the full error message and the code around the line that failed. For now, use this debugging checklist:\n\n"
                "1. Read the last line of the error first.\n"
                "2. Find the file name and line number in the traceback.\n"
                "3. Print or inspect the variables used on that line.\n"
                "4. Check for misspelled names, wrong types, missing imports, and overwritten built-ins.\n\n"
                "Example:\n\n"
                "```python\n"
                "print(type(value), repr(value))\n"
                "```"
            )

        return (
            "I can help with that. Tell me the language and what the code should do, or paste the error traceback.\n\n"
            "Example request:\n\n"
            "```text\n"
            "Write a Python script that reads a CSV file and prints the total sales.\n"
            "```"
        )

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
