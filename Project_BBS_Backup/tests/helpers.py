"""Shared synthetic screen builders and development-only paths."""
from pathlib import Path
from ansi_capture import CapturedLine

PROJECT_ROOT=Path(__file__).resolve().parents[1]
FIXTURES=Path(__file__).resolve().parent/'fixtures'


def line(text,style=()):
    return CapturedLine(text,((text,style),) if style else ())


def observe(capture,rows,first,last,end=False):
    capture.observe(rows,first,last,end)


def styled(rows):
    return [CapturedLine(text,runs) for text,runs in rows]
