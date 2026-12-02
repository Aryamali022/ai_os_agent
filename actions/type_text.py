import time

import pyautogui


def type_text(text: str) -> str:
    if not text or not text.strip():
        return "No text provided to type."

    content = text.strip()

    try:
        time.sleep(0.5)
        pyautogui.write(content, interval=0.03)
        return f"Typed text: {content}"
    except Exception as e:
        return f"Could not type text. Error: {e}"
