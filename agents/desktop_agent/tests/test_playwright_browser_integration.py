"""Real-browser integration tests for the Playwright engine.

These launch a bundled Chromium and are skipped unless explicitly enabled:

    CRAWLER_RUN_BROWSER_TESTS=1 uv run pytest \
        agents/desktop_agent/tests/test_playwright_browser_integration.py
"""

import os
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest
from desktop_agent.browser import BrowserProcessSupervisor, PsutilProcessBackend
from desktop_agent.browser.playwright import (
    create_playwright_browser,
    playwright_process_id,
)
from desktop_agent.source_adapters.zhaopin import ZhaopinBrowserConfig
from desktop_agent.source_adapters.zhaopin.adapter import ZhaopinSourceAdapter

pytestmark = pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_BROWSER_TESTS") != "1",
    reason="set CRAWLER_RUN_BROWSER_TESTS=1 to run real Playwright browser tests",
)

SMOKE_PAGE = (
    "data:text/html,<html><head><title>Smoke</title></head><body>"
    "<h1>Hello</h1>"
    "<a id='link' href='/job/1'>Link</a>"
    "<button onclick=\"this.textContent='Clicked'\">Press</button>"
    "</body></html>"
)


def build_config(profile_directory: Path) -> ZhaopinBrowserConfig:
    return ZhaopinBrowserConfig(
        profile_directory=profile_directory,
        browser_name="chrome",
        headless=True,
        page_load_timeout_seconds=15,
    )


def test_real_browser_reads_and_scripts_page(tmp_path: Path) -> None:
    driver = create_playwright_browser(build_config(tmp_path / "profile"))
    try:
        driver.get(SMOKE_PAGE)

        assert driver.title == "Smoke"
        assert "Hello" in driver.text
        assert "<title>Smoke</title>" in driver.page_source

        link = driver.find_elements("xpath", "//a")[0]
        assert link.text == "Link"
        assert link.get_attribute("href") == "/job/1"

        button = driver.find_elements("xpath", "//button")[0]
        driver.execute_script("arguments[0].click()", button)
        assert driver.find_elements("xpath", "//button")[0].text == "Clicked"

        assert driver.profile_directory == (tmp_path / "profile").resolve()
        assert driver.profile_directory.is_dir()
        assert playwright_process_id(driver) > 0
    finally:
        driver.quit()


def test_supervisor_shuts_down_real_browser_process_tree(tmp_path: Path) -> None:
    driver = create_playwright_browser(build_config(tmp_path / "profile"))
    try:
        pid = playwright_process_id(driver)
        assert pid > 0
        backend = PsutilProcessBackend()
        assert backend.snapshot_tree(pid) is not None

        handle = BrowserProcessSupervisor(pid_provider=playwright_process_id).track(driver)
        handle.close()

        assert backend.snapshot_tree(pid) is None
    finally:
        driver.quit()


def test_scroll_uses_nested_list_container_and_keeps_detail_position(tmp_path: Path) -> None:
    page = """<html><body style="margin:0;height:2000px">
      <div style="display:flex">
        <div id="list" style="height:160px;width:400px;overflow-y:auto">
          <div style="height:600px">First card</div><div id="last">Last card</div>
        </div>
        <div id="detail" style="height:160px;width:400px;overflow-y:auto"
             onscroll="this.dataset.scrolled='true'">
          <div style="height:900px">Detail panel</div>
        </div>
      </div>
      <script>
        const list = document.getElementById('list');
        list.addEventListener('scroll', () => {
          if (list.scrollTop + list.clientHeight >= list.scrollHeight - 2) {
            list.dataset.loaded = 'true';
          }
        });
      </script>
    </body></html>"""
    driver = create_playwright_browser(build_config(tmp_path / "profile"))
    try:
        driver.get("data:text/html;charset=utf-8," + quote(page))
        last = driver.find_element("xpath", "//*[@id='last']")

        driver.scroll_to_bottom(last)

        assert (
            driver.find_element("xpath", "//*[@id='list']").get_attribute("data-loaded") == "true"
        )
        # The right-hand detail is untouched and its content is still present.
        assert driver.find_element("xpath", "//*[@id='detail']").text == "Detail panel"
        assert (
            driver.find_element("xpath", "//*[@id='detail']").get_attribute("data-scrolled") is None
        )
        with driver.temporary_tab():
            driver.get(SMOKE_PAGE)
            assert driver.title == "Smoke"
        assert (
            driver.find_element("xpath", "//*[@id='list']").get_attribute("data-loaded") == "true"
        )
    finally:
        driver.quit()


def test_terminal_detection_ignores_hidden_and_detail_panel_markers(tmp_path: Path) -> None:
    page = """<html><body>
      <div class="job-list-panel">
        <span style="display:none">没有更多数据了</span>
      </div>
      <div class="job-detail-panel"><span>没有更多数据了</span></div>
    </body></html>"""
    driver = create_playwright_browser(build_config(tmp_path / "profile"))
    adapter = ZhaopinSourceAdapter(build_config(tmp_path / "unused"))
    try:
        driver.get("data:text/html;charset=utf-8," + quote(page))
        assert not adapter._end_of_results(driver)
        driver.get(
            "data:text/html;charset=utf-8," + quote(page.replace('style="display:none"', ""))
        )
        assert adapter._end_of_results(driver)
    finally:
        driver.quit()


def test_adapter_collects_async_scroll_batches_until_terminal_marker(tmp_path: Path) -> None:
    page = """<html><head><title>Local search fixture</title></head><body>
      <div class="job-list-panel" style="height:100px;width:400px;overflow-y:auto"></div>
      <div class="job-detail-panel">
        <span class="job-detail-summary__title-text"></span>
        <a class="job-detail-view-more"></a>
        <div class="job-description__content"></div>
      </div>
      <script>
        const list = document.querySelector('.job-list-panel');
        let count = 0, loading = false;
        function addCard() {
          const id = 'JOB' + (++count);
          const card = document.createElement('div');
          card.className = 'job-card';
          card.dataset.positionId = id;
          card.style.height = '200px';
          card.innerHTML = '<span class="job-card__title">' + id + '</span>';
          card.onclick = () => {
            document.querySelector('.job-detail-summary__title-text').textContent = id;
            document.querySelector('.job-detail-view-more').href =
              'https://www.zhaopin.com/jobdetail/' + id;
            document.querySelector('.job-description__content').textContent = 'Detail ' + id;
          };
          list.appendChild(card);
          if (count === 3) {
            const end = document.createElement('span');
            end.textContent = '没有更多数据了';
            list.appendChild(end);
          }
        }
        list.addEventListener('scroll', () => {
          if (!loading && count < 3
              && list.scrollTop + list.clientHeight >= list.scrollHeight - 2) {
            loading = true;
            setTimeout(() => {addCard(); loading = false;}, 100);
          }
        });
        addCard();
      </script>
    </body></html>"""
    fixture_url = "data:text/html;charset=utf-8," + quote(page)

    class LocalAdapter(ZhaopinSourceAdapter):
        def build_search_url(self, keyword: str, region: str, page: int) -> str:
            return fixture_url

    class Control:
        checkpoints: list[tuple[int, int]]

        def __init__(self) -> None:
            self.checkpoints = []

        def checkpoint(self, page: int, processed_count: int) -> None:
            self.checkpoints.append((page, processed_count))

        def raise_if_control_requested(self) -> None:
            pass

    config = replace(build_config(tmp_path / "profile"), page_delay_seconds=0)
    control = Control()
    adapter = LocalAdapter(config, driver_factory=create_playwright_browser)

    records = list(adapter.collect("Python", "上海", 13, control))

    assert [(r.page, r.source_job_id) for r in records] == [(1, "JOB1"), (2, "JOB2"), (3, "JOB3")]
    assert [r.fields.description for r in records] == ["Detail JOB1", "Detail JOB2", "Detail JOB3"]
    assert control.checkpoints == [(1, 1), (2, 2), (3, 3)]
