from flowing import flowing_tool


@flowing_tool
def normalize_title(*, title: str) -> str:
    """归并标题中的连续空白。"""
    return " ".join(title.split())
