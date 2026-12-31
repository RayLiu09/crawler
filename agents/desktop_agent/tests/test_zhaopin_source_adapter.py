from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from crawler_contracts.common import SourceCode
from crawler_contracts.parsed_jobs import calculate_payload_hash
from desktop_agent.browser.errors import BrowserError, BrowserTimeoutError
from desktop_agent.source_adapters import SourceAdapter
from desktop_agent.source_adapters.zhaopin import (
    BrowserProfileInvalid,
    UnsupportedZhaopinRegion,
    ZhaopinBrowserConfig,
    ZhaopinLoginRequired,
    ZhaopinLoginTimeout,
    ZhaopinNoResults,
    ZhaopinSourceAdapter,
    ZhaopinVerificationRequired,
    ZhaopinVerificationTimeout,
)
from desktop_agent.source_adapters.zhaopin.adapter import ZhaopinPageLoadError
from desktop_agent.source_adapters.zhaopin.city_codes import load_city_codes

COLLECTED_AT = datetime(2026, 9, 18, 11, 0, tzinfo=UTC)


class FakeElement:
    def __init__(
        self,
        text: str = "",
        *,
        attributes: dict[str, str] | None = None,
        children: dict[str, "FakeElement"] | None = None,
        child_lists: dict[str, Sequence["FakeElement"]] | None = None,
        title: str = "",
        page_source: str = "",
        on_click: Callable[[], None] | None = None,
        displayed: bool = True,
    ) -> None:
        self._text = text
        self._attributes = attributes or {}
        self._children = children or {}
        self._child_lists = child_lists or {}
        self._title = title
        self._page_source = page_source
        self._on_click = on_click
        self._displayed = displayed

    @property
    def text(self) -> str:
        return self._text

    def find_element(self, _by: str, value: str) -> "FakeElement":
        try:
            return self._children[value]
        except KeyError as error:
            raise BrowserError(value) from error

    def find_elements(self, _by: str, value: str) -> Sequence["FakeElement"]:
        return self._child_lists.get(value, ())

    def get_attribute(self, name: str) -> str | None:
        return self._attributes.get(name)

    def click(self) -> None:
        if self._on_click is not None:
            self._on_click()

    def is_displayed(self) -> bool:
        return self._displayed

    @property
    def title(self) -> str:
        return self._title

    @property
    def page_source(self) -> str:
        return self._page_source


class StaleFakeElement(FakeElement):
    """Simulates a WebElement detached by an asynchronous list re-render."""

    @property
    def text(self) -> str:
        raise BrowserError("stale element reference")

    def find_element(self, _by: str, value: str) -> FakeElement:
        raise BrowserError("stale element reference")

    def find_elements(self, _by: str, value: str) -> Sequence[FakeElement]:
        raise BrowserError("stale element reference")

    def get_attribute(self, name: str) -> str | None:
        raise BrowserError("stale element reference")


class NoneTextFakeElement(FakeElement):
    """Simulates chromedriver returning a null GET_ELEMENT_TEXT value."""

    @property
    def text(self) -> str:
        return None  # type: ignore[return-value]


class FakeDriver(FakeElement):
    def __init__(
        self, pages: dict[str, FakeElement], *, scroll_pages: Sequence[FakeElement] = ()
    ) -> None:
        super().__init__()
        self._pages = pages
        self._current_page = FakeElement()
        self._current_url = "about:blank"
        self.visited_urls: list[str] = []
        self.quit_called = False
        self.scroll_pages = list(scroll_pages)
        self.scroll_calls = 0
        self.scroll_anchors: list[FakeElement | None] = []
        self.temporary_tabs = 0

    @property
    def current_url(self) -> str:
        return self._current_url

    @property
    def text(self) -> str:
        return self._current_page.text

    @property
    def title(self) -> str:
        return self._current_page.title

    @property
    def page_source(self) -> str:
        return self._current_page.page_source

    def get(self, url: str) -> None:
        self.visited_urls.append(url)
        self._current_url = url
        self._current_page = self._pages.get(url, FakeElement())

    def execute_script(self, script: str, *args: object) -> object:
        assert script == "arguments[0].click()"
        assert isinstance(args[0], FakeElement)
        args[0].click()
        return None

    def scroll_to_bottom(self, element: FakeElement | None = None) -> None:
        self.scroll_calls += 1
        self.scroll_anchors.append(element)
        if self.scroll_pages:
            self.replace_current_page(self.scroll_pages.pop(0))

    @contextmanager
    def temporary_tab(self) -> Iterator[None]:
        original = self._current_page, self._current_url
        self.temporary_tabs += 1
        try:
            yield
        finally:
            self._current_page, self._current_url = original

    def find_element(self, by: str, value: str) -> FakeElement:
        return self._current_page.find_element(by, value)

    def find_elements(self, by: str, value: str) -> Sequence[FakeElement]:
        return self._current_page.find_elements(by, value)

    def get_attribute(self, name: str) -> str | None:
        return self._current_page.get_attribute(name)

    def implicitly_wait(self, _time_to_wait: float) -> None:
        pass

    def set_page_load_timeout(self, _time_to_wait: float) -> None:
        pass

    def quit(self) -> None:
        self.quit_called = True

    def replace_current_page(self, page: FakeElement, *, url: str | None = None) -> None:
        self._current_page = page
        if url is not None:
            self._current_url = url


class RecordingControl:
    def __init__(self, *, stop_on_check: int | None = None) -> None:
        self.control_checks = 0
        self.checkpoints: list[tuple[int, int]] = []
        self._stop_on_check = stop_on_check

    def raise_if_control_requested(self) -> None:
        self.control_checks += 1
        if self.control_checks == self._stop_on_check:
            raise CollectionStopped

    def checkpoint(self, page: int, processed_count: int) -> None:
        self.checkpoints.append((page, processed_count))


class CollectionStopped(Exception):
    pass


def listing_item(url: str) -> FakeElement:
    return FakeElement(
        children={
            ZhaopinSourceAdapter.TITLE_LINK_XPATH: FakeElement(
                "Python 开发工程师", attributes={"href": url}
            ),
            ".//div[contains(@class, 'companyinfo__top')]/a": FakeElement(
                "示例科技"
            ),
            ".//p[contains(@class, 'jobinfo__salary')]": FakeElement("20K-30K"),
            ".//div[contains(@class, 'companyinfo__tag')]": FakeElement(
                "已上市\n1000-9999人\n互联网"
            ),
            ".//div[contains(@class, 'jobinfo__tag')]": FakeElement(
                "五险一金\n周末双休"
            ),
        },
        child_lists={
            ".//div[contains(@class, 'jobinfo__other-info-item')]": [
                FakeElement("上海-浦东新区"),
                FakeElement("3-5年"),
                FakeElement("本科"),
            ]
        },
    )


def detail_page() -> FakeElement:
    return FakeElement(
        children={
            ZhaopinSourceAdapter.TITLE_XPATH: FakeElement("高级 Python 开发工程师"),
            "//div[contains(@class, 'summary-planes__left')]/span": FakeElement(
                "21K-31K"
            ),
            "//div[contains(@class, 'describtion-card__detail-content')]": FakeElement(
                "负责平台服务开发与维护。"
            ),
            "//div[contains(@class, 'describtion-card__skills-content')]": FakeElement(
                "Python\nPostgreSQL"
            ),
            "//div[contains(@class, 'address-info__bubble')]": FakeElement(
                "上海市浦东新区示例路 1 号"
            ),
        },
        child_lists={
            ZhaopinSourceAdapter.TITLE_XPATH: [FakeElement("高级 Python 开发工程师")],
            ZhaopinSourceAdapter.INFO_ITEMS_XPATH: [
                FakeElement("3-5年"),
                FakeElement("本科"),
                FakeElement("招 2 人"),
            ],
            "//ul[contains(@class, 'company-summary__list')]"
            "//span[contains(@class, 'company-summary__text')]": [
                FakeElement("民营"),
                FakeElement("500-999人"),
                FakeElement("软件服务"),
            ],
        },
    )


def adapter_with_driver(
    tmp_path: Path,
    driver: FakeDriver,
    *,
    detail_timeout_seconds: float = 0,
    human_intervention_timeout_seconds: float = 900,
    human_intervention_poll_seconds: float = 3,
    headless: bool = False,
    human_intervention_reporter=None,
    monotonic=None,
    sleeper=None,
    list_timeout_seconds: float = 0,
) -> ZhaopinSourceAdapter:
    return ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(
            profile_directory=tmp_path / "profile",
            list_timeout_seconds=list_timeout_seconds,
            detail_timeout_seconds=detail_timeout_seconds,
            page_delay_seconds=0,
            human_intervention_timeout_seconds=human_intervention_timeout_seconds,
            human_intervention_poll_seconds=human_intervention_poll_seconds,
            headless=headless,
        ),
        driver_factory=lambda _config: driver,
        city_codes={"上海": "538"},
        clock=lambda: COLLECTED_AT,
        sleeper=sleeper or (lambda _seconds: None),
        human_intervention_reporter=human_intervention_reporter,
        **({"monotonic": monotonic} if monotonic is not None else {}),
    )


def scroll_result_page(
    *job_ids: str, exhausted: bool = False, marker_visible: bool = True,
) -> FakeElement:
    page = FakeElement(child_lists={
        ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
    })

    def show_detail(job_id: str) -> None:
        page._child_lists[ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH] = [FakeElement(
            children={
                ".//span[contains(@class, 'job-detail-summary__title-text')]": FakeElement(job_id),
                ZhaopinSourceAdapter.DETAIL_LINK_XPATH: FakeElement(
                    attributes={"href": f"https://www.zhaopin.com/jobdetail/{job_id}"}
                ),
                ".//div[contains(@class, 'job-description__content')]": FakeElement(
                    f"{job_id} 的岗位描述"
                ),
            },
        )]

    page._child_lists[ZhaopinSourceAdapter.JOB_CARD_XPATH] = [
        FakeElement(
            attributes={"data-position-id": job_id},
            children={ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement(job_id)},
            on_click=lambda job_id=job_id: show_detail(job_id),
        )
        for job_id in job_ids
    ]
    if exhausted:
        page._child_lists[ZhaopinSourceAdapter.END_OF_RESULTS_XPATH] = [
            FakeElement("没有更多数据了", displayed=marker_visible),
        ]
    return page


SEARCH_URL = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"


def test_scroll_collection_keeps_search_open_and_emits_only_new_cards(tmp_path: Path) -> None:
    first = scroll_result_page("FIRST")
    second = scroll_result_page("FIRST", "SECOND")
    third = scroll_result_page("FIRST", "SECOND", "LAST", exhausted=True)
    driver = FakeDriver({SEARCH_URL: first}, scroll_pages=[second, third])
    control = RecordingControl()
    launches = []
    adapter = adapter_with_driver(tmp_path, driver)

    def factory(config):
        launches.append(config)
        return driver

    adapter._driver_factory = factory
    records = list(adapter.collect("Python", "上海", 13, control))

    assert [(r.page, r.source_job_id) for r in records] == [
        (1, "FIRST"), (2, "SECOND"), (3, "LAST"),
    ]
    assert [r.fields.description for r in records] == [
        "FIRST 的岗位描述", "SECOND 的岗位描述", "LAST 的岗位描述",
    ]
    assert control.checkpoints == [(1, 1), (2, 2), (3, 3)]
    assert driver.visited_urls == [SEARCH_URL]
    assert driver.scroll_calls == 2
    assert driver.scroll_anchors == [
        first._child_lists[ZhaopinSourceAdapter.JOB_CARD_XPATH][-1],
        second._child_lists[ZhaopinSourceAdapter.JOB_CARD_XPATH][-1],
    ]
    assert driver.temporary_tabs == 0
    assert len(launches) == 1
    assert driver.quit_called


@pytest.mark.parametrize("message", ["没有更多数据了", "没有更多数据了～", "没有更多职位了"])
def test_terminal_marker_with_existing_cards_stops_without_another_scroll(
    tmp_path: Path, message: str,
) -> None:
    page = scroll_result_page("ONLY", exhausted=True)
    page._child_lists[ZhaopinSourceAdapter.END_OF_RESULTS_XPATH] = [FakeElement(message)]
    driver = FakeDriver({SEARCH_URL: page})
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 13, control))

    assert [r.source_job_id for r in records] == ["ONLY"]
    assert control.checkpoints == [(1, 1)]
    assert driver.visited_urls == [SEARCH_URL]
    assert driver.scroll_calls == 0


def test_terminal_marker_after_scroll_does_not_repeat_existing_cards(tmp_path: Path) -> None:
    driver = FakeDriver(
        {SEARCH_URL: scroll_result_page("ONLY")},
        scroll_pages=[scroll_result_page("ONLY", exhausted=True)],
    )
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 13, control))

    assert len(records) == 1
    assert control.checkpoints == [(1, 1)]
    assert driver.scroll_calls == 1
    assert driver.visited_urls == [SEARCH_URL]


def test_hidden_terminal_marker_does_not_end_collection(tmp_path: Path) -> None:
    driver = FakeDriver(
        {SEARCH_URL: scroll_result_page("FIRST", exhausted=True, marker_visible=False)},
        scroll_pages=[scroll_result_page("FIRST", "LAST", exhausted=True)],
    )

    records = list(adapter_with_driver(tmp_path, driver).collect(
        "Python", "上海", 13, RecordingControl()
    ))

    assert [r.source_job_id for r in records] == ["FIRST", "LAST"]
    assert driver.scroll_calls == 1


def test_scroll_collection_honors_requested_batch_limit(tmp_path: Path) -> None:
    driver = FakeDriver(
        {SEARCH_URL: scroll_result_page("FIRST")},
        scroll_pages=[scroll_result_page("FIRST", "SECOND"), scroll_result_page("THIRD")],
    )
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 2, control))

    assert [r.source_job_id for r in records] == ["FIRST", "SECOND"]
    assert control.checkpoints == [(1, 1), (2, 2)]
    assert driver.scroll_calls == 1
    assert len(driver.scroll_pages) == 1


def test_delayed_scroll_results_wait_for_new_cards(tmp_path: Path) -> None:
    driver = FakeDriver({SEARCH_URL: scroll_result_page("FIRST")})
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds
        if driver.scroll_calls and now[0] >= 0.6:
            driver.replace_current_page(scroll_result_page("FIRST", "LAST", exhausted=True))

    adapter = adapter_with_driver(
        tmp_path, driver, list_timeout_seconds=2,
        monotonic=lambda: now[0], sleeper=advance,
    )
    control = RecordingControl()

    records = list(adapter.collect("Python", "上海", 13, control))

    assert [(r.page, r.source_job_id) for r in records] == [(1, "FIRST"), (2, "LAST")]
    assert now[0] >= 0.6
    assert control.checkpoints == [(1, 1), (2, 2)]
    assert driver.visited_urls == [SEARCH_URL]


def test_end_marker_before_final_cards_does_not_drop_last_batch(tmp_path: Path) -> None:
    driver = FakeDriver(
        {SEARCH_URL: scroll_result_page("FIRST")},
        scroll_pages=[scroll_result_page("FIRST", exhausted=True)],
    )

    def finish_render(_seconds: float) -> None:
        if driver.scroll_calls:
            driver.replace_current_page(scroll_result_page("FIRST", "LAST", exhausted=True))

    records = list(adapter_with_driver(tmp_path, driver, sleeper=finish_render).collect(
        "Python", "上海", 13, RecordingControl()
    ))

    assert [(r.page, r.source_job_id) for r in records] == [(1, "FIRST"), (2, "LAST")]
    assert driver.scroll_calls == 1


def test_scroll_retries_a_detached_anchor_without_reloading_search(tmp_path: Path) -> None:
    class DetachedAnchorDriver(FakeDriver):
        attempts = 0

        def scroll_to_bottom(self, element: FakeElement | None = None) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise BrowserError("anchor detached")
            super().scroll_to_bottom(element)

    driver = DetachedAnchorDriver(
        {SEARCH_URL: scroll_result_page("FIRST")},
        scroll_pages=[scroll_result_page("FIRST", "LAST", exhausted=True)],
    )
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    records = list(adapter_with_driver(
        tmp_path, driver, list_timeout_seconds=2,
        monotonic=lambda: now[0], sleeper=advance,
    ).collect("Python", "上海", 13, RecordingControl()))

    assert [r.source_job_id for r in records] == ["FIRST", "LAST"]
    assert driver.attempts == 2
    assert driver.visited_urls == [SEARCH_URL]


def test_scroll_without_growth_or_end_marker_fails_without_fake_checkpoint(tmp_path: Path) -> None:
    driver = FakeDriver({SEARCH_URL: scroll_result_page("FIRST")})
    control = RecordingControl()
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    adapter = adapter_with_driver(
        tmp_path, driver, list_timeout_seconds=2,
        monotonic=lambda: now[0], sleeper=advance,
    )
    iterator = iter(adapter.collect("Python", "上海", 13, control))
    assert next(iterator).source_job_id == "FIRST"

    with pytest.raises(ZhaopinPageLoadError, match="did not grow"):
        next(iterator)

    assert control.checkpoints == [(1, 1)]
    assert now[0] <= 2.2
    assert driver.visited_urls == [SEARCH_URL]
    assert driver.quit_called


def test_cancel_during_scroll_wait_closes_browser_without_advancing_checkpoint(
    tmp_path: Path,
) -> None:
    driver = FakeDriver({SEARCH_URL: scroll_result_page("FIRST")})
    control = RecordingControl()

    def cancel(_seconds: float) -> None:
        control._stop_on_check = control.control_checks + 1

    adapter = adapter_with_driver(tmp_path, driver, list_timeout_seconds=5, sleeper=cancel)
    iterator = iter(adapter.collect("Python", "上海", 13, control))
    assert next(iterator).source_job_id == "FIRST"

    with pytest.raises(CollectionStopped):
        next(iterator)

    assert control.checkpoints == [(1, 1)]
    assert driver.scroll_calls == 1
    assert driver.quit_called


def test_resume_replays_multiple_scroll_batches_without_reemitting_completed_jobs(
    tmp_path: Path,
) -> None:
    driver = FakeDriver(
        {SEARCH_URL: scroll_result_page("FIRST")},
        scroll_pages=[
            scroll_result_page("FIRST", "SECOND"),
            scroll_result_page("FIRST", "SECOND", "LAST", exhausted=True),
        ],
    )
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect(
        "Python", "上海", 13, control, start_page=3, initial_processed_count=28,
    ))

    assert [(r.page, r.source_job_id) for r in records] == [(3, "LAST")]
    assert control.checkpoints == [(3, 29)]
    assert driver.scroll_calls == 2
    assert driver.visited_urls == [SEARCH_URL]


def test_resume_past_source_end_returns_without_repeated_records(tmp_path: Path) -> None:
    driver = FakeDriver({SEARCH_URL: scroll_result_page("FIRST", exhausted=True)})
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect(
        "Python", "上海", 13, control, start_page=3, initial_processed_count=28,
    ))

    assert records == []
    assert control.checkpoints == []
    assert driver.scroll_calls == 0


def test_initial_navigation_timeout_cannot_reuse_a_previous_search(tmp_path: Path) -> None:
    driver = _DetailTimeoutDriver({}, failing_url=SEARCH_URL)
    driver.replace_current_page(scroll_result_page("OLD"), url=SEARCH_URL + "&kw=old")
    control = RecordingControl()

    with pytest.raises(ZhaopinPageLoadError, match="navigation failed"):
        list(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 13, control))

    assert control.checkpoints == []
    assert driver.quit_called


def test_adapter_satisfies_shared_source_protocol(tmp_path: Path) -> None:
    adapter: SourceAdapter = adapter_with_driver(tmp_path, FakeDriver({}))

    assert adapter.source is SourceCode.ZHAOPIN


def collect_summary_panel(tmp_path: Path, panel: FakeElement):
    title = "高薪办公室电话销售+五险一金+双休"
    panel._children[".//span[contains(@class, 'job-detail-summary__title-text')]"] = (
        FakeElement(title)
    )
    card = FakeElement(
        attributes={"data-position-id": "CC145756070J40951775812.htm"},
        children={ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement(title)},
    )
    driver = FakeDriver({})
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=%E9%94%80%E5%94%AE"
    driver._pages[search_url] = FakeElement(child_lists={
        ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
        ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
        ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [panel],
    })
    records = adapter_with_driver(tmp_path, driver).collect("销售", "上海", 1, RecordingControl())
    return list(records)[0]


def test_supplied_split_summary_preserves_location_headcount_and_publication(
    tmp_path: Path,
) -> None:
    panel = FakeElement(
        text="10000人以上 · 保险\n54分钟前回复\n今日回复50+次\n7107个在招职位",
        children={
            ".//div[contains(@class, 'job-detail-address__bubble')]": FakeElement(
                "湛江霞山区恒福·时代中心19层"
            ),
            ".//ul[contains(@class, 'job-detail-summary__tags')]"
            "/li[.//img[contains(@src, '/ic-address.')]]/span": FakeElement("湛江·霞山区"),
            ".//ul[contains(@class, 'job-detail-summary__tags')]"
            "/li[.//img[contains(@src, '/ic-renshu.')]]/span": FakeElement("招3人"),
            ".//ul[contains(@class, 'job-detail-summary__tags')]"
            "/li[.//img[contains(@src, '/ic-time.')]]/span": FakeElement("昨日发布"),
        },
        child_lists={ZhaopinSourceAdapter.SUMMARY_TAGS_XPATH: [
            # Reordered metadata must not turn a time/count into the location.
            FakeElement("昨日发布"), FakeElement("招3人"), FakeElement("学历不限"),
            FakeElement("经验不限"), FakeElement("湛江·霞山区"),
        ]},
    )
    record = collect_summary_panel(tmp_path, panel)
    assert record.fields.location_text == "湛江·霞山区"
    assert record.fields.address_text == "湛江霞山区恒福·时代中心19层"
    assert record.region == "上海"  # Query scope cannot substitute for source facts.
    assert record.fields.hiring_text == "招3人"
    assert record.fields.hiring_count == 3
    assert record.fields.publish_time_text == "昨日发布"
    assert record.fields.published_date == date(2026, 9, 17)
    assert record.fields.published_at is None
    assert record.fields.experience_text == "经验不限"
    assert record.fields.degree_text == "学历不限"


def test_summary_missing_facts_does_not_read_company_or_recruiter_metrics(tmp_path: Path) -> None:
    record = collect_summary_panel(tmp_path, FakeElement(
        text="10000人以上\n54分钟前回复\n今日回复50+次\n7107个在招职位",
        children={".//span[contains(@class, 'job-detail-summary__salary')]": FakeElement("5000元")},
    ))
    assert record.fields.hiring_text is None
    assert record.fields.hiring_count is None
    assert record.fields.publish_time_text is None
    assert record.fields.published_date is None
    assert record.fields.location_text is None


def test_partial_structured_panel_fills_labeled_summary_fields(tmp_path: Path) -> None:
    record = collect_summary_panel(tmp_path, FakeElement(
        text="岗位所在地：湛江·霞山区\n招聘人数\n若干人\n发布时间：昨日发布\n职位描述\n招聘人数：99人",
        children={".//span[contains(@class, 'job-detail-summary__salary')]": FakeElement("5000元")},
    ))
    assert record.fields.location_text == "湛江·霞山区"
    assert record.fields.hiring_text == "若干人"
    assert record.fields.hiring_count is None
    assert record.fields.published_date == date(2026, 9, 17)


def test_listing_location_joins_all_location_spans(tmp_path: Path) -> None:
    card = FakeElement(
        attributes={"data-position-id": "LOCATION"},
        children={ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("销售")},
        child_lists={ZhaopinSourceAdapter.JOB_CARD_LOCATION_XPATH: [
            FakeElement("湛江"), FakeElement("霞山区"), FakeElement("人民大道"),
        ]},
    )
    listing = adapter_with_driver(tmp_path, FakeDriver({}))._parse_listing(card)
    assert listing is not None
    assert listing.location_text == "湛江 霞山区 人民大道"


def test_split_panel_waits_for_matching_job_id_even_when_titles_are_identical(
    tmp_path: Path,
) -> None:
    title = "Python 开发工程师"
    title_xpath = ".//span[contains(@class, 'job-detail-summary__title-text')]"

    def panel(job_id: str, count: str) -> FakeElement:
        return FakeElement(
            children={
                title_xpath: FakeElement(title),
                ZhaopinSourceAdapter.DETAIL_LINK_XPATH: FakeElement(
                    attributes={"href": f"https://www.zhaopin.com/jobdetail/{job_id}"}
                ),
            },
            child_lists={ZhaopinSourceAdapter.SUMMARY_TAGS_XPATH: [FakeElement(count)]},
        )

    card = FakeElement(
        attributes={"data-position-id": "TARGET"},
        children={ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement(title)},
    )
    page = FakeElement(child_lists={
        ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
        ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
        ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [panel("PREVIOUS", "招99人")],
    })
    driver = FakeDriver({"https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python": page})

    def switch_panel(_seconds: float) -> None:
        page._child_lists[ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH] = [
            panel("TARGET.htm", "招3人")
        ]

    adapter = adapter_with_driver(tmp_path, driver, detail_timeout_seconds=1, sleeper=switch_panel)
    record = list(adapter.collect("Python", "上海", 1, RecordingControl()))[0]
    assert record.fields.hiring_count == 3


def test_collect_maps_listing_and_detail_to_parsed_record(tmp_path: Path) -> None:
    listing_url = "http://jobs.zhaopin.com/jobdetail/CC123.htm?ref=list#position"
    normalized_url = "https://jobs.zhaopin.com/jobdetail/CC123.htm?ref=list"
    first_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver(
        {
            first_page_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)],
                    ZhaopinSourceAdapter.END_OF_RESULTS_XPATH: [FakeElement("没有更多数据了")],
                }
            ),
            normalized_url: detail_page(),
        }
    )
    control = RecordingControl()
    adapter = adapter_with_driver(tmp_path, driver)

    records = list(adapter.collect("Python", "上海", 2, control))

    assert len(records) == 1
    record = records[0]
    assert record.source is SourceCode.ZHAOPIN
    assert record.source_job_id == "CC123.htm"
    assert str(record.source_url) == normalized_url
    assert record.keyword == "Python"
    assert record.region == "上海"
    assert record.page == 1
    assert record.collected_at == COLLECTED_AT
    assert record.payload_hash == calculate_payload_hash(record.fields)
    assert record.fields.model_dump() == {
        "title": "Python 开发工程师",
        "company_name": "示例科技",
        "address_text": "上海市浦东新区示例路 1 号",
        "salary_text": "20K-30K",
        "experience_text": "3-5年",
        "degree_text": "本科",
        "hiring_text": "招 2 人",
        "hiring_count": 2,
        "location_text": "上海-浦东新区",
        "description": "负责平台服务开发与维护。",
        "skills_text": "Python, PostgreSQL",
        "job_responsibilities_text": None,
        "job_requirements_text": None,
        "qualifications_text": None,
        "other_matters_text": None,
        "company_industry_text": "互联网",
        "company_scale_text": "1000-9999人",
        "company_financing_text": "已上市",
        "job_tags_text": "五险一金, 周末双休",
    }
    assert control.checkpoints == [(1, 1)]
    assert driver.visited_urls == [first_page_url, normalized_url]
    assert driver.scroll_calls == 0
    assert driver.temporary_tabs == 1
    assert driver.quit_called is True


def test_collect_resumes_from_next_page_with_cumulative_count(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    completed_url = "https://jobs.zhaopin.com/jobdetail/COMPLETED"
    next_url = "https://jobs.zhaopin.com/jobdetail/NEXT"
    driver = FakeDriver(
        {
            search_url: FakeElement(child_lists={
                ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(completed_url)]
            }),
            next_url: detail_page(),
        },
        scroll_pages=[FakeElement(child_lists={
            ZhaopinSourceAdapter.LIST_ITEM_XPATH: [
                listing_item(completed_url), listing_item(next_url),
            ],
            ZhaopinSourceAdapter.END_OF_RESULTS_XPATH: [FakeElement("没有更多数据了")],
        })],
    )
    control = RecordingControl()

    records = list(
        adapter_with_driver(tmp_path, driver).collect(
            "Python", "上海", 2, control,
            start_page=2,
            initial_processed_count=28,
        )
    )

    assert [r.source_job_id for r in records] == ["NEXT"]
    assert [r.page for r in records] == [2]
    assert driver.visited_urls == [search_url, next_url]
    assert driver.scroll_calls == 1
    assert control.checkpoints == [(2, 29)]


def test_collect_scrolls_past_repeated_cards_without_emitting_them_again(
    tmp_path: Path,
) -> None:
    first_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    repeated_url = "https://jobs.zhaopin.com/jobdetail/REPEATED"
    later_url = "https://jobs.zhaopin.com/jobdetail/LATER"
    driver = FakeDriver(
        {
            first_page_url: FakeElement(
                child_lists={ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(repeated_url)]}
            ),
            ZhaopinSourceAdapter.normalize_job_url(repeated_url): detail_page(),
            ZhaopinSourceAdapter.normalize_job_url(later_url): detail_page(),
        },
        scroll_pages=[
            FakeElement(child_lists={
                ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(repeated_url)],
            }),
            FakeElement(child_lists={
                ZhaopinSourceAdapter.LIST_ITEM_XPATH: [
                    listing_item(repeated_url), listing_item(later_url),
                ],
                ZhaopinSourceAdapter.END_OF_RESULTS_XPATH: [FakeElement("没有更多数据了")],
            }),
        ],
    )
    control = RecordingControl()

    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    adapter = adapter_with_driver(
        tmp_path, driver, list_timeout_seconds=3,
        monotonic=lambda: now[0], sleeper=advance,
    )
    records = list(adapter.collect("Python", "上海", 4, control))

    assert [record.source_job_id for record in records] == ["REPEATED", "LATER"]
    assert [record.page for record in records] == [1, 2]
    assert control.checkpoints == [(1, 1), (2, 2)]
    assert driver.scroll_calls == 2
    assert driver.visited_urls == [
        first_page_url,
        ZhaopinSourceAdapter.normalize_job_url(repeated_url),
        ZhaopinSourceAdapter.normalize_job_url(later_url),
    ]


def test_collect_does_not_open_browser_after_last_page_checkpoint(tmp_path: Path) -> None:
    driver = FakeDriver({})
    adapter = adapter_with_driver(tmp_path, driver)

    assert list(
        adapter.collect(
            "Python", "上海", 2, RecordingControl(),
            start_page=3,
            initial_processed_count=28,
        )
    ) == []
    assert driver.visited_urls == []


def test_new_search_page_falls_back_to_job_detail_links(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/NEW-DOM"
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_LINK_XPATH: [
                        FakeElement("Python 后端工程师", attributes={"href": listing_url})
                    ]
                }
            ),
            listing_url: detail_page(),
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert records[0].source_job_id == "NEW-DOM"
    assert records[0].fields.title == "Python 后端工程师"
    assert driver.visited_urls == [search_url, listing_url]


def test_split_search_layout_ignores_detail_links_outside_job_list_panel(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listed_url = "https://www.zhaopin.com/jobdetail/LISTED"
    noise_url = (
        "https://www.zhaopin.com/jobdetail/CCL1480117890J40848681905.htm"
        "?srccode=401901&data_identity=f0e8449c419f46e49abbd0c1c22daa8b"
    )
    listed_link = FakeElement("Python 平台工程师", attributes={"href": listed_url})
    noise_link = FakeElement("推荐岗位", attributes={"href": noise_url})
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_LIST_LINK_XPATH: [listed_link],
                    ZhaopinSourceAdapter.LIST_LINK_XPATH: [noise_link],
                }
            )
        }
    )
    driver.get(search_url)

    listings = adapter_with_driver(tmp_path, driver)._listing_elements(driver)

    assert listings == [listed_link]


def test_new_card_wrapper_can_fall_back_to_nested_detail_link(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/NEW-WRAPPER"
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATHS[2]: [FakeElement()],
                    ZhaopinSourceAdapter.LIST_LINK_XPATH: [
                        FakeElement("Python 测试工程师", attributes={"href": listing_url})
                    ],
                }
            ),
            listing_url: detail_page(),
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert records[0].source_job_id == "NEW-WRAPPER"


def test_split_search_layout_does_not_click_detail_link_without_card(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/SPLIT-PANEL"
    clicked = False

    def mark_clicked() -> None:
        nonlocal clicked
        clicked = True

    detail_panel = detail_page()
    listing_link = FakeElement(
        "Python 平台工程师",
        attributes={"href": listing_url},
        on_click=mark_clicked,
    )
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [detail_panel],
                    ZhaopinSourceAdapter.JOB_LIST_LINK_XPATH: [listing_link],
                }
            )
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert records[0].source_job_id == "SPLIT-PANEL"
    assert records[0].fields.description is None
    assert clicked is False
    assert driver.visited_urls == [search_url]


def test_split_search_layout_selects_card_without_opening_detail_link(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/SPLIT-CARD?srccode=401901"
    clicks: list[str] = []
    link = FakeElement(
        "Python 平台工程师",
        attributes={"href": listing_url},
        on_click=lambda: clicks.append("link"),
    )
    card = FakeElement(
        attributes={"data-position-id": "SPLIT-CARD"},
        on_click=lambda: clicks.append("card"),
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 平台工程师"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("20K-30K"),
        },
    )
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [detail_page()],
                    ZhaopinSourceAdapter.JOB_LIST_LINK_XPATH: [link],
                    ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
                }
            )
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert clicks == ["card"]
    assert len(records) == 1
    assert records[0].source_job_id == "SPLIT-CARD"
    assert records[0].fields.description == "负责平台服务开发与维护。"
    assert driver.visited_urls == [search_url]


def test_split_search_layout_waits_for_detail_panel_after_card_selection(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    card = FakeElement(
        attributes={"data-position-id": "DELAYED-PANEL"},
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 平台工程师"),
        },
    )
    page = FakeElement(
        child_lists={
            ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
            ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
        }
    )
    card._on_click = lambda: page._child_lists.__setitem__(
        ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH, [detail_page()]
    )
    driver = FakeDriver({search_url: page})

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert records[0].fields.description == "负责平台服务开发与维护。"
    assert driver.visited_urls == [search_url]


def test_stale_listing_card_does_not_abort_split_panel_collection(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    clicks: list[str] = []
    stale_card = StaleFakeElement("渲染中的旧卡片", attributes={"data-position-id": "OLD"})
    fresh_card = FakeElement(
        attributes={"data-position-id": "FRESH"},
        on_click=lambda: clicks.append("fresh"),
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 平台工程师"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("20K-30K"),
        },
    )
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [detail_page()],
                    ZhaopinSourceAdapter.JOB_CARD_XPATH: [stale_card, fresh_card],
                }
            )
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert clicks == ["fresh"]
    assert len(records) == 1
    assert records[0].source_job_id == "FRESH"
    assert records[0].fields.description == "负责平台服务开发与维护。"
    assert driver.visited_urls == [search_url]


def test_all_stale_cards_skip_selection_without_raising(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    page = FakeElement(
        child_lists={
            ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
            ZhaopinSourceAdapter.JOB_CARD_XPATH: [FakeElement()],
        }
    )
    driver = FakeDriver({search_url: page})
    driver.get(search_url)
    adapter = adapter_with_driver(tmp_path, driver)
    listing = adapter._parse_listing(
        FakeElement(
            attributes={"data-position-id": "STALE"},
            children={
                ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 平台工程师"),
            },
        )
    )
    assert listing is not None
    page._child_lists[ZhaopinSourceAdapter.JOB_CARD_XPATH] = [
        StaleFakeElement(attributes={"data-position-id": "STALE"})
    ]

    # The re-rendered list is retried and then skipped instead of aborting.
    assert adapter._select_listing_card(driver, listing, "STALE") is False


def test_current_split_dom_parses_job_card_and_company_meta_without_legacy_classes(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    clicked = False

    def mark_clicked() -> None:
        nonlocal clicked
        clicked = True

    card = FakeElement(
        attributes={"data-position-id": "POSITION-42"},
        on_click=mark_clicked,
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("python开发工程师"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("9000-13000元"),
            ZhaopinSourceAdapter.JOB_CARD_COMPANY_XPATH: FakeElement(
                "西安软玥信息技术有限公司"
            ),
            ZhaopinSourceAdapter.JOB_CARD_LOCATION_XPATH: FakeElement("西安 雁塔 丈八沟"),
        },
        child_lists={
            ZhaopinSourceAdapter.JOB_CARD_SKILL_XPATH: [
                FakeElement("本科"),
                FakeElement("1-3年"),
                FakeElement("Django"),
                FakeElement("Flask"),
            ]
        },
    )
    detail_panel = FakeElement(
        child_lists={
            ".//span[contains(@class, 'job-detail-summary__title-text')]": [
                FakeElement("python开发工程师")
            ],
            ".//span[contains(@class, 'job-detail-summary__salary')]": [
                FakeElement("9000-13000元")
            ],
            ".//ul[contains(@class, 'job-detail-summary__tags')]//li": [
                FakeElement("西安·雁塔区"),
                FakeElement("1-3年"),
                FakeElement("本科"),
            ],
            ".//div[contains(@class, 'job-description__tags')]"
            "//span[contains(@class, 'job-description__tag')]": [
                FakeElement("Django"),
                FakeElement("Flask"),
            ],
        },
        children={
            ".//span[contains(@class, 'job-detail-summary__title-text')]": FakeElement(
                "python开发工程师"
            ),
            ".//div[contains(@class, 'job-description__content')]": FakeElement(
                "工作职责\n参与后端开发"
            ),
            ".//div[contains(@class, 'job-detail-address__bubble')]": FakeElement(
                "西安雁塔区和发智能大厦B座"
            ),
            ".//*[contains(@class, 'job-detail-summary__company-meta')]": FakeElement(
                "/已上市 · 10000人以上 · 软件/IT服务、软件/IT服务、人工智能"
            ),
        },
    )
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [detail_panel],
                    ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
                }
            )
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert clicked is True
    assert driver.visited_urls == [search_url]
    assert len(records) == 1
    assert records[0].source_job_id == "POSITION-42"
    assert records[0].fields.title == "python开发工程师"
    assert records[0].fields.salary_text == "9000-13000元"
    assert records[0].fields.experience_text == "1-3年"
    assert records[0].fields.degree_text == "本科"
    assert records[0].fields.address_text == "西安雁塔区和发智能大厦B座"
    assert records[0].fields.skills_text == "Django, Flask"
    assert records[0].fields.job_responsibilities_text == "参与后端开发"
    assert records[0].fields.job_requirements_text is None
    assert records[0].fields.qualifications_text is None
    assert records[0].fields.other_matters_text is None
    assert records[0].fields.company_financing_text == "已上市"
    assert records[0].fields.company_scale_text == "10000人以上"
    assert records[0].fields.company_industry_text == "软件/IT服务、软件/IT服务、人工智能"


def test_null_engine_text_does_not_break_card_identity(tmp_path: Path) -> None:
    card = FakeElement(
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 后端工程师"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("9000-13000元"),
        },
        child_lists={
            ZhaopinSourceAdapter.JOB_CARD_SKILL_XPATH: [NoneTextFakeElement()],
        },
    )

    listing = adapter_with_driver(tmp_path, FakeDriver({}))._parse_listing(card)

    assert listing is not None
    assert listing.title == "Python 后端工程师"
    assert listing.source_url.startswith("https://www.zhaopin.com/jobdetail/card-")
    assert listing.job_tags_text == ""


def test_current_job_card_without_href_or_position_id_gets_stable_identity(
    tmp_path: Path,
) -> None:
    card = FakeElement(
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 后端工程师"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("9000-13000元"),
        }
    )

    listing = adapter_with_driver(tmp_path, FakeDriver({}))._parse_listing(card)

    assert listing is not None
    assert listing.source_url.startswith("https://www.zhaopin.com/jobdetail/card-")


def test_split_detail_panel_parses_labeled_text_without_legacy_detail_classes(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/SPLIT-TEXT"
    panel = FakeElement(
        text=(
            "Python 数据工程师\n"
            "薪资：25K-35K\n"
            "经验要求：3-5年\n"
            "学历：本科\n"
            "工作地点：上海\n"
            "招聘人数：招 2 人\n"
            "职位描述\n负责数据平台建设\n"
            "任职要求\nPython\nSQL"
        )
    )
    link = FakeElement("Python 数据工程师", attributes={"href": listing_url})
    card = FakeElement(
        attributes={"data-position-id": "SPLIT-TEXT"},
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("Python 数据工程师"),
        },
    )
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
                    ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [panel],
                    ZhaopinSourceAdapter.JOB_LIST_LINK_XPATH: [link],
                    ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
                }
            )
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert records[0].fields.salary_text == "25K-35K"
    assert records[0].fields.address_text == "上海"
    assert records[0].fields.hiring_text == "招聘人数：招 2 人"
    assert records[0].fields.description == (
        "职位描述\n负责数据平台建设\n任职要求\nPython\nSQL"
    )
    assert records[0].fields.skills_text == "Python, SQL"


def test_new_search_page_accepts_text_only_empty_marker(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=ppcc"
    driver = FakeDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.EMPTY_TEXT_XPATH: [FakeElement("暂无相关职位")]
                }
            )
        }
    )

    adapter = adapter_with_driver(tmp_path, driver)
    control = RecordingControl()
    with pytest.raises(ZhaopinNoResults):
        list(adapter.collect("ppcc", "上海", 1, control))
    assert control.checkpoints == []
    adapter.close()
    assert driver.quit_called is True


def test_detail_timeout_keeps_valid_listing_facts(tmp_path: Path) -> None:
    listing_url = "https://jobs.zhaopin.com/jobdetail/PARTIAL"
    first_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver(
        {
            first_page_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]
                }
            ),
            listing_url: FakeElement(),
        }
    )
    control = RecordingControl()

    records = list(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, control))

    assert len(records) == 1
    assert records[0].fields.title == "Python 开发工程师"
    assert records[0].fields.address_text == "上海-浦东新区"
    assert records[0].fields.description is None
    assert control.checkpoints == [(1, 1)]
    assert driver.quit_called is True


def test_control_exception_closes_browser_before_detail_navigation(tmp_path: Path) -> None:
    listing_url = "https://jobs.zhaopin.com/jobdetail/STOPPED"
    first_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver(
        {
            first_page_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]
                }
            )
        }
    )

    with pytest.raises(CollectionStopped):
        list(
            adapter_with_driver(tmp_path, driver).collect(
                "Python", "上海", 1, RecordingControl(stop_on_check=2)
            )
        )

    assert driver.visited_urls == [first_page_url]
    assert driver.quit_called is True


def test_control_after_detail_keeps_current_record_and_stops_next_page(
    tmp_path: Path,
) -> None:
    listing_url = "https://jobs.zhaopin.com/jobdetail/FINISHED"
    first_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    second_page_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python&page=2"
    driver = FakeDriver(
        {
            first_page_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]
                }
            ),
            listing_url: detail_page(),
            second_page_url: FakeElement(
                child_lists={ZhaopinSourceAdapter.EMPTY_XPATH: [FakeElement()]}
            ),
        }
    )
    control = RecordingControl(stop_on_check=3)
    iterator = iter(adapter_with_driver(tmp_path, driver).collect("Python", "上海", 2, control))
    records = [next(iterator)]

    with pytest.raises(CollectionStopped):
        next(iterator)

    assert len(records) == 1
    assert records[0].source_job_id == "FINISHED"
    assert control.checkpoints == [(1, 1)]
    assert driver.visited_urls == [first_page_url, listing_url]
    assert driver.quit_called is True


def test_job_url_normalization_rejects_external_or_unsafe_targets() -> None:
    assert (
        ZhaopinSourceAdapter.normalize_job_url(
            "http://jobs.zhaopin.com:80/jobdetail/ABC?positionId=ABC#fragment"
        )
        == "https://jobs.zhaopin.com/jobdetail/ABC?positionId=ABC"
    )
    assert (
        ZhaopinSourceAdapter.normalize_job_url("/jobdetail/RELATIVE")
        == "https://www.zhaopin.com/jobdetail/RELATIVE"
    )
    assert ZhaopinSourceAdapter.normalize_job_url("https://evilzhaopin.com/job/1") is None
    assert ZhaopinSourceAdapter.normalize_job_url("https://zhaopin.com.evil.test/job/1") is None
    assert ZhaopinSourceAdapter.normalize_job_url("https://user@zhaopin.com/job/1") is None
    assert ZhaopinSourceAdapter.normalize_job_url("https://zhaopin.com:8443/job/1") is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://jobs.zhaopin.com/jobdetail/CC123.htm", "CC123.htm"),
        ("https://sou.zhaopin.com/?positionId=ABC%201", "ABC 1"),
        ("https://sou.zhaopin.com/?other=value", None),
    ],
)
def test_source_job_id_extraction(url: str, expected: str | None) -> None:
    assert ZhaopinSourceAdapter.extract_source_job_id(url) == expected


def test_search_url_uses_only_injected_verified_city_codes(tmp_path: Path) -> None:
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        city_codes={"上海": "538", "西安": "854", "西安市": "854", "云南": "554"},
        driver_factory=lambda _config: FakeDriver({}),
    )

    assert (
        adapter.build_search_url("Python 开发", " 上海 ", 3)
        == "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python+%E5%BC%80%E5%8F%91"
    )
    assert (
        adapter.build_search_url("Java", "西安市", 1)
        == "https://www.zhaopin.com/jobs?jl=854&pageMode=search&kw=Java"
    )
    assert (
        adapter.build_search_url("Java", "上海市", 1)
        == "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Java"
    )
    assert (
        adapter.build_search_url("Java", " 云南省 ", 1)
        == "https://www.zhaopin.com/jobs?jl=554&pageMode=search&kw=Java"
    )
    assert (
        adapter.build_search_url("Java", "", 1)
        == "https://www.zhaopin.com/jobs?pageMode=search&kw=Java"
    )
    with pytest.raises(UnsupportedZhaopinRegion):
        adapter.build_search_url("Python", "不存在市", 1)

    with pytest.raises(ValueError):
        ZhaopinSourceAdapter(
            ZhaopinBrowserConfig(profile_directory=tmp_path / "invalid-city-code"),
            city_codes={"上海": "538&kw=override"},
        )


@pytest.mark.parametrize(
    ("region", "city_code"),
    [
        ("青岛", "703"),
        ("青岛市", "703"),
        ("贵阳", "822"),
        ("贵阳市", "822"),
        ("宁波", "654"),
        ("宁波市", "654"),
        ("合肥", "664"),
        ("合肥市", "664"),
        ("无锡", "636"),
        ("无锡市", "636"),
        ("南昌", "691"),
        ("南昌市", "691"),
        ("南宁", "785"),
        ("南宁市", "785"),
        ("东莞", "779"),
        ("东莞市", "779"),
        ("昆明", "831"),
        ("昆明市", "831"),
        ("云南", "554"),
        ("云南省", "554"),
        ("温州", "655"),
        ("温州市", "655"),
        ("常州", "638"),
        ("常州市", "638"),
        ("南通", "641"),
        ("南通市", "641"),
        ("中山", "780"),
        ("中山市", "780"),
        ("惠州", "773"),
        ("惠州市", "773"),
        ("湛江", "770"),
        ("湛江市", "770"),
    ],
)
def test_search_url_uses_default_city_codes(
    tmp_path: Path, region: str, city_code: str
) -> None:
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        driver_factory=lambda _config: FakeDriver({}),
    )

    assert (
        adapter.build_search_url("无人机", region, 1)
        == f"https://www.zhaopin.com/jobs?jl={city_code}&pageMode=search&kw=%E6%97%A0%E4%BA%BA%E6%9C%BA"
    )


def test_external_city_code_file_overrides_bundled_mapping(tmp_path: Path) -> None:
    config_file = tmp_path / "city_codes.json"
    config_file.write_text('{"无锡": "999"}', encoding="utf-8")

    codes = load_city_codes(config_file)
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        city_codes=codes,
        driver_factory=lambda _config: FakeDriver({}),
    )

    assert codes == {"无锡": "999", "无锡市": "999"}
    assert "jl=999" in adapter.build_search_url("Python", "无锡市", 1)
    with pytest.raises(UnsupportedZhaopinRegion):
        adapter.build_search_url("Python", "上海", 1)


def test_external_province_code_supports_suffixed_region(tmp_path: Path) -> None:
    config_file = tmp_path / "cite_codex.json"
    config_file.write_text('{"云南省": "554"}', encoding="utf-8")
    codes = load_city_codes(config_file)
    assert codes == {"云南": "554", "云南省": "554"}
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        city_codes=codes,
        driver_factory=lambda _config: FakeDriver({}),
    )

    assert adapter.build_search_url("酒店营销运营专员", "云南省", 1) == (
        "https://www.zhaopin.com/jobs?jl=554&pageMode=search&kw="
        "%E9%85%92%E5%BA%97%E8%90%A5%E9%94%80%E8%BF%90%E8%90%A5%E4%B8%93%E5%91%98"
    )
    with pytest.raises(UnsupportedZhaopinRegion):
        adapter.build_search_url("Python", "不存在省", 1)


def test_search_url_prefers_exact_province_mapping(tmp_path: Path) -> None:
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        city_codes={"云南": "554", "云南省": "999"},
        driver_factory=lambda _config: FakeDriver({}),
    )

    assert adapter.build_search_url("Python", "云南省", 1) == (
        "https://www.zhaopin.com/jobs?jl=999&pageMode=search&kw=Python"
    )


@pytest.mark.parametrize(
    "content",
    [
        "{}",
        '{"无锡": "636", "南通": "636"}',
        '{"无锡": "636", "无锡": "640"}',
        '{"无锡市": "636"}',
        '{"无锡": "636&kw=override"}',
        "not JSON",
    ],
)
def test_city_code_file_rejects_invalid_mapping(tmp_path: Path, content: str) -> None:
    config_file = tmp_path / "city_codes.json"
    config_file.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        load_city_codes(config_file)


def test_company_meta_supports_omitted_financing() -> None:
    assert ZhaopinSourceAdapter._parse_company_meta_values(
        ["20-99人", "财务/审计/税务"]
    ) == ("", "20-99人", "财务/审计/税务")
    assert ZhaopinSourceAdapter._parse_company_meta_values(
        ["已上市", "10000人以上", "软件/IT服务、人工智能"]
    ) == ("已上市", "10000人以上", "软件/IT服务、人工智能")


def test_description_sections_are_split_without_losing_full_text() -> None:
    description = (
        "岗位职责\n负责后端开发\n"
        "岗位要求\n熟悉 Python\n"
        "任职要求\n本科及以上\n"
        "加分项\n有爬虫经验"
    )
    sections = ZhaopinSourceAdapter._split_description_sections(description)
    assert sections == (
        "负责后端开发",
        "熟悉 Python",
        "本科及以上",
        "有爬虫经验",
    )


def test_unlabelled_numbered_description_is_preserved_as_responsibilities() -> None:
    description = "1、业绩利润达成；\n2、客户进销存管理及数据分析；"

    sections = ZhaopinSourceAdapter._split_description_sections(description)

    assert sections == (description, "", "", "")


def test_work_responsibilities_alias_is_parsed() -> None:
    sections = ZhaopinSourceAdapter._split_description_sections(
        "工作职责\n负责店铺运营\n任职资格\n大专以上"
    )

    assert sections == ("负责店铺运营", "", "大专以上", "")


def test_browser_profile_directory_is_created_and_file_path_is_rejected(
    tmp_path: Path,
) -> None:
    profile_directory = tmp_path / "profiles" / "zhaopin-primary"
    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=profile_directory),
        driver_factory=lambda _config: FakeDriver({}),
    )

    adapter.validate_browser_profile()
    assert profile_directory.is_dir()

    invalid_path = tmp_path / "not-a-directory"
    invalid_path.write_text("profile", encoding="utf-8")
    invalid_adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=invalid_path),
        driver_factory=lambda _config: FakeDriver({}),
    )
    with pytest.raises(BrowserProfileInvalid):
        invalid_adapter.validate_browser_profile()


@pytest.mark.parametrize(
    ("keyword", "region", "page_limit"),
    [
        ("", "上海", 1),
        ("Python", "上海", 0),
        ("Python", "上海", 101),
    ],
)
def test_invalid_query_is_rejected_before_starting_browser(
    tmp_path: Path, keyword: str, region: str, page_limit: int
) -> None:
    driver_started = False

    def driver_factory(_config: ZhaopinBrowserConfig) -> FakeDriver:
        nonlocal driver_started
        driver_started = True
        return FakeDriver({})

    adapter = ZhaopinSourceAdapter(
        ZhaopinBrowserConfig(profile_directory=tmp_path / "profile"),
        driver_factory=driver_factory,
    )

    with pytest.raises(ValueError):
        list(adapter.collect(keyword, region, page_limit, RecordingControl()))
    assert driver_started is False


def test_zhaopin_browser_page_limit_cannot_exceed_contract(tmp_path: Path) -> None:
    assert ZhaopinBrowserConfig(profile_directory=tmp_path).max_page_limit == 100
    with pytest.raises(ValueError, match="between 1 and 100"):
        ZhaopinBrowserConfig(profile_directory=tmp_path, max_page_limit=101)


def login_prompt_page() -> FakeElement:
    return FakeElement(
        text="登录之后再搜索",
        child_lists={
            ZhaopinSourceAdapter.LOGIN_PROMPT_XPATH: [FakeElement("登录之后再搜索")]
        },
    )


def verification_page(*, title: str = "", source: str = "") -> FakeElement:
    return FakeElement(title=title, page_source=source)


class CountingPage(FakeElement):
    """A page that records how many times its full DOM is read."""

    def __init__(self, *, title: str = "", page_source: str = "") -> None:
        super().__init__(title=title, page_source=page_source)
        self.source_reads = 0

    @property
    def page_source(self) -> str:
        self.source_reads += 1
        return super().page_source


def test_login_url_detection_covers_passport_and_login_paths(tmp_path: Path) -> None:
    adapter = adapter_with_driver(tmp_path, FakeDriver({}))
    driver = FakeDriver({})
    driver.get("https://passport.zhaopin.com/login")
    assert adapter._is_login_required(driver) is True
    driver.get("https://sou.zhaopin.com/login?next=search")
    assert adapter._is_login_required(driver) is True


def test_headless_login_detection_fails_with_stable_error(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver({search_url: login_prompt_page()})

    with pytest.raises(ZhaopinLoginRequired, match="headless"):
        list(
            adapter_with_driver(
                tmp_path,
                driver,
                headless=True,
            ).collect("Python", "上海", 1, RecordingControl())
        )


@pytest.mark.parametrize(
    "page",
    [
        verification_page(title="Security Verification"),
        verification_page(source="<div>TEOCaptchaWidget</div>"),
        verification_page(source="正在验证连接安全性"),
        verification_page(
            source=(
                "<title>Security Verification</title>"
                "<script src='https://captcha.eo.gtimg.com/TEOCaptchaWidget.js'></script>"
                "请勾选下方复选框"
            )
        ),
    ],
)
def test_headless_security_verification_detection_fails_with_stable_error(
    tmp_path: Path, page: FakeElement
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver({search_url: page})

    with pytest.raises(ZhaopinVerificationRequired, match="headless"):
        list(
            adapter_with_driver(
                tmp_path,
                driver,
                headless=True,
            ).collect("Python", "上海", 1, RecordingControl())
        )


def test_visible_login_waits_in_same_driver_and_restores_search_page(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://jobs.zhaopin.com/jobdetail/LOGIN-RESUMED"
    normal_page = FakeElement(
        child_lists={ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]}
    )
    driver = FakeDriver({search_url: login_prompt_page(), listing_url: detail_page()})
    events: list[tuple[str, str]] = []
    transitioned = False

    def sleeper(_seconds: float) -> None:
        nonlocal transitioned
        if not transitioned:
            transitioned = True
            driver.replace_current_page(normal_page, url=search_url)

    records = list(
        adapter_with_driver(
            tmp_path,
            driver,
            human_intervention_reporter=lambda state, url: events.append((state, url)),
            sleeper=sleeper,
        ).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert events == [("login_required", search_url), ("resumed", search_url)]
    assert driver.visited_urls == [search_url, listing_url]
    assert driver.quit_called is True


def test_visible_security_verification_waits_in_same_driver(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://jobs.zhaopin.com/jobdetail/VERIFICATION-RESUMED"
    normal_page = FakeElement(
        child_lists={ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]}
    )
    driver = FakeDriver(
        {search_url: verification_page(source="TEOCaptchaWidget"), listing_url: detail_page()}
    )
    events: list[tuple[str, str]] = []
    transitioned = False

    def sleeper(_seconds: float) -> None:
        nonlocal transitioned
        if not transitioned:
            transitioned = True
            driver.replace_current_page(normal_page, url=search_url)

    records = list(
        adapter_with_driver(
            tmp_path,
            driver,
            human_intervention_reporter=lambda state, url: events.append((state, url)),
            sleeper=sleeper,
        ).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert events == [("verification_required", search_url), ("resumed", search_url)]
    assert driver.visited_urls == [search_url, listing_url]


def test_control_request_aborts_human_wait_and_closes_same_browser(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver({search_url: login_prompt_page()})

    with pytest.raises(CollectionStopped):
        list(
            adapter_with_driver(tmp_path, driver).collect(
                "Python", "上海", 1, RecordingControl(stop_on_check=2)
            )
        )

    assert driver.visited_urls == [search_url]
    assert driver.quit_called is True


def test_human_intervention_timeout_is_stable_and_does_not_expose_page_data(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver({search_url: login_prompt_page()})
    clock_values = iter((0.0, 1.0))

    with pytest.raises(ZhaopinLoginTimeout, match="configured timeout"):
        list(
            adapter_with_driver(
                tmp_path,
                driver,
                human_intervention_timeout_seconds=0.5,
                human_intervention_poll_seconds=0.1,
                monotonic=lambda: next(clock_values),
            ).collect("Python", "上海", 1, RecordingControl())
        )

    assert driver.quit_called is True


def test_security_verification_timeout_is_stable(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    driver = FakeDriver({search_url: verification_page(source="TEOCaptchaWidget")})
    clock_values = iter((0.0, 1.0))

    with pytest.raises(ZhaopinVerificationTimeout, match="configured timeout"):
        list(
            adapter_with_driver(
                tmp_path,
                driver,
                human_intervention_timeout_seconds=0.5,
                human_intervention_poll_seconds=0.1,
                monotonic=lambda: next(clock_values),
            ).collect("Python", "上海", 1, RecordingControl())
        )

    assert driver.quit_called is True


def test_security_verification_reuses_clean_scan_within_url(tmp_path: Path) -> None:
    page = CountingPage(page_source="<html>ok</html>")
    driver = FakeDriver({})
    driver.replace_current_page(page, url="https://www.zhaopin.com/sou/jl538")
    adapter = adapter_with_driver(tmp_path, driver)

    assert adapter._is_security_verification(driver) is False
    assert adapter._is_security_verification(driver) is False
    assert page.source_reads == 1


def test_security_verification_title_match_skips_page_source(tmp_path: Path) -> None:
    page = CountingPage(title="Security Verification", page_source="<html></html>")
    driver = FakeDriver({})
    driver.replace_current_page(page, url="https://www.zhaopin.com/sou/jl538")
    adapter = adapter_with_driver(tmp_path, driver)

    assert adapter._is_security_verification(driver) is True
    assert page.source_reads == 0


def test_security_verification_rescans_while_challenge_present(
    tmp_path: Path,
) -> None:
    page = CountingPage(page_source="<div>TEOCaptchaWidget</div>")
    driver = FakeDriver({})
    driver.replace_current_page(page, url="https://www.zhaopin.com/sou/jl538")
    adapter = adapter_with_driver(tmp_path, driver)

    assert adapter._is_security_verification(driver) is True
    assert adapter._is_security_verification(driver) is True
    assert page.source_reads == 2


def test_security_verification_rescans_after_url_change(tmp_path: Path) -> None:
    clean = CountingPage(page_source="<html>ok</html>")
    driver = FakeDriver({})
    driver.replace_current_page(clean, url="https://www.zhaopin.com/sou/jl538")
    adapter = adapter_with_driver(tmp_path, driver)

    assert adapter._is_security_verification(driver) is False
    assert clean.source_reads == 1

    challenge = CountingPage(page_source="<div>TEOCaptchaWidget</div>")
    driver.replace_current_page(challenge, url="https://www.zhaopin.com/verify")
    assert adapter._is_security_verification(driver) is True
    assert challenge.source_reads == 1


def test_security_verification_rescans_after_interval(
    tmp_path: Path, monkeypatch
) -> None:
    import desktop_agent.source_adapters.zhaopin.adapter as adapter_module

    clock = [0.0]
    monkeypatch.setattr(
        adapter_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    page = CountingPage(page_source="<html>ok</html>")
    driver = FakeDriver({})
    driver.replace_current_page(page, url="https://www.zhaopin.com/sou/jl538")
    adapter = adapter_with_driver(tmp_path, driver)

    assert adapter._is_security_verification(driver) is False
    clock[0] = 0.5
    assert adapter._is_security_verification(driver) is False
    assert page.source_reads == 1

    clock[0] = 1.5
    assert adapter._is_security_verification(driver) is False
    assert page.source_reads == 2


def test_human_intervention_poll_interval_cannot_exceed_timeout(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        ZhaopinBrowserConfig(
            profile_directory=tmp_path / "profile",
            human_intervention_timeout_seconds=1,
            human_intervention_poll_seconds=2,
        )


def test_listing_title_comes_from_detail_link_instead_of_card_blob(
    tmp_path: Path,
) -> None:
    listing_url = "https://www.zhaopin.com/jobdetail/BLOB-CARD"
    blob = (
        "5000-6000元\n本科\n图文平台\n小红书\n知乎\n"
        "内容运营\n佛山鸿远电子商务有限公司\n佛山 高明 荷城"
    )
    card = FakeElement(
        text=blob,
        children={
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("5000-6000元"),
            ZhaopinSourceAdapter.JOB_CARD_COMPANY_XPATH: FakeElement(
                "佛山鸿远电子商务有限公司"
            ),
            ZhaopinSourceAdapter.JOB_CARD_LINK_XPATH: FakeElement(
                "内容运营", attributes={"href": listing_url}
            ),
        },
    )

    listing = adapter_with_driver(tmp_path, FakeDriver({}))._parse_listing(card)

    assert listing is not None
    assert listing.title == "内容运营"
    assert listing.source_url == listing_url


def test_listing_blob_without_title_selector_is_skipped(tmp_path: Path) -> None:
    blob = "5000-6000元\n本科\n内容运营\n佛山鸿远电子商务有限公司"
    card = FakeElement(
        text=blob,
        attributes={"data-position-id": "NO-TITLE"},
        children={
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("5000-6000元"),
        },
    )

    listing = adapter_with_driver(tmp_path, FakeDriver({}))._parse_listing(card)

    # The multi-field blob must never be recorded as the title.
    assert listing is None


def test_card_only_identity_waits_for_matching_detail_panel(tmp_path: Path) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    title_xpath = ".//span[contains(@class, 'job-detail-summary__title-text')]"
    card = FakeElement(
        children={
            ZhaopinSourceAdapter.JOB_CARD_TITLE_XPATH: FakeElement("内容运营"),
            ZhaopinSourceAdapter.JOB_CARD_SALARY_XPATH: FakeElement("5000-6000元"),
        },
    )
    stale_panel = FakeElement(
        children={
            title_xpath: FakeElement("其他岗位"),
            ".//div[contains(@class, 'job-description__content')]": FakeElement(
                "错误描述"
            ),
        },
    )
    correct_panel = FakeElement(
        children={
            title_xpath: FakeElement("内容运营"),
            ".//div[contains(@class, 'job-description__content')]": FakeElement(
                "正确描述"
            ),
        },
    )
    page = FakeElement(
        child_lists={
            ZhaopinSourceAdapter.JOB_LIST_PANEL_XPATH: [FakeElement()],
            ZhaopinSourceAdapter.JOB_CARD_XPATH: [card],
            ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH: [stale_panel],
        }
    )

    def switch_panel(_seconds: float) -> None:
        page._child_lists[ZhaopinSourceAdapter.JOB_DETAIL_PANEL_XPATH] = [
            correct_panel
        ]

    driver = FakeDriver({search_url: page})
    adapter = adapter_with_driver(
        tmp_path, driver, detail_timeout_seconds=1, sleeper=switch_panel
    )

    records = list(adapter.collect("Python", "上海", 1, RecordingControl()))

    assert len(records) == 1
    assert records[0].fields.title == "内容运营"
    assert records[0].fields.description == "正确描述"
    assert records[0].fields.description != "错误描述"


class _DetailTimeoutDriver(FakeDriver):
    def __init__(self, pages: dict[str, FakeElement], failing_url: str) -> None:
        super().__init__(pages)
        self._failing_url = failing_url

    def get(self, url: str) -> None:
        if url == self._failing_url:
            raise BrowserTimeoutError("page load timed out")
        super().get(url)


def test_legacy_detail_navigation_timeout_keeps_listing_without_stale_detail(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://jobs.zhaopin.com/jobdetail/TIMEOUT"
    driver = _DetailTimeoutDriver(
        {
            search_url: FakeElement(
                child_lists={
                    ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)]
                }
            )
        },
        failing_url=ZhaopinSourceAdapter.normalize_job_url(listing_url) or "",
    )

    records = list(
        adapter_with_driver(tmp_path, driver).collect("Python", "上海", 1, RecordingControl())
    )

    assert len(records) == 1
    assert records[0].source_job_id == "TIMEOUT"
    assert records[0].fields.title == "Python 开发工程师"
    assert records[0].fields.description is None


def test_listing_elements_dedupe_same_job_across_overlapping_xpaths(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://www.zhaopin.com/jobdetail/DUP"
    page = FakeElement(
        child_lists={
            ZhaopinSourceAdapter.LIST_ITEM_XPATH: [listing_item(listing_url)],
            "//*[contains(@class, 'joblist-box__item')]": [listing_item(listing_url)],
        }
    )
    driver = FakeDriver({search_url: page})
    driver.get(search_url)
    adapter = adapter_with_driver(tmp_path, driver)

    elements = adapter._listing_elements(driver)
    deduped = adapter._dedupe_listing_elements(elements)

    assert len(elements) == 2
    assert len(deduped) == 1


def test_empty_marker_does_not_hide_cards_that_render_after_wait(
    tmp_path: Path,
) -> None:
    search_url = "https://www.zhaopin.com/jobs?jl=538&pageMode=search&kw=Python"
    listing_url = "https://jobs.zhaopin.com/jobdetail/LATE"
    page = FakeElement(
        child_lists={ZhaopinSourceAdapter.EMPTY_XPATH: [FakeElement()]}
    )

    def reveal(_seconds: float) -> None:
        if ZhaopinSourceAdapter.LIST_ITEM_XPATH not in page._child_lists:
            page._child_lists[ZhaopinSourceAdapter.LIST_ITEM_XPATH] = [
                listing_item(listing_url)
            ]

    driver = FakeDriver(
        {
            search_url: page,
            ZhaopinSourceAdapter.normalize_job_url(listing_url): detail_page(),
        }
    )

    records = list(
        adapter_with_driver(tmp_path, driver, sleeper=reveal).collect(
            "Python", "上海", 1, RecordingControl()
        )
    )

    assert len(records) == 1
    assert records[0].source_job_id == "LATE"
