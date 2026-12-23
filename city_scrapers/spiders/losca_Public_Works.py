import re
from datetime import datetime
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import ADVISORY_COMMITTEE, BOARD
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from scrapy import signals
from twisted.python.failure import Failure

MEETING_TYPES = [
    (re.compile(r"subcommittee", re.I), "Subcommittee Meeting"),
    (re.compile(r"bureau\s+director", re.I), "Bureau Directors Meeting"),
    (re.compile(r"town\s*hall", re.I), "Town Hall Meeting"),
    (re.compile(r"\bjoint\b", re.I), "Joint Meeting"),
    (re.compile(r"general\s+manager", re.I), "General Managers Meeting"),
    (re.compile(r"supplemental", re.I), "Supplemental Meeting"),
    (re.compile(r"management", re.I), "Management Meeting"),
]


class LoscaPublicWorksSourceError(Exception):
    """Raised at close when PrimeGov requests failed or returned no meetings."""


class LoscaPublicWorksSpider(CityScrapersSpider):
    name = "losca_Public_Works"
    agency = "Los Angeles Board of Public Works"
    timezone = "America/Los_Angeles"

    # PrimeGov's robots.txt disallows all paths, including its public API
    custom_settings = {
        "ROBOTSTXT_OBEY": False,
    }

    base_url = "https://dpwlacity.primegov.com"
    upcoming_url = f"{base_url}/api/v2/PublicPortal/ListUpcomingMeetings"
    archived_url = f"{base_url}/api/v2/PublicPortal/ListArchivedMeetings?year={{year}}"
    attachments_url = "https://dpw.lacity.gov/board-public-works-meetings"

    committees = {
        1: {
            "name": "Board of Public Works",
            "classification": BOARD,
            "source": attachments_url,
        },
        3: {
            "name": "Community Forest Advisory Committee",
            "classification": ADVISORY_COMMITTEE,
            "source": (
                "https://dpw.lacity.gov/commissioners-boardroom/meeting-calendar"
            ),
        },
    }
    years_back = 2

    city_hall = {
        "name": "City Hall",
        "address": "200 N Spring St, Los Angeles, CA 90012",
    }
    van_nuys_city_hall = {
        "name": "Van Nuys City Hall",
        "address": "14410 Sylvan St, Van Nuys, CA 91401",
    }
    tbd_location = {"name": "TBD", "address": ""}
    time_notes = "Refer to the meeting agenda for room and location details."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cutoff = self._now() - relativedelta(years=self.years_back)
        self._seen_ids = set()
        self._failed_requests = 0
        self._rows_parsed = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        urls = [self.upcoming_url] + [
            self.archived_url.format(year=year)
            for year in range(self.cutoff.year, self._now().year + 1)
        ]
        for url in urls:
            yield scrapy.Request(url, callback=self.parse, errback=self._handle_error)

    def _now(self):
        """Current local time, naive to match the parsed meeting starts."""
        return datetime.now(ZoneInfo(self.timezone)).replace(tzinfo=None)

    def parse(self, response):
        items = response.json()
        self._rows_parsed += len(items)
        for item in items:
            if not self._is_board_meeting(item):
                continue
            start = self._parse_start(item)
            if start < self.cutoff or item["id"] in self._seen_ids:
                continue
            self._seen_ids.add(item["id"])

            meeting = Meeting(
                title=self._parse_title(item),
                description="",
                classification=self._committee(item)["classification"],
                start=start,
                end=None,
                all_day=False,
                time_notes=self.time_notes,
                location=self._parse_location(item),
                links=self._parse_links(item),
                source=self._parse_source(item),
            )
            meeting["status"] = self._get_status(meeting, text=item["title"])
            meeting["id"] = self._get_id(meeting)

            self._meetings_parsed += 1
            yield meeting

    def _committee(self, item):
        return self.committees[item["committeeId"]]

    def _is_board_meeting(self, item):
        """Skip other committees, test entries and the official notices posted
        when the board isn't meeting."""
        title = item["title"].strip().lower()
        return (
            item["committeeId"] in self.committees
            and title != "test"
            and "official notice" not in title
        )

    def _parse_title(self, item):
        """Map the free-form PrimeGov title to a stable meeting type, since
        cancel/revise markers and location notes are added to it ad hoc."""
        raw = item["title"]
        meeting_type = next(
            (name for pattern, name in MEETING_TYPES if pattern.search(raw)), None
        )
        if re.search(r"\bspecial\b", raw, re.I):
            meeting_type = f"Special {meeting_type or 'Meeting'}"
        return f"{self._committee(item)['name']} {meeting_type or 'Regular Meeting'}"

    def _parse_start(self, item):
        return datetime.fromisoformat(item["dateTime"])

    def _parse_location(self, item):
        title = item["title"].lower()
        if "van nuys" in title:
            return self.van_nuys_city_hall
        if re.search(r"off[\s-]?site|town\s*hall|\bjoint\b|subcommittee", title):
            return self.tbd_location
        return self.city_hall

    def _parse_links(self, item):
        links = [
            {"href": self._document_url(doc), "title": doc["templateName"]}
            for doc in item["documentList"]
        ]
        if item.get("videoUrl"):
            links.append({"href": item["videoUrl"], "title": "Video"})
        return links

    def _document_url(self, doc):
        if doc["compileOutputType"] == 3:
            return (
                f"{self.base_url}/Portal/Meeting?meetingTemplateId={doc['templateId']}"
            )
        return (
            f"{self.base_url}/Public/CompiledDocument?meetingTemplateId="
            f"{doc['templateId']}&compileOutputType={doc['compileOutputType']}"
        )

    def _parse_source(self, item):
        """The HTML agenda is the only per-meeting page PrimeGov offers."""
        for doc in item["documentList"]:
            if (
                doc["compileOutputType"] == 3
                and "agenda" in doc["templateName"].lower()
            ):
                return self._document_url(doc)
        return self._committee(item)["source"]

    def _handle_error(self, failure):
        self._failed_requests += 1
        self.logger.warning("PrimeGov request failed: %r", failure.value)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run so a blocked or empty run doesn't finish
        as a quiet success."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._rows_parsed == 0:
            problems.append("0 PrimeGov rows parsed")
        if not problems:
            return
        self._report_error(
            LoscaPublicWorksSourceError(
                f"{self.name} ({self.agency}): {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report the way Scrapy reports callback errors, so the
        spider_error signal reaches Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
