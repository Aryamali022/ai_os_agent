def code_assist(topic: str) -> str:
    if topic and topic.strip():
        return f"Prepared code help for: {topic.strip()}"

    return "Prepared code writing and debugging help."
