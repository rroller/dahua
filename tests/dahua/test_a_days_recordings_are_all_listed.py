"""A day's recordings are all listed, newest first (#1265).

Browsing a day in the media source showed 00:00 to 04:00 of a recorder that
held the whole day. Three assumptions about `mediaFileFind` met a device that
does not keep them:

- that a page shorter than was asked for is the last page;
- that `"Order": "Descent"` is honoured (a DHI-NVR5464 lists oldest first
  whichever is asked, measured, as does the recorder in the report);
- and so that stopping at the cap keeps the newest files.

Driven against the real DahuaRpc2Client with a session that plays a recorder
listing oldest first in pages of a chosen size.
"""

import json
import logging
import math

from custom_components.dahua import media_source as media_source_module
from custom_components.dahua import rpc2 as rpc2_module
from custom_components.dahua.rpc2 import DahuaRpc2Client


def _clip(minute):
    """One file, a minute long, `minute` minutes into the day."""
    return {
        "Channel": 0,
        "StartTime": "2026-11-30 %02d:%02d:00" % divmod(minute, 60),
        "EndTime": "2026-11-30 %02d:%02d:59" % divmod(minute, 60),
        "FilePath": "/mnt/dvr/%04d.dav" % minute,
        "Type": "dav",
        "Flags": ["Event"],
    }


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def text(self):
        return json.dumps(self._payload)


class _Recorder:
    """Lists `files` oldest first, `page_sizes` at a time, then nothing.

    A page never holds more than was asked for. Once the sizes run out the
    last one repeats, so a recorder with files left never falls silent early.

    `endless="repeating"` answers the same page for ever; `endless="new"`
    makes up a new file for every slot, for ever.
    """

    def __init__(self, files, page_sizes, endless=None):
        self.files = sorted(files, key=lambda f: f["StartTime"])
        self.page_sizes = list(page_sizes)
        self.endless = endless
        self.sent = 0
        self.calls = []

    async def post(self, url, json):  # noqa: A002 - matches aiohttp's name
        method = json["method"]
        self.calls.append((method, json.get("params")))
        if method == "mediaFileFind.factory.create":
            return _Resp({"result": 7})
        if method != "mediaFileFind.findNextFile":
            return _Resp({"result": True})
        size = (
            self.page_sizes.pop(0) if len(self.page_sizes) > 1 else self.page_sizes[0]
        )
        size = min(size, json["params"]["count"])
        if self.endless == "repeating":
            page = self.files[:size]
        elif self.endless == "new":
            page = [_clip(self.sent + i) for i in range(size)]
            self.sent += size
        else:
            page = self.files[self.sent : self.sent + size]
            self.sent += len(page)
        return _Resp({"result": True, "params": {"found": len(page), "infos": page}})

    @property
    def methods(self):
        return [method for method, _params in self.calls]


def _client(recorder):
    client = DahuaRpc2Client("u", "p", "10.0.0.1", 80, 554, recorder)
    client._session_id = "s1"
    return client


def _starts(records):
    return [record["StartTime"] for record in records]


async def test_a_short_page_is_not_the_end_of_the_day():
    """The report: pages of 100, 37 and 8, and the list stopped at the 37."""
    files = [_clip(m) for m in range(145)]
    recorder = _Recorder(files, [100, 37, 8])

    records = await _client(recorder).async_find_recordings(
        0, "2026-11-30 00:00:00", "2026-11-30 23:59:59", max_results=3000
    )

    assert len(records) == 145
    assert {r["FilePath"] for r in records} == {f["FilePath"] for f in files}


async def test_a_recorder_that_lists_oldest_first_is_returned_newest_first():
    recorder = _Recorder([_clip(m) for m in range(30)], [100])

    records = await _client(recorder).async_find_recordings(0, "s", "e")

    assert _starts(records) == sorted(_starts(records), reverse=True)
    assert records[0]["StartTime"] == "2026-11-30 00:29:00"


async def test_what_the_cap_drops_is_the_oldest():
    """Oldest first and capped while reading kept the morning and lost the
    evening. 250 files and a cap of 200: the 50 dropped are the first 50."""
    recorder = _Recorder([_clip(m) for m in range(250)], [100])

    records = await _client(recorder).async_find_recordings(
        0, "s", "e", max_results=200
    )

    assert len(records) == 200
    assert records[0]["StartTime"] == "2026-11-30 04:09:00", "the newest is kept"
    assert records[-1]["StartTime"] == "2026-11-30 00:50:00"


async def test_the_list_ends_on_the_empty_page_and_the_finder_is_torn_down():
    recorder = _Recorder(
        [_clip(m) for m in range(109)], [rpc2_module.FIND_RECORDINGS_PAGE, 37, 8]
    )

    await _client(recorder).async_find_recordings(0, "s", "e", max_results=3000)

    assert recorder.methods.count("mediaFileFind.findNextFile") == 4
    assert recorder.methods[-2:] == ["mediaFileFind.close", "mediaFileFind.destroy"]


async def test_many_short_pages_are_read_to_the_end():
    """The review of #1268: 600 files in pages of 8 is 75 pages, and a limit
    of 50 pages returned the oldest 400 with clip 599 still on the recorder."""
    recorder = _Recorder([_clip(m) for m in range(600)], [8])

    records = await _client(recorder).async_find_recordings(
        0, "s", "e", max_results=3000
    )

    assert len(records) == 600
    assert records[0]["FilePath"] == "/mnt/dvr/0599.dav"
    assert recorder.methods.count("mediaFileFind.findNextFile") == 76
    assert recorder.methods[-2:] == ["mediaFileFind.close", "mediaFileFind.destroy"]


async def test_a_recorder_that_repeats_a_page_is_stopped(caplog):
    """A device answering the same page for ever must not hold the browse, or
    the finder, for ever. The second, identical page is where it stops."""
    recorder = _Recorder([_clip(m) for m in range(30)], [100], endless="repeating")

    with caplog.at_level(logging.WARNING):
        records = await _client(recorder).async_find_recordings(
            0, "s", "e", max_results=3000
        )

    assert recorder.methods.count("mediaFileFind.findNextFile") == 2
    assert len(records) == 30
    assert recorder.methods[-2:] == ["mediaFileFind.close", "mediaFileFind.destroy"]
    said = [
        r.getMessage() for r in caplog.records if "already listed" in r.getMessage()
    ]
    assert len(said) == 1
    assert "u" != said[0] and "p" not in said[0].split(), "no credential in it"


async def test_a_recorder_that_never_runs_out_is_stopped(caplog):
    """Every page new, for ever: stopped at the file limit, once warned."""
    recorder = _Recorder([_clip(0)], [rpc2_module.FIND_RECORDINGS_PAGE], endless="new")

    with caplog.at_level(logging.WARNING):
        records = await _client(recorder).async_find_recordings(
            0, "s", "e", max_results=3000
        )

    asked = recorder.methods.count("mediaFileFind.findNextFile")
    assert asked == math.ceil(
        rpc2_module.FIND_RECORDINGS_MAX_FILES / rpc2_module.FIND_RECORDINGS_PAGE
    )
    assert len(records) == 3000
    assert recorder.methods[-2:] == ["mediaFileFind.close", "mediaFileFind.destroy"]
    said = [r.getMessage() for r in caplog.records if "still listing" in r.getMessage()]
    assert len(said) == 1


class _Pages:
    """Answers exactly `pages`, in order, then an empty page for ever."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    async def post(self, url, json):  # noqa: A002 - matches aiohttp's name
        method = json["method"]
        self.calls.append(method)
        if method == "mediaFileFind.factory.create":
            return _Resp({"result": 7})
        if method != "mediaFileFind.findNextFile":
            return _Resp({"result": True})
        page = self.pages.pop(0) if self.pages else []
        return _Resp({"result": True, "params": {"found": len(page), "infos": page}})


async def test_a_page_that_repeats_one_clip_beside_a_new_one_keeps_each_once():
    """The second review of #1268, exactly: pages [0, 1] and [1, 2], then
    nothing. With a limit of three, the three distinct clips fit, and the
    repeated 1 had pushed clip 0 out, returning [2, 1, 1]."""
    recorder = _Pages([[_clip(0), _clip(1)], [_clip(1), _clip(2)]])

    records = await _client(recorder).async_find_recordings(0, "s", "e", max_results=3)

    assert [r["FilePath"] for r in records] == [
        "/mnt/dvr/0002.dav",
        "/mnt/dvr/0001.dav",
        "/mnt/dvr/0000.dav",
    ]
    assert (
        recorder.calls.count("mediaFileFind.findNextFile") == 3
    ), "a page with one new clip is progress, so the read goes on to the end"


async def test_a_clip_listed_twice_on_one_page_is_kept_once():
    recorder = _Pages([[_clip(0), _clip(1), _clip(1)]])

    records = await _client(recorder).async_find_recordings(0, "s", "e")

    assert [r["FilePath"] for r in records] == [
        "/mnt/dvr/0001.dav",
        "/mnt/dvr/0000.dav",
    ]


async def test_repeats_do_not_spend_the_file_limit(caplog):
    """Pages of 100 that each start with the last clip of the page before:
    99 new clips a page. 4,990 distinct clips fit under the 5,000 limit,
    but counted with their repeats they are over it, and the newest were
    lost behind a "still listing" warning."""
    distinct = rpc2_module.FIND_RECORDINGS_MAX_FILES - 10
    clips = [_clip(m) for m in range(distinct)]
    pages = [clips[0:100]]
    start = 99
    while start < distinct - 1:
        pages.append(clips[start : start + 100])
        start += 99
    assert sum(len(p) for p in pages) > rpc2_module.FIND_RECORDINGS_MAX_FILES
    recorder = _Pages(pages)

    with caplog.at_level(logging.WARNING):
        records = await _client(recorder).async_find_recordings(
            0, "s", "e", max_results=distinct
        )

    assert len(records) == distinct
    assert len({r["FilePath"] for r in records}) == distinct
    assert records[0]["FilePath"] == clips[-1]["FilePath"], "the newest is kept"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_list_that_ends_in_time_says_nothing(caplog):
    recorder = _Recorder([_clip(m) for m in range(145)], [100, 37, 8])

    with caplog.at_level(logging.WARNING):
        await _client(recorder).async_find_recordings(0, "s", "e")

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_a_day_in_the_browser_asks_for_more_than_the_finders_default():
    """200 files is fewer than a camera recording a file per event makes."""
    assert media_source_module._CLIPS_PER_DAY >= 3000
    assert (
        media_source_module._CLIPS_PER_DAY <= rpc2_module.FIND_RECORDINGS_MAX_FILES
    ), "or the cap could never be reached and says nothing true"
