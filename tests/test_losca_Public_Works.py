from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import (
    ADVISORY_COMMITTEE,
    BOARD,
    CANCELLED,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import signals

from city_scrapers.spiders.losca_Public_Works import (
    LoscaPublicWorksSourceError,
    LoscaPublicWorksSpider,
)

BASE_URL = "https://dpwlacity.primegov.com"


def load_response(suffix, url):
    return file_response(
        join(dirname(__file__), "files", f"losca_Public_Works_{suffix}.json"), url=url
    )


archived_2024 = load_response(
    "2024", f"{BASE_URL}/api/v2/PublicPortal/ListArchivedMeetings?year=2024"
)
archived_2026 = load_response(
    "2026", f"{BASE_URL}/api/v2/PublicPortal/ListArchivedMeetings?year=2026"
)
upcoming = load_response(
    "upcoming", f"{BASE_URL}/api/v2/PublicPortal/ListUpcomingMeetings"
)

FROZEN_NOW = "2026-12-03"


@pytest.fixture(scope="module")
def spider():
    with freeze_time(FROZEN_NOW):
        return LoscaPublicWorksSpider()


@pytest.fixture(scope="module")
def parsed_items(spider):
    with freeze_time(FROZEN_NOW):
        return [
            item
            for response in (archived_2024, archived_2026, upcoming)
            for item in spider.parse(response)
        ]


@pytest.fixture(scope="module")
def items_by_start(parsed_items):
    starts = [item["start"] for item in parsed_items]
    assert len(starts) == len(set(starts))
    return dict(zip(starts, parsed_items))


@pytest.fixture(scope="module")
def regular(items_by_start):
    return items_by_start[datetime(2026, 1, 5, 10, 0)]


def test_start_requests(spider):
    with freeze_time(FROZEN_NOW):
        start_urls = [request.url for request in spider.start_requests()]
    assert start_urls == [
        f"{BASE_URL}/api/v2/PublicPortal/ListUpcomingMeetings",
        f"{BASE_URL}/api/v2/PublicPortal/ListArchivedMeetings?year=2024",
        f"{BASE_URL}/api/v2/PublicPortal/ListArchivedMeetings?year=2025",
        f"{BASE_URL}/api/v2/PublicPortal/ListArchivedMeetings?year=2026",
    ]


def test_count(parsed_items):
    assert len(parsed_items) == 49


def test_skips_official_notices(items_by_start):
    assert datetime(2024, 12, 23, 10) not in items_by_start


def test_skips_other_committees(spider):
    assert not spider._is_board_meeting(
        {"committeeId": 2, "title": "Canceled - CEMC Regular Meeting"}
    )


def test_title(parsed_items, regular):
    assert regular["title"] == "Board of Public Works Regular Meeting"
    assert {item["title"] for item in parsed_items} == {
        "Board of Public Works Regular Meeting",
        "Board of Public Works Management Meeting",
        "Board of Public Works Special Meeting",
        "Board of Public Works Special Management Meeting",
        "Board of Public Works Bureau Directors Meeting",
        "Community Forest Advisory Committee Regular Meeting",
        "Community Forest Advisory Committee Special Meeting",
    }


def test_description(regular):
    assert regular["description"] == ""


def test_start(parsed_items):
    assert parsed_items[0]["start"] == datetime(2024, 12, 4, 10, 0)


def test_end(regular):
    assert regular["end"] is None


def test_time_notes(regular):
    assert regular["time_notes"] == (
        "Refer to the meeting agenda for room and location details."
    )


def test_id(regular):
    assert (
        regular["id"]
        == "losca_Public_Works/202601051000/x/board_of_public_works_regular_meeting"
    )


def test_status(items_by_start, regular):
    assert regular["status"] == PASSED
    assert items_by_start[datetime(2026, 1, 30, 15)]["status"] == CANCELLED
    assert items_by_start[datetime(2026, 12, 7, 10)]["status"] == TENTATIVE


def test_location(items_by_start, regular):
    assert regular["location"] == LoscaPublicWorksSpider.city_hall
    assert (
        items_by_start[datetime(2026, 1, 9, 10)]["location"]
        == LoscaPublicWorksSpider.van_nuys_city_hall
    )
    assert items_by_start[datetime(2026, 2, 12, 10)]["location"] == {
        "name": "TBD",
        "address": "",
    }


def test_source(items_by_start, regular):
    assert regular["source"] == f"{BASE_URL}/Portal/Meeting?meetingTemplateId=12322"
    assert (
        items_by_start[datetime(2026, 12, 4, 15)]["source"]
        == "https://dpw.lacity.gov/board-public-works-meetings"
    )


def test_links(regular):
    assert regular["links"] == [
        {
            "href": f"{BASE_URL}/Portal/Meeting?meetingTemplateId=12322",
            "title": "HTML Agenda",
        },
        {
            "href": (
                f"{BASE_URL}/Public/CompiledDocument?meetingTemplateId=12324"
                "&compileOutputType=1"
            ),
            "title": "Packet",
        },
        {
            "href": f"{BASE_URL}/Portal/Meeting?meetingTemplateId=12323",
            "title": "HTML Journal",
        },
        {
            "href": (
                f"{BASE_URL}/Public/CompiledDocument?meetingTemplateId=12323"
                "&compileOutputType=1"
            ),
            "title": "Journal",
        },
        {"href": "https://youtube.com/watch?v=ztF30oNa9MI", "title": "Video"},
    ]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("**CANCELLED** BPW - Bureau Directors Meeting", "Bureau Directors Meeting"),
        ("CANCELED OFF SITE MANAGEMENT MEETING", "Management Meeting"),
        (
            "BPW - Van Nuys Special Management Meeting (Off-Site)",
            "Special Management Meeting",
        ),  # noqa
        ("Special Town Hall Meeting - CD 6", "Special Town Hall Meeting"),
        ("*CANCELLED* BPW - Regular Meeting - 1/08/2025", "Regular Meeting"),
        ("Special Meeting Agenda", "Special Meeting"),
    ],
)
def test_title_normalization(spider, raw, expected):
    item = {"committeeId": 1, "title": raw}
    assert spider._parse_title(item) == f"Board of Public Works {expected}"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Community Forest Advisory Committee (CFAC)", "Regular Meeting"),
        ("CFAC - Cancellation Notice", "Regular Meeting"),
        (
            "Community Forest Advisory Committee (CFAC) Special Agenda",
            "Special Meeting",
        ),
        (
            "Community Forest Advisory Committee (CFAC) CFAC Tree Wells Ad hoc "
            "Subcommittee Agenda",
            "Subcommittee Meeting",
        ),
    ],
)
def test_cfac_title_normalization(spider, raw, expected):
    item = {"committeeId": 3, "title": raw}
    assert spider._parse_title(item) == (
        f"Community Forest Advisory Committee {expected}"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "CANCELED OFF SITE MANAGEMENT MEETING",
        "Special Town Hall Meeting - CD 6",
        "BPW - Special TownHall (Off-Site) Meeting",
        "**REVISED**-PWLA/DWP SPECIAL JOINT MEETING",
        "Community Forest Advisory Committee (CFAC) CFAC Tree Wells Ad hoc "
        "Subcommittee Agenda",
    ],
)
def test_off_site_location(spider, raw):
    assert spider._parse_location({"title": raw}) == {"name": "TBD", "address": ""}


def test_classification(regular):
    assert regular["classification"] == BOARD


def test_cfac_meeting(items_by_start):
    cfac = items_by_start[datetime(2026, 12, 3, 13, 0)]
    assert cfac["title"] == "Community Forest Advisory Committee Regular Meeting"
    assert cfac["classification"] == ADVISORY_COMMITTEE
    assert cfac["status"] == TENTATIVE
    assert cfac["location"] == LoscaPublicWorksSpider.city_hall
    assert cfac["source"] == (
        "https://dpw.lacity.gov/commissioners-boardroom/meeting-calendar"
    )
    assert cfac["links"] == [
        {
            "href": (
                f"{BASE_URL}/Public/CompiledDocument?meetingTemplateId=14102"
                "&compileOutputType=1"
            ),
            "title": "Agenda",
        }
    ]
    assert cfac["id"] == (
        "losca_Public_Works/202612031300/x/"
        "community_forest_advisory_committee_regular_meeting"
    )


def test_all_day(parsed_items):
    assert all(item["all_day"] is False for item in parsed_items)


def test_duplicate_ids_are_skipped():
    with freeze_time(FROZEN_NOW):
        fresh_spider = LoscaPublicWorksSpider()
        assert len(list(fresh_spider.parse(upcoming))) == 6
        assert list(fresh_spider.parse(upcoming)) == []


def reported_errors(closed):
    return [
        c.kwargs["failure"].value
        for c in closed.crawler.signals.send_catch_log.call_args_list
        if c.kwargs.get("signal") is signals.spider_error
    ]


def closed_spider(failed_requests=0, rows_parsed=0, reason="finished"):
    closed = LoscaPublicWorksSpider()
    closed.crawler = MagicMock()
    closed._failed_requests = failed_requests
    closed._rows_parsed = rows_parsed
    closed._on_spider_closed(closed, reason)
    return closed


def test_blocked_run_reports_one_error():
    errors = reported_errors(closed_spider(failed_requests=2))
    assert len(errors) == 1
    assert isinstance(errors[0], LoscaPublicWorksSourceError)
    assert str(errors[0]) == (
        "losca_Public_Works (Los Angeles Board of Public Works): 2 failed "
        "request(s); 0 PrimeGov rows parsed (finish_reason=finished, meetings=0)"
    )


def test_empty_run_reports_error():
    errors = reported_errors(closed_spider())
    assert len(errors) == 1
    assert "0 PrimeGov rows parsed" in str(errors[0])


def test_healthy_run_reports_nothing():
    assert reported_errors(closed_spider(rows_parsed=10)) == []


def test_shutdown_does_not_report_empty_run():
    assert reported_errors(closed_spider(reason="shutdown")) == []
