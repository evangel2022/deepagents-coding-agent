def parse_user(value: str) -> str:
    return value.strip().lower()


def format_user(value: str) -> str:
    return parse_user(value).title()
