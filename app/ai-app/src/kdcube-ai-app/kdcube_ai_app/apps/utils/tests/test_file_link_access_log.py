import logging

from kdcube_ai_app.apps.utils.logging_config import FileLinkAccessFilter

NAME = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJ0123456"  # 43 characters


def _access_line(path: str) -> str:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("203.0.113.7:5000", "GET", path, "1.1", 200),
        None,
    )
    assert FileLinkAccessFilter().filter(record) is True
    return record.getMessage()


def test_a_file_link_name_is_not_in_the_access_line():
    line = _access_line("/api/cb/resources/file/get/" + NAME)
    assert NAME not in line
    assert "GET" in line and "200" in line and "203.0.113.7:5000" in line


def test_an_ordinary_path_is_unchanged():
    line = _access_line("/api/cb/resources/other/thing")
    assert line == '203.0.113.7:5000 - "GET /api/cb/resources/other/thing HTTP/1.1" 200'
