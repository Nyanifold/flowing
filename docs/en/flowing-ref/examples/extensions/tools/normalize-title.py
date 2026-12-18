from flowing import flowing_tool


@flowing_tool
def normalize_title(*, title: str) -> str:
    """Normalize consecutive whitespace in a title."""
    return " ".join(title.split())
