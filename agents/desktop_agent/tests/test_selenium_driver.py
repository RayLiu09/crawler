from pathlib import Path
from types import SimpleNamespace

import pytest
from desktop_agent.browser.errors import BrowserDriverUnavailableError, BrowserError
from desktop_agent.browser.scroll import SCROLL_TO_BOTTOM_FUNCTION
from desktop_agent.browser.selenium import (
    SeleniumDriver,
    SeleniumElement,
    _set_command_timeout,
    create_selenium_browser,
)
from selenium.common.exceptions import SessionNotCreatedException, WebDriverException


def _launch_config() -> SimpleNamespace:
    return SimpleNamespace(
        browser_name="chrome",
        profile_directory=Path("/tmp/crawler-test-profile"),
        headless=True,
        page_load_timeout_seconds=30.0,
    )


def test_set_command_timeout_bounds_driver_requests() -> None:
    client_config = SimpleNamespace(timeout=None)
    driver = SimpleNamespace(
        command_executor=SimpleNamespace(_client_config=client_config)
    )

    _set_command_timeout(driver, 45.0)  # type: ignore[arg-type]

    assert client_config.timeout == 45.0


class NullTextElement:
    """A chromedriver element whose GET_ELEMENT_TEXT value is null."""

    text = None


class NullTextDriver:
    def find_element(self, by: str, value: str) -> NullTextElement:
        return NullTextElement()


def test_element_text_normalizes_null_engine_value() -> None:
    assert SeleniumElement(NullTextElement()).text == ""


def test_driver_page_text_normalizes_null_engine_value() -> None:
    assert SeleniumDriver(NullTextDriver()).text == ""


def test_create_selenium_browser_wraps_session_start_failure(monkeypatch) -> None:
    import desktop_agent.browser.selenium as module

    def fail(*_args: object, **_kwargs: object) -> None:
        raise SessionNotCreatedException("profile is locked by another process")

    monkeypatch.setattr(module.webdriver, "Chrome", fail)

    with pytest.raises(BrowserDriverUnavailableError):
        create_selenium_browser(_launch_config())


class _StartupFailDriver:
    def __init__(self) -> None:
        self.quit_called = False
        self.command_executor = SimpleNamespace(
            _client_config=SimpleNamespace(timeout=None)
        )

    def implicitly_wait(self, value: float) -> None:
        raise WebDriverException("implicit wait failed")

    def quit(self) -> None:
        self.quit_called = True


def test_create_selenium_browser_cleans_up_partially_started_driver(
    monkeypatch,
) -> None:
    import desktop_agent.browser.selenium as module

    driver = _StartupFailDriver()
    monkeypatch.setattr(module.webdriver, "Chrome", lambda **_kwargs: driver)

    with pytest.raises(BrowserDriverUnavailableError):
        create_selenium_browser(_launch_config())

    assert driver.quit_called is True


class FakeTabDriver:
    def __init__(self) -> None:
        self.current_window_handle = "search"
        self.switch_to = self
        self.closed_tabs: list[str] = []
        self.scripts: list[tuple[str, object]] = []

    def new_window(self, kind: str) -> None:
        assert kind == "tab"
        self.current_window_handle = "detail"

    def window(self, handle: str) -> None:
        self.current_window_handle = handle

    def close(self) -> None:
        self.closed_tabs.append(self.current_window_handle)

    def execute_script(self, script: str, element: object) -> None:
        self.scripts.append((script, element))


def test_scroll_unwraps_anchor_and_uses_shared_dom_behavior() -> None:
    native = FakeTabDriver()
    driver = SeleniumDriver(native)
    anchor = NullTextElement()

    driver.scroll_to_bottom(SeleniumElement(anchor))

    assert native.scripts == [(f"return ({SCROLL_TO_BOTTOM_FUNCTION})(arguments[0]);", anchor)]


def test_temporary_tab_restores_search_after_detail_failure() -> None:
    native = FakeTabDriver()
    driver = SeleniumDriver(native)

    with pytest.raises(RuntimeError, match="detail failed"), driver.temporary_tab():
        assert native.current_window_handle == "detail"
        raise RuntimeError("detail failed")

    assert native.current_window_handle == "search"
    assert native.closed_tabs == ["detail"]


def test_temporary_tab_restore_failure_is_a_browser_error() -> None:
    class BrokenDriver(FakeTabDriver):
        def window(self, handle: str) -> None:
            raise WebDriverException("window unavailable")

    driver = SeleniumDriver(BrokenDriver())

    with pytest.raises(BrowserError, match="could not be restored"), driver.temporary_tab():
        pass
