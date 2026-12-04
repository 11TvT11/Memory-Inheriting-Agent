"""Bounded, read-only access to VLR.gg's public Valorant schedule.

The listing is rendered in the visitor's time zone and has no UTC timestamps.
For a recognized fixed-offset zone, verify the offset against one match's VLR
calendar feed before converting dates. Never trust the detail's `data-utc-ts`.
"""

import re
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from http.cookiejar import CookieJar
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

if __package__:
    from .safe_tools import ToolError, clean_output, contains_secret
else:
    from safe_tools import ToolError, clean_output, contains_secret

_ORIGIN = "https://www.vlr.gg"
_SOURCE = _ORIGIN + "/matches"
DEFAULT_DAYS, MAX_DAYS = 5, 7
MAX_PAGES, MAX_ROWS, MAX_BYTES, TIMEOUT = 3, 12, 512 * 1024, 5
_BEIJING = timezone(timedelta(hours=8))
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_DATE = re.compile(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), ([A-Za-z]+) ([0-9]{1,2}), ([0-9]{4})(?: (Today|Yesterday))?")
_CLOCK = re.compile(r"(1[0-2]|[1-9]):([0-5][0-9]) (AM|PM)")
_MATCH = re.compile(r"/([1-9][0-9]{0,8})/[a-z0-9-]{1,220}")
_EVENT = re.compile(r"/event/([1-9][0-9]{0,8})/[a-z0-9-]{1,220}(?:/[a-z0-9-]{1,100})?")
# Some abbreviations are ambiguous, so BOTH the label and independently measured
# offset must match. Do not extrapolate an offset in a daylight-saving zone.
_FIXED_ZONES = {"UTC": 0, "IST": 330, "ICT": 420, "CST": 480, "HKT": 480, "SGT": 480,
                "PHT": 480, "JST": 540, "KST": 540}
_STATUSES = {"upcoming": "upcoming", "live": "live", "ongoing": "live", "completed": "completed",
             "final": "completed", "cancelled": "cancelled", "canceled": "cancelled"}
_SLOTS = {"match-item-time": "clock", "match-item-vs-team-name": "team", "ml-status": "status",
          "match-item-event": "event", "match-item-event-series": "stage"}

SCHEDULE_TOOL = {"type": "function", "function": {
    "name": "read_schedule",
    "description": "从 VLR.gg 公开网页核实无畏契约赛程（备用来源，不查号角或历史赛果）。查看含今天的 1–7 个自然日内的公开未完赛条目；时区经核实后按北京时间，否则明确标注未核实。覆盖有限、赛程可能变动。",
    "parameters": {"type": "object", "properties": {"days": {
        "type": "integer", "minimum": 1, "maximum": MAX_DAYS, "default": DEFAULT_DAYS,
    }, "start_on": {"type": "string", "description": "可选 YYYY-MM-DD，只查从该日期起的条目；仍以今天起 days 天为总范围。用于补查号角缺少的日期。"}}, "required": [], "additionalProperties": False},
}}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(opener, url, mime="text/html"):
    request = Request(url, headers={"Accept": mime, "User-Agent": "ChatAgent-Schedule/1.0",
                                    "Cache-Control": "no-cache"})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            if response.status != 200 or response.headers.get_content_type() != mime:
                raise ToolError("VLR.gg 未返回预期的公开页面，无法核实赛程。")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ToolError("VLR.gg 页面超过读取上限，未视为完整赛程。")
        return raw.decode("utf-8-sig")
    except (OSError, HTTPException, UnicodeError):
        raise ToolError("当前无法读取 VLR.gg 公开赛程，未核实到比赛。") from None


def _now():
    return datetime.now(timezone.utc)


def _compact(text):
    return " ".join(text.split())


def _clock(text):
    match = _CLOCK.fullmatch(text)
    if match:
        return time(int(match[1]) % 12 + (12 if match[3] == "PM" else 0), int(match[2]))
    return None


def _site_date(text):
    match = _DATE.fullmatch(text)
    if match:
        try:
            return date(int(match[3]), _MONTHS.index(match[1]) + 1, int(match[2])), match[4]
        except ValueError:
            pass
    return None, None


class _Listing(HTMLParser):
    def __init__(self):
        super().__init__()
        self.valid_title = self.active = self.complete = False
        self.next = None
        self.rows = []
        self.today = self.day = self.last_day = None
        self.skipped = 0
        self._depth = 0
        self._captures = []
        self._row = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        href = attrs.get("href") or ""
        if tag == "meta" and attrs.get("property") == "og:title":
            self.valid_title = attrs.get("content") == "Valorant esports Match Schedule | VLR.gg"
        elif tag == "link" and attrs.get("rel") == "next":
            self.next = href
        elif tag == "a":
            if href == "/matches" and {"zx-tab", "is-active"}.issubset(classes):
                self.active = True
            if "match-item" in classes:
                if self._row is not None:
                    self.skipped += 1
                self._row = {"day": self.day, "path": href, "team": []}
        elif tag == "div":
            self._depth += 1
            if {"wf-label", "mod-large"}.issubset(classes) and self._row is None:
                self.day = None
                self._captures.append((self._depth, "date", []))
            elif self._row is not None:
                slot = next((_SLOTS[key] for key in classes if key in _SLOTS), None)
                if slot:
                    self._captures.append((self._depth, slot, []))

    def handle_endtag(self, tag):
        if tag == "div":
            if self._captures and self._captures[-1][0] == self._depth:
                _, slot, chunks = self._captures.pop()
                text = _compact("".join(chunks))
                if slot == "date":
                    self.day, marker = _site_date(text)
                    if self.day is not None:
                        if self.last_day is not None and self.day < self.last_day:
                            self.skipped += 1
                        self.last_day = self.day
                        if marker == "Today":
                            self.today = self.day
                elif self._row is not None:
                    if slot == "team":
                        self._row["team"].append(text)
                    else:
                        self._row[slot] = text
            self._depth -= 1
        elif tag == "a" and self._row is not None:
            row, self._row = self._row, None
            if self._captures and self._captures[-1][1] != "date":
                self._captures.clear()
                self.skipped += 1
            elif (row["day"] is None or not _MATCH.fullmatch(row["path"]) or len(row["team"]) != 2
                  or not all(row["team"]) or not row.get("event")):
                self.skipped += 1
            else:
                self.rows.append(row)
        elif tag == "html":
            self.complete = True

    def handle_data(self, data):
        if self._captures:
            self._captures[-1][2].append(data)


def _parse_listing(html):
    parser = _Listing()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        raise ToolError("VLR.gg 赛程网页结构无法识别，未视为有效赛程。") from None
    if (not (parser.valid_title and parser.active and parser.complete)
            or parser._row is not None or not parser.rows):
        raise ToolError("未能从 VLR.gg 网页核实可读赛程；这不代表没有比赛。")
    return parser


class _Reference(HTMLParser):
    def __init__(self):
        super().__init__()
        self.events, self.detail = set(), {}
        self._capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "a" and "match-header-event" in classes:
            event = _EVENT.fullmatch(attrs.get("href") or "")
            if event:
                self.events.add(event[1])
        if tag == "div" and "moment-tz-convert" in classes:
            key = attrs.get("data-moment-format")
            if key in {"h:mm A z", "dddd, MMMM D"}:
                self._capture = (key, [])

    def handle_endtag(self, tag):
        if tag == "div" and self._capture:
            key, chunks = self._capture
            self.detail[key] = _compact("".join(chunks))
            self._capture = None

    def handle_data(self, data):
        if self._capture:
            self._capture[1].append(data)


def _calendar_start(ics, match_path):
    # RFC 5545 line folding is used even in VLR's URL properties.
    lines = re.sub(r"\r?\n[ \t]", "", ics).splitlines()
    if not lines or lines[0] != "BEGIN:VCALENDAR" or lines[-1] != "END:VCALENDAR":
        return None
    urls = starts = None
    found = []
    for line in lines[1:-1]:
        if line == "BEGIN:VEVENT":
            urls, starts = [], []
        elif urls is not None:
            if line == "END:VEVENT":
                if urls == [_ORIGIN + match_path] and len(starts) == 1:
                    found.extend(starts)
                urls = starts = None
            elif line.startswith("URL:"):
                urls.append(line[4:])
            elif line.startswith("DTSTART:"):
                starts.append(line[8:])
    if len(found) != 1 or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", found[0]):
        return None
    try:
        return datetime.strptime(found[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _status(row):
    return _STATUSES.get(row.get("status", "").casefold())


def _verify_timezone(opener, rows, secret):
    row = next((row for row in rows if _status(row) == "upcoming" and _clock(row.get("clock", ""))
                and not contains_secret(row["path"], secret)), None)
    if row is None:
        return None, None
    parser = _Reference()
    parser.feed(_fetch(opener, _ORIGIN + row["path"]))
    parser.close()
    if len(parser.events) != 1:
        return None, None
    rendered_clock, _, abbreviation = parser.detail.get("h:mm A z", "").rpartition(" ")
    offset_minutes = _FIXED_ZONES.get(abbreviation)
    rendered_day = parser.detail.get("dddd, MMMM D", "").partition(", ")[2]
    if (offset_minutes is None or rendered_clock != row["clock"]
            or rendered_day != f"{_MONTHS[row['day'].month - 1]} {row['day'].day}"):
        return None, None
    source_tz = timezone(timedelta(minutes=offset_minutes), abbreviation)
    ical_url = _ORIGIN + "/event/ical/" + next(iter(parser.events))
    official_start = _calendar_start(_fetch(opener, ical_url, "text/calendar"), row["path"])
    if official_start and official_start.astimezone(source_tz).replace(tzinfo=None) == datetime.combine(row["day"], _clock(row["clock"])):
        return source_tz, {"match_url": _ORIGIN + row["path"], "calendar_url": ical_url}
    return None, None


def _page_url(page):
    return _SOURCE if page == 1 else _SOURCE + f"/?page={page}"


def read_schedule(days=DEFAULT_DAYS, start_on=None, *, secret=""):
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ToolError(f"赛程天数须为 1–{MAX_DAYS} 的整数。")
    if start_on is not None:
        try:
            if not isinstance(start_on, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start_on):
                raise ValueError
            start_on = date.fromisoformat(start_on)
        except ValueError:
            raise ToolError("补查起始日期须为有效的 YYYY-MM-DD 日期。") from None
    now = _now()
    # Keep any VLR visitor cookies local to this single call, with no redirects.
    opener = build_opener(_NoRedirect(), HTTPCookieProcessor(CookieJar()))
    first = _parse_listing(_fetch(opener, _SOURCE))
    try:
        source_tz, evidence = _verify_timezone(opener, first.rows, secret)
    except (ToolError, AssertionError, ValueError):
        source_tz, evidence = None, None

    limitations = ["仅覆盖 VLR.gg 公开赛程，不是 Riot 官方赛程，也未核实号角或已结束赛果；页面状态、暂定对阵和开赛时间可能变化。"]
    start = now.astimezone(_BEIJING).date() if source_tz else first.today
    if source_tz:
        limitations.append("使用 VLR.gg 的一条活动日历交叉核对列表时区；其他条目的时间来自列表，未逐条与活动日历或主办方核对。")
    else:
        limitations.append("未核实 VLR.gg 为本次访问显示的时区；只保留网页标注的日期时间，不得当作北京时间。")
        if start is None or abs((start - now.date()).days) > 1:
            start = None
            limitations.append("网站没有可信的 Today 日期标记，不能可靠划定日期窗口，未返回条目。")
    end = start + timedelta(days=days - 1) if start else None
    if start and start_on:
        if start_on > end:
            raise ToolError("补查起始日期超出本次近期赛程窗口。")
        start = max(start, start_on)
    if source_tz:
        # Across time zones the requested dates may overlap an adjacent site date.
        start_of_window = datetime.combine(start, time(), _BEIJING)
        end_exclusive = datetime.combine(end + timedelta(days=1), time(), _BEIJING)
        first_site_day = start_of_window.astimezone(source_tz).date()
        last_site_day = (end_exclusive.astimezone(source_tz) - timedelta(microseconds=1)).date()
    else:
        first_site_day, last_site_day = start, end

    listing, pages, rows = first, [_SOURCE], list(first.rows)
    skipped = first.skipped
    partial = not source_tz
    while last_site_day is not None and listing.next is not None and listing.last_day <= last_site_day:
        page = len(pages) + 1
        if page > MAX_PAGES or listing.next != f"/matches/?page={page}":
            partial = True
            limitations.append("已达允许读取的分页上限或出现无法核实的分页；窗口内可能还有其他比赛。")
            break
        try:
            next_listing = _parse_listing(_fetch(opener, _page_url(page)))
        except ToolError:
            partial = True
            limitations.append("后续分页未能核实；窗口内可能还有其他比赛。")
            break
        if next_listing.rows[0]["day"] < listing.last_day:
            partial = True
            limitations.append("后续分页日期不连续，已省略；窗口内可能还有其他比赛。")
            break
        listing = next_listing
        pages.append(_page_url(page))
        rows.extend(listing.rows)
        skipped += listing.skipped

    matches, seen = [], {}
    for row in rows if start else []:
        path = row["path"]
        match_id = _MATCH.fullmatch(path)[1]
        if match_id in seen:
            if row != seen[match_id]:
                skipped += 1
            continue
        seen[match_id] = row
        status = _status(row)
        if status in {"completed", "cancelled"}:
            continue
        clock = _clock(row.get("clock", ""))
        if (not clock or not status or contains_secret(path, secret)):
            if first_site_day <= row["day"] <= last_site_day:
                skipped += 1
            continue
        dt = datetime.combine(row["day"], clock)
        if source_tz:
            dt = dt.replace(tzinfo=source_tz).astimezone(_BEIJING)
        if start <= dt.date() <= end:
            matches.append((dt, {
                "start": dt.isoformat(timespec="minutes"), "status": status,
                "teams": [clean_output(team, secret, 72) for team in row["team"]],
                "event": clean_output(row["event"], secret, 120),
                "stage": clean_output(row.get("stage", ""), secret, 80), "url": _ORIGIN + path,
            }))

    count = len(matches)
    if skipped:
        partial = True
        limitations.append("有无法安全核实、缺少有效时间或分页不一致的条目，已省略。")
    if count > MAX_ROWS:
        partial = True
        limitations.append(f"最多返回 {MAX_ROWS} 条；优先保留双方队伍已知的比赛，再按开赛时间排序。")
        matches.sort(key=lambda item: (any(team.casefold() == "tbd" for team in item[1]["teams"]), item[0]))
    if not count:
        limitations.append("已核实范围内未返回比赛，不代表没有比赛。")
    return {
        "source": "VLR.gg", "source_url": _SOURCE, "pages": pages,
        "checked_at": now.isoformat(timespec="seconds"),
        "source_timezone": source_tz.tzname(None) if source_tz else None,
        "source_utc_offset_minutes": int(source_tz.utcoffset(None).total_seconds() // 60) if source_tz else None,
        "timezone": "Asia/Shanghai (UTC+08:00)" if source_tz else "VLR.gg date/time labels (timezone unverified)",
        "timezone_evidence": evidence,
        "window": {"start": start.isoformat(), "end_inclusive": end.isoformat()} if start else None,
        "matched_count": count, "partial": partial, "limitations": limitations,
        "matches": [row for _, row in sorted(matches[:MAX_ROWS], key=lambda item: item[0])],
    }
