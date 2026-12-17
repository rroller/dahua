"""A search that is accepted and then brings nothing leaves a line (#1283).

An IPC-HFW2441S-S-0280B refuses a page of more than 64 files with a bare
`result: false`, which reads exactly like the end of the list. Every day showed
"No items" with nothing in the log, and it took @Masterz69's own experiments to
find out why. The line says the search was accepted, that no files came, and how
many were asked for. It changes nothing about what is returned.
"""

import logging

import pytest

from custom_components.dahua import rpc2 as rpc2_module
from custom_components.dahua.rpc2 import (
    NO_RECORDINGS_CODE,
    DahuaRpc2Client,
    Rpc2MethodRefused,
)

from .test_rpc2_find_recordings import R1, _Session

LINE = (
    "http://10.0.0.1:80 accepted the recordings search for channel 3 and then "
    "returned no files (asked for 64 at a time, result={0})"
)
NOTHING = {"result": False}


def refused(code):
    return {"result": False, "error": {"code": code, "message": "x"}}


async def find(caplog, find_file, *pages):
    """Run one search; return what it gave and the debug lines about it."""
    answers = iter(pages)
    session = _Session(
        {
            "mediaFileFind.factory.create": {"result": 7},
            "mediaFileFind.findFile": find_file,
            "mediaFileFind.findNextFile": lambda: next(answers),
            "mediaFileFind.close": {"result": True},
            "mediaFileFind.destroy": {"result": True},
        }
    )
    client = DahuaRpc2Client("u", "p", "10.0.0.1", 80, 554, session)
    client._session_id = "s1"
    with caplog.at_level(logging.DEBUG, logger="custom_components.dahua"):
        records = await client.async_find_recordings(3, "s", "e")
    return records, session


def lines(caplog):
    return [r for r in caplog.records if "accepted the recordings" in r.getMessage()]


@pytest.mark.parametrize(
    ("page", "result"),
    [
        (NOTHING, False),
        ({"result": True}, True),
        ({"result": True, "params": {"found": 0, "infos": []}}, True),
        ({"result": True, "params": {"found": 0, "infos": None}}, True),
    ],
)
async def test_an_accepted_search_that_brings_nothing_says_so(caplog, page, result):
    records, session = await find(caplog, {"result": True}, page)

    assert records == []
    (line,) = lines(caplog)
    assert line.getMessage() == LINE.format(result)
    assert line.levelno == logging.DEBUG
    assert session.methods == [
        "mediaFileFind.factory.create",
        "mediaFileFind.findFile",
        "mediaFileFind.findNextFile",
        "mediaFileFind.close",
        "mediaFileFind.destroy",
    ]


async def test_the_line_gives_the_page_size_that_was_sent(caplog, monkeypatch):
    monkeypatch.setattr(rpc2_module, "FIND_RECORDINGS_PAGE", 13)

    _records, session = await find(caplog, {"result": True}, NOTHING)

    assert {"count": 13} in [params for _m, _o, params in session.calls]
    (line,) = lines(caplog)
    assert "asked for 13 at a time" in line.getMessage()


async def test_the_end_of_a_list_with_files_says_nothing(caplog):
    page = {"result": True, "params": {"found": 1, "infos": [R1]}}

    records, _session = await find(caplog, {"result": True}, page, NOTHING)

    assert records == [R1]
    assert lines(caplog) == []


async def test_a_search_refused_as_empty_was_never_accepted(caplog):
    records, session = await find(caplog, refused(NO_RECORDINGS_CODE))

    assert records == []
    assert "mediaFileFind.findNextFile" not in session.methods
    assert lines(caplog) == []


async def test_a_first_page_that_gives_the_empty_code_has_explained_itself(caplog):
    records, _session = await find(
        caplog, {"result": True}, refused(NO_RECORDINGS_CODE)
    )

    assert records == []
    assert lines(caplog) == []


async def test_a_refused_first_page_still_raises_and_is_not_called_empty(caplog):
    with pytest.raises(Rpc2MethodRefused):
        await find(caplog, {"result": True}, refused(1))

    assert lines(caplog) == []
