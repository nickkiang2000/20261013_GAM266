from tests.helpers import line, observe, FIXTURES
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from ansi_capture import CapturedLine, NumberedArticle
from scroll_capture import ScrollCapture, overlap_candidates, wrap_prefix


class ScrollCaptureTests(unittest.TestCase):
    def test_ccns_numbered_repaint_retains_observed_color_and_rejects_other_changes(self):
        old=[line('before'),line('anchor 1'),line('anchor 2'),
             line('star',('f2','hl')),line('anchor 3')]
        for row,expected in [(line('star',('f7',)),True),
                             (line('star',('f2',)),True),
                             (line('star',('f1',)),False),
                             (line('star',('f7','b3')),False),
                             (line('different',('f7',)),False)]:
            with self.subTest(row=row,style=row.color_runs):
                capture=ScrollCapture()
                capture.ccns_terminal_wrap=True
                observe(capture,old,1,5)
                observe(capture,[old[1],old[2],row,old[4],line('end')],2,6,True)
                if expected:
                    self.assertEqual(capture.result[3],('star',(('star',('f2','hl')),)))
                    self.assertEqual(capture.range_reconciliations[-1]['method'],'ccns_foreground_repaint')
                else:
                    self.assertIsNone(capture.result)
                    self.assertEqual(capture.error,'overlap_missing')

    def test_two_raw_ccns_views_reject_inherited_color_and_verify_end(self):
        from ccns_digest import CCNSDigestSession
        from scroll_capture import visible_row
        capture=ScrollCapture()
        capture.ccns_terminal_wrap=True
        yellow=('f3','hl')
        default=('f7',)
        first=[line('yellow headline',yellow),line('anchor 1'),line('paragraph',yellow),
               line('anchor 2'),line('anchor 3'),line('star',yellow),line('anchor 4')]
        second=[first[1],line('paragraph',default),*first[3:],line('anchor 5')]
        last=[second[1],*second[2:4],line('star',default),*second[5:],line('end')]
        observe(capture,first,1,7)
        observe(capture,second,2,8)
        self.assertEqual(capture.rows[2][1][0][1],yellow)
        observe(capture,last,3,9,True)
        self.assertEqual(capture.result[0][1][0][1],yellow)
        self.assertEqual(capture.result[2][1][0][1],default)
        self.assertEqual(capture.result[5][1][0][1],yellow)
        reader=object.__new__(CCNSDigestSession)
        status={'first':3,'last':9,'percent':100}
        painted=[visible_row((str(row),row.color_runs)) for row in last]
        self.assertTrue(reader.verified_reader_end(capture,(status,painted)))
        self.assertFalse(reader.verified_reader_end(capture,(status,painted[:-1]+[('bad',())])))

    def test_ccns_wrapped_start_discards_only_verified_padding(self):
        wrapped='x'*78
        marker=CapturedLine(wrapped+'\\',((wrapped,('f7',)),('\\',('f7','hl'))))
        shared=[line('anchor 1'),marker,line('continuation'),line('anchor 2'),line('anchor 3')]
        rows=[line('start'),*shared,line('')]
        for new,padding_row,expected in [(line('--'),line(''),True),
                                         (line('--'),line('paint',('b2',)),False)]:
            capture=ScrollCapture()
            capture.ccns_terminal_wrap=True
            observe(capture,rows,1,6)
            observe(capture,[*shared,new,padding_row],2,7)
            if expected:
                self.assertEqual(capture.rows[-2][0],'--')
                self.assertEqual(capture.range_reconciliations[-1]['method'],'ccns_wrapped_start_padding')
            else:
                self.assertEqual(capture.error,'overlap_missing')

    def test_variable_scroll_retains_blanks_and_colors(self):
        rows = [line('alpha', ('f1',)), line('beta'), line(''), line('gamma'), line('delta'), line('omega')]
        capture = ScrollCapture()
        observe(capture, rows[:4], 1, 4)
        observe(capture, rows[1:5], 2, 5)
        observe(capture, rows[3:], 3, 6, True)
        self.assertEqual([text for text, _ in capture.result], list(rows))
        self.assertEqual(capture.result[0][1], (('alpha', ('f1',)),))
        self.assertEqual([m['overlaps'] for m in capture.moves], [[3], [2]])

    def test_same_reported_end_can_still_supply_new_content(self):
        rows = [line(str(i)) for i in range(6)]
        capture = ScrollCapture()
        observe(capture, rows[:4], 1, 4)
        observe(capture, rows[1:5], 2, 4)
        self.assertEqual(len(capture.rows), 5)
        observe(capture, rows[2:], 3, 6, True)
        self.assertIsNotNone(capture.result)

    def test_unmatched_frame_waits_and_later_overlap_recovers(self):
        capture = ScrollCapture()
        rows = [line(str(i)) for i in range(5)]
        observe(capture, rows[:4], 1, 4)
        observe(capture, [line('bad'), *rows[2:]], 2, 5)
        self.assertEqual(capture.waiting, 1)
        self.assertIsNone(capture.result)
        observe(capture, rows[1:], 2, 5, True)
        self.assertEqual(capture.waiting, 0)
        self.assertEqual([r[0] for r in capture.result], list(rows))

    def test_gap_ambiguous_repeats_and_color_changes_cannot_save(self):
        for previous, current in [
            ([line('a'), line('b'), line('c')], [line('x'), line('y'), line('z')]),
            ([line('a'), line('b'), line('a'), line('b')], [line('a'), line('b'), line('a'), line('b')]),
            ([line('a'), line('b'), line('c')], [line('b', ('f1',)), line('c'), line('d')]),
        ]:
            capture = ScrollCapture()
            observe(capture, previous, 1, len(previous))
            observe(capture, current, 2, len(previous)+1, True)
            self.assertIsNone(capture.result)
            self.assertEqual(capture.waiting, 1)

    def test_bright_marker_at_78_79_80_with_combined_color_run(self):
        for width in (78, 79, 80):
            prefix = 'x' * (width-1)
            wrapped = line(prefix + chr(92), ('f7', 'hl'))
            self.assertEqual(wrap_prefix((str(wrapped), wrapped.color_runs))[0], prefix)
            literal = line(prefix + chr(92), ('f7',))
            self.assertIsNone(wrap_prefix((str(literal), literal.color_runs)))
            capture = ScrollCapture()
            observe(capture, [wrapped, line('tail'), literal, line('end')], 1, 3, True)
            self.assertEqual([r[0] for r in capture.result], [prefix+'tail', str(literal), 'end'])

    def test_first_screen_pending_wrap_can_continue_across_windows(self):
        prefix = 'x'*78
        wrapped = CapturedLine(prefix+chr(92), ((prefix, ('f1',)), (chr(92), ('f7','hl'))))
        rows = [line('a'), line('b'), wrapped, line('tail'), line('end')]
        capture = ScrollCapture()
        observe(capture, rows[:3], 1, 3)
        self.assertIsNone(capture.result)
        observe(capture, rows[1:], 2, 4, True)
        self.assertEqual([r[0] for r in capture.result], ['a','b',prefix+'tail','end'])

    def test_end_count_and_start_are_required_and_padding_is_bounded(self):
        capture = ScrollCapture()
        observe(capture, [line('a'), line('b')], 2, 3, True)
        self.assertIsNone(capture.result)
        capture = ScrollCapture()
        observe(capture, [line('a'), line('b'), line(''), line('')], 1, 3, True)
        self.assertEqual([r[0] for r in capture.result], ['a','b','',''])
        capture = ScrollCapture()
        observe(capture, [line('a'), line('b'), line('unexpected'), line('extra')], 1, 2, True)
        self.assertIsNone(capture.result)

    def test_complete_target_is_retained_even_when_display_label_is_cut_off(self):
        from terminal_links import TerminalLinks
        decoder = TerminalLinks()
        target = 'https://example.com/' + 'long-path-' * 20
        stream = b'\x1b]8;;' + target.encode() + b'\x07cut-off-label\x1b]8;;\x07'
        self.assertEqual(decoder.feed(stream), b'cut-off-label')
        self.assertEqual(decoder.targets, {target})
        self.assertEqual(decoder.links, {})

    def test_extra_first_line_is_verified_by_following_overlap(self):
        capture = ScrollCapture()
        rows = [line(str(i)) for i in range(6)]
        observe(capture, rows[:4], 1, 3)
        observe(capture, rows[1:5], 2, 4)
        observe(capture, rows[2:], 3, 5, True)
        self.assertEqual([r[0] for r in capture.result], list(rows))

    def test_numbered_reader_uses_down_and_waits_through_bad_frame(self):
        from board_session import BoardSession
        from PyPtt import command
        rows = [line(str(i)) for i in range(6)]
        frames = iter([(rows[:4],1,4,False), ([line('bad'),*rows[2:5]],2,5,False),
                       (rows[1:5],2,5,False), (rows[2:],3,6,True)])
        numbering = NumberedArticle(allow_wrapping=True, short_wrap_retry=True)
        session = BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(),send=Mock()),cursor='>'))
        def send(key):
            frame,first,last,end=next(frames)
            numbering.observe(frame,f'瀏覽 第 1/2 頁 ({100 if end else 20}%) 第 {first}~{last} 行',at_end=end,styled=frame)
            return 0 if end else 1
        with patch.object(session,'_send_article_key',side_effect=send) as keys:
            self.assertEqual(session._read_numbered_article(lambda:numbering),'\n'.join(rows))
        self.assertEqual([c.args[0] for c in keys.call_args_list],[command.enter*2,*[command.down]*3])

    def test_real_failed_screen_pairs_have_unique_color_matched_overlap(self):
        fixtures=json.loads((FIXTURES/'scroll_v223.json').read_text(encoding='utf-8'))
        # 3660 contains an interactive source-view redraw, tracked separately.
        # The other 28 multi-frame records all have uniquely verifiable seams.
        checked=[]
        for record in fixtures:
            if record.get('special_redraw') or len(record['frames'])<2: continue
            windows=[[(text,tuple((v,tuple(s)) for v,s in runs))
                      for text,runs in zip(f['screen'].split('\n')[:-1],f['colors'])] for f in record['frames']]
            for previous,current in zip(windows,windows[1:]):
                with self.subTest(index=record['index']):
                    self.assertEqual(len(overlap_candidates(previous,current)),1)
            checked.append(record['index'])
        self.assertEqual(len(checked),28)

    def test_reader_bounds_unmatched_frames_and_does_not_return_partial_body(self):
        from board_session import BoardSession
        numbering=NumberedArticle(allow_wrapping=True,short_wrap_retry=True)
        session=BoardSession(SimpleNamespace(connect_core=SimpleNamespace(_decode_screen=Mock(),send=Mock()),cursor='>'))
        count=0
        def send(key):
            nonlocal count
            count+=1
            rows=[line(str(i)) for i in range(4)] if count==1 else [line('unknown'+str(i)) for i in range(4)]
            numbering.observe(rows,'瀏覽 第 1/2 頁 (20%) 第 1~4 行',at_end=False,styled=rows)
            return 1
        with patch.object(session,'_send_article_key',side_effect=send):
            self.assertIsNone(session._read_numbered_article(lambda:numbering))
        self.assertEqual(count,7)


class CorroboratedRepaintV312Tests(unittest.TestCase):
    def fixture(self):
        from collections import deque
        rows=[('unique '+str(i),(('unique '+str(i),()),)) for i in range(35)]
        c=ScrollCapture();c.rows=rows[:26];c.previous=rows[3:26];c.last_range=(4,25);c.revision=4;c.offsets.extend([1,1])
        painted=list(rows)
        for i in (24,25):painted[i]=(rows[i][0],((rows[i][0],('f1',)),))
        return c,rows,painted
    def test_stable_end_range_corrobates_one_row_first_range_lag(self):
        c,rows,painted=self.fixture();changed=c.confirm_colored_repaint(painted[5:28],painted[4:27],5,27)
        self.assertEqual(changed,[25,26]);self.assertEqual(c.rows[24],painted[24]);self.assertTrue(c.range_reconciliations)
    def test_changed_glyph_or_uncorroborated_colors_are_rejected(self):
        c,rows,painted=self.fixture();broken=list(painted[5:28]);broken[19]=('different text',())
        self.assertEqual(c.confirm_colored_repaint(broken,painted[4:27],5,27),[])
        self.assertEqual(c.confirm_colored_repaint(painted[5:28],rows[4:27],5,27),[])
        self.assertEqual(c.rows,rows[:26])
    def test_repeated_frame_and_distinct_position_recover_in_shared_observer(self):
        c,rows,painted=self.fixture()
        def packed(part):return [CapturedLine(text,runs) for text,runs in part]
        c.observe(packed(painted[5:28]),5,27,False);self.assertEqual(c.error,'overlap_missing')
        c.observe(packed(painted[5:28]),5,27,False);self.assertEqual(c.error,'overlap_missing')
        c.observe(packed(painted[6:29]),6,28,False)
        self.assertIsNone(c.error);self.assertEqual(c.rows[24],painted[24]);self.assertEqual(len(c.rows),29)


class ReaderSeamsV313Tests(unittest.TestCase):
    def pack(self,rows):return [CapturedLine(t,r) for t,r in rows]
    def test_space_foreground_is_equivalent_on_same_background_only(self):
        from scroll_capture import painted_key,viewport_key
        a=(' x',((' ',('b4','f7','hl')),('x',('f2',))))
        b=(' x',((' ',('b4',)),('x',('f2',))))
        self.assertEqual(painted_key(a),painted_key(b))
        self.assertNotEqual(painted_key(a),painted_key((' x',((' ',('b1',)),('x',('f2',))))))
        self.assertNotEqual(painted_key(a),painted_key((' x',((' ',('b4',)),('x',('f3',))))))
        self.assertNotEqual(viewport_key(('x ',(('x',()),(' ',('b4',))))),viewport_key(('x',())))
    def test_initial_sparse_seam_requires_two_distinct_numbered_views(self):
        body=[('',()) for _ in range(30)];body[11]=('unique anchor',());body[25]=('next sentence',())
        c=ScrollCapture();c.observe(self.pack(body[:23]),1,23,False)
        c.observe(self.pack(body[1:24]),2,24,False);self.assertEqual(c.error,'overlap_missing')
        c.observe(self.pack(body[1:24]),2,24,False);self.assertEqual(c.error,'overlap_missing')
        c.observe(self.pack(body[3:26]),4,26,False)
        self.assertIsNone(c.error);self.assertEqual(c.rows,body[:26]);self.assertEqual(len(c.sparse_initial_seams),1)
    def test_sparse_seam_rejects_wrong_extent_anchor_and_painted_blanks(self):
        base=[('',()) for _ in range(30)];base[11]=('unique anchor',())
        for kind in ('extent','glyph','background','duplicate','allblank'):
            body=list(base)
            if kind=='duplicate':body[13]=body[11]
            if kind=='allblank':body[11]=('',())
            c=ScrollCapture();c.observe(self.pack(body[:23]),1,23,False)
            c.observe(self.pack(body[1:24]),2,24,False)
            current=list(body[3:26])
            if kind=='glyph':current[8]=('changed anchor',())
            if kind=='background':current[7]=(' ',((' ',('b4',)),))
            c.observe(self.pack(current),4,27 if kind=='extent' else 26,False)
            self.assertIsNotNone(c.error,kind);self.assertEqual(len(c.rows),23)
    def test_repaint_with_unpainted_margin_needs_independent_matching_paint(self):
        for disagree in (False,True):
            c,rows,painted=CorroboratedRepaintV312Tests().fixture()
            current=list(painted[5:28]);shifted=list(painted[4:27])
            text,runs=current[19];current[19]=(text+' ',runs+((' ',()),))
            if disagree:shifted[20]=(shifted[20][0],((shifted[20][0],('f3',)),))
            fixed=c.confirm_colored_repaint(current,shifted,5,27)
            if disagree:self.assertEqual(fixed,[]);self.assertEqual(c.rows,rows[:26])
            else:self.assertTrue(fixed);self.assertEqual(c.rows[24],current[19])


class VisualLayoutV315Tests(unittest.TestCase):
    @staticmethod
    def pack(rows):return [CapturedLine(t,r) for t,r in rows]
    def header(self):return [(' 作者 Tester 看板 Fixture',()),(' 標題 Example',()),(' 時間 Sun Dec 06 12:00:00 2026',()),('─'*39,()),('',())]
    def test_sparse_standard_header_crossing_needs_two_distinct_views(self):
        rows=self.header()+[('',()) for _ in range(50)];rows[14]=('unique sentence',());rows[35]=('later sentence',())
        c=ScrollCapture()
        for start,first,last in [(0,1,22),(1,2,23),(2,3,24),(3,4,25)]:c.observe(self.pack(rows[start:start+23]),first,last,False)
        c.observe(self.pack(rows[5:28]),5,27,False);self.assertEqual(c.error,'overlap_missing')
        c.observe(self.pack(rows[6:29]),6,28,False)
        self.assertIsNone(c.error);self.assertEqual(c.rows,rows[:29]);self.assertEqual(c.range_reconciliations[-1]['method'],'corroborated_header_crossing')
    def test_visual_expansion_requires_every_view_and_unique_boundary_selection(self):
        rows=self.header()+[('body '+str(i),()) for i in range(35)]
        rows[10]=('x'*78,());rows[20]=('y'*77,())
        views=[(0,22,1,20),(1,23,2,21),(2,24,3,22),(17,39,16,37)]
        c=ScrollCapture();proof=c.prove_visual_layout(rows,views)
        self.assertEqual(proof['continuation_boundaries'],[11,21])
        for defect in ('extent','glyph_width','header','ambiguous'):
            changed=list(rows);observations=list(views)
            if defect=='extent':observations[-1]=(17,39,16,36)
            if defect=='glyph_width':changed[10]=('short',())
            if defect=='header':changed[0]=('ordinary text',())
            if defect=='ambiguous':observations=[(0,39,1,38)]*3
            with self.subTest(defect=defect):self.assertIsNone(c.prove_visual_layout(changed,observations))
        self.assertEqual(rows[10][0],'x'*78)
    def test_dynamic_fields_are_specific_personalized_and_color_preserving(self):
        from scroll_capture import station_control_row
        a=(' 線上總人數 **u   20548',());b=(' 線上總人數 **u   9',())
        self.assertEqual(station_control_row(a)[0],station_control_row(b)[0])
        c=ScrollCapture();self.assertNotEqual(c.comparison_key(a),c.comparison_key(b));c.dynamic_clock=True
        self.assertEqual(c.comparison_key(a),c.comparison_key(b))
        colored=(b[0],((b[0],('f1',)),));self.assertNotEqual(c.comparison_key(a),c.comparison_key(colored))
        for text in (' 線上總人數 **u   -1',' 正文人數   20548',' 中原標準時間 **t   12/06/2026 15:17:25 Mon'):
            self.assertIsNone(station_control_row((text,()))[1])
