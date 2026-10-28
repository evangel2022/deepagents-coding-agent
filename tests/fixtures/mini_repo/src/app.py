from src.config import DEFAULT_LIMIT
from src.util import parse_user


class WidgetService:
    """Builds widgets for a user."""

    def build_widget(self, name: str) -> dict[str, object]:
        return {"name": name, "limit": DEFAULT_LIMIT}


def main() -> None:
    service = WidgetService()
    user = parse_user("alice")
    print(service.build_widget(user))


if __name__ == "__main__":
    main()
