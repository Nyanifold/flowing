def format_title(*, title: str, prefix: str = "") -> str:
    return prefix + " ".join(title.split())
