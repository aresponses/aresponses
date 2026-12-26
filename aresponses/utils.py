import re

Pattern = str | re.Pattern[str]

ANY = re.compile(".*")


def _text_matches_pattern(pattern: Pattern, text: str) -> bool:
    if pattern is ANY:
        return True
    if isinstance(pattern, str):
        return pattern == text
    return pattern.search(text) is not None
