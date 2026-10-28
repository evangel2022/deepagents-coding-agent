from src.app import WidgetService, main
from src.util import format_user


def test_build_widget_uses_default_limit() -> None:
    widget = WidgetService().build_widget("alice")
    assert widget["limit"] == 10


def test_format_user() -> None:
    assert format_user("ALICE") == "Alice"


def test_main_is_callable() -> None:
    assert callable(main)
