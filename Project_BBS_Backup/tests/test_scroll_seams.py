import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from html.parser import HTMLParser
from PyPtt import command
import app, archive
from ansi_capture import CapturedLine, NumberedArticle
from board_session import BoardSession, END_KEY
from scroll_capture import ScrollCapture
from tests.helpers import styled


class SeamTests(unittest.TestCase):
    def test_empty_source_lines_advance_but_painted_or_repeated_art_does_not(self):
        for text, runs, permitted in [('', (), True), (' ', ((' ', ('b1',)),), False), ('art', (), False)]:
            c=ScrollCapture();c.previous=[(text,runs)]*23;c.rows=c.previous[:];c.last_range=(20,42);c.revision=5;c.offsets.extend([0,0])
            c.observe(styled(c.previous),21,43,False)
            self.assertEqual(c.error is None,permitted)
            if permitted:self.assertEqual(len(c.rows),24);self.assertEqual(c.blank_source_advances,1)
        c=ScrollCapture();c.previous=[('',())]*23;c.rows=c.previous[:];c.last_range=(20,42);c.revision=5
        self.assertEqual(c.source_advance_seam(c.previous,21,43),[])

    def test_painted_tail_is_preserved_after_two_distinct_matching_positions(self):
        original=[('row '+str(i),()) for i in range(1,24)]
        original[10]=('tail ',(('tail ',('f7','b1','hl')),))
        c=ScrollCapture();c.previous=original[:];c.rows=original[:];c.last_range=(1,23);c.revision=5
        for first in (2,3):
            current=original[first-1:]+[('row '+str(i),()) for i in range(24,first+23)]
            current[11-first]=('tail',(('tail',('f7','b1','hl')),))
            c.observe(styled(current),first,first+22,False)
            if first==2:self.assertGreater(c.waiting,0)
        self.assertIsNone(c.error);self.assertEqual(c.rows[10],original[10]);self.assertIn(11,c.confirmed_repaint_rows)

    def test_first_screen_blank_redraw_requires_two_positions_and_keeps_every_row(self):
        original=[('header '+str(i),()) for i in range(23)];original[17]=('',())
        c=ScrollCapture();c.previous=original[:];c.rows=original[:];c.last_range=(1,22);c.revision=1
        for first in (5,6):
            removed=first
            current=original[removed:]+[('new '+str(i),()) for i in range(removed)]
            current[17-removed]=('^L1',())
            c.observe(styled(current),first,first+22,False)
        self.assertIsNone(c.error);self.assertEqual(c.rows[17][0],'^L1');self.assertEqual(len(c.rows),29)
        self.assertIn(18,c.confirmed_repaint_rows)

    def test_repaint_never_substitutes_a_changed_glyph_or_explicit_glyph_color(self):
        for new in [('wrong',()),('row 10',(('row 10',('f3',)),))]:
            original=[('row '+str(i),()) for i in range(23)]
            c=ScrollCapture();c.rows=original[:];c.previous=original[:];c.last_range=(1,23);c.revision=5
            for first in (2,3,4):
                current=original[first-1:]+[('new '+str(i),()) for i in range(first-1)]
                current[11-first]=new
                c.observe(styled(current),first,first+22,False)
            self.assertIsNotNone(c.error);self.assertEqual(c.rows[10],original[10])
