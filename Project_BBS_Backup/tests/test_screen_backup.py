"""Synthetic whole-board inventory and complete page facsimile regressions."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import tempfile
import unittest
import app
import archive
import board_metadata
import ccns_session as c
import screen_backup as s
from tests.test_ccns import frame, footer

class FacsimileSession(c.CCNSSession):
    def __init__(self, change=False):
        super().__init__();self.opens=0;self.change=change
    def get_post(self,board,**kw):
        self.view='list';self.board=board
        return dict(aid='Sample01',index=42,author='SampleUser',title='test',list_date='03/18',ccns_sticky=False)
    def _return_to_list(self):self.view='list'
    def _command(self,keys,predicate,**kw):
        if keys=='\x1b[C':self.opens+=1;page=1
        elif keys in ('G','\x1b[6~'):page=2
        elif keys=='g':page=1
        else:raise AssertionError(repr(keys))
        text=['source row '+str(n) for n in range(23)]
        if self.change and self.opens==2 and page==2:text[4]='changed visible content'
        self.terminal.feed(frame(text,footer(page,2,1 if page==1 else 22,23 if page==1 else 44,50 if page==1 else 100)))
        self.assertion=predicate(self.terminal.text)
        if not self.assertion:raise AssertionError('unexpected screen')
        return self.terminal.text

class PageBackupTests(unittest.TestCase):
    def test_two_full_reads_with_shifted_line_map_produce_separate_pages(self):
        api=FacsimileSession();post=api.read_page_backup('B.A.95','Sample01')
        self.assertEqual(api.opens,2);self.assertEqual(len(post['page_backup']['pages']),2)
        self.assertEqual(post['capture_status'],'page_facsimile');self.assertFalse(app.complete_capture(post))
        self.assertTrue(post['page_backup']['two_reads']);self.assertEqual(api.view,'list')
    def test_second_read_difference_rejected(self):
        with self.assertRaises(c.CCNSError):FacsimileSession(change=True).read_page_backup('B.A.95','Sample01')
    def test_missing_or_repeated_pages_rejected(self):
        rows=[[] for _ in range(24)]
        for first,second in [(2,3),(1,3),(1,1)]:
            with self.subTest(first=first,second=second),self.assertRaises(ValueError):
                seq=s.PageSequence();seq.add(rows,dict(page=first,pages=3,percent=30,first=1,last=23));seq.add(rows,dict(page=second,pages=3,percent=60,first=24,last=46))
    def test_no_premature_complete_without_explicit_final_percent(self):
        seq=s.PageSequence();self.assertFalse(seq.add([[] for _ in range(24)],dict(page=1,pages=1,percent=97,first=1,last=23)))
    def test_visible_color_change_rejected_including_background_of_spaces(self):
        left=[dict(rows=[[[' ',['b1']]]],extent={})];right=deepcopy(left);right[0]['rows'][0][0][1]=['b2']
        self.assertFalse(s.same_pages(left,right))
    def test_only_known_strict_seam_error_may_fall_back(self):
        api=FacsimileSession()
        with patch.object(api,'_read_colored_post',side_effect=c.CCNSError('來源行號與正文列數不符')):
            self.assertEqual(api.read_colored_post('B.A.95','Sample01')['capture_status'],'page_facsimile')
        with patch.object(api,'_read_colored_post',side_effect=c.CCNSError('正文含隱藏超連結目標，保留待查避免截短網址')),patch.object(api,'read_page_backup') as backup:
            with self.assertRaises(c.CCNSError):api.read_colored_post('B.A.95','Sample01')
            backup.assert_not_called()
    def test_facsimile_is_private_evidence_and_keeps_manual_reader_unchanged(self):
        post=FacsimileSession().read_page_backup('B.A.95','Sample01')
        old=dict(aid='Sample01',title='test',full_content='manual original',pass_format_check=True,manual_ansi=dict(encoding='UTF-8',original='manual-ansi/'+'a'*64+'.ans'))
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db,patch('archive_maintenance.LOG_DIRECTORY',Path(tmp)/'private/log'):
            app.save_article(db,'B.A.95',old,site='CCNS',source_index=42)
            with patch.object(app,'STATE',dict(saved=0,skipped=0)),patch.object(app,'show_issue'):
                result=app.download_article(SimpleNamespace(read_colored_post=lambda *a:post),db,'CCNS','B.A.95','Sample01',source_index=42,existing=old,checkpoint=True)
            self.assertEqual(result,('diagnostic_saved',False))
            saved=app.stored_article(db,'CCNS','B.A.95','Sample01');self.assertEqual(saved,old)
            self.assertEqual(db.execute('SELECT count(*) FROM batch_verified').fetchone()[0],0)
            self.assertEqual(len(list((Path(tmp)/'private/log/fallbacks').glob('*.json'))),1)
            html=archive.color_article('CCNS','B.A.95','test',saved,saved['full_content'],'')
            self.assertIn('manual original',html);self.assertNotIn('source row',html);self.assertNotIn('screen-page',html)
            archive.export_html(db,Path(tmp));self.assertNotIn('逐頁原貌',(Path(tmp)/'index.html').read_text(encoding='utf-8'))
    def test_facsimile_without_readable_body_does_not_create_an_article(self):
        post=FacsimileSession().read_page_backup('B.A.95','Sample01')
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db,patch('archive_maintenance.LOG_DIRECTORY',Path(tmp)/'private/log'):
            with patch.object(app,'STATE',dict(saved=0,skipped=0)),patch.object(app,'show_issue'):
                app.download_article(SimpleNamespace(read_colored_post=lambda *a:post),db,'CCNS','B.A.95','Sample01',source_index=42)
            self.assertIsNone(app.stored_article(db,'CCNS','B.A.95','Sample01'))
            self.assertEqual(db.execute('SELECT count(*) FROM article_issues').fetchone()[0],1)
            archive.export_html(db,Path(tmp));self.assertEqual(list((Path(tmp)/'articles').glob('*.html')),[])
    def test_entrance_versions_deduplicate_and_escape_html(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            pages=[dict(rows=[[['<script>', ['f1','hl']]]],screen='<script>')]
            self.assertIsNone(s.save_entrance(db,'CCNS','B.A.95',[]))
            s.save_entrance(db,'CCNS','B.A.95',pages);s.save_entrance(db,'CCNS','B.A.95',pages)
            other=deepcopy(pages);other[0]['rows'][0][0][0]='updated';s.save_entrance(db,'CCNS','B.A.95',other)
            self.assertEqual(db.execute('SELECT count(*) FROM board_entrances').fetchone()[0],2)
            html=s.entrance_html(db,'CCNS','B.A.95');self.assertIn('&lt;script&gt;',html);self.assertNotIn('<script>',html)
            self.assertIn('.f1.hl',html)

class WholeBoardTests(unittest.TestCase):
    def test_push_counts_saved_without_invented_boom_threshold(self):
        for prefix,expected in [('m05',5),('e04',4),('01',1),('',None),('爆','爆')]:
            self.assertEqual(c.list_metadata(prefix+' 03/18 SampleUser ◇ test')['push_number'],expected)
    def test_stars_at_edges_require_consistent_anchors(self):
        self.assertEqual(board_metadata.ccns_star_indices(['> ★ 03/18 U ◇ star',' 2 03/18 U ◇ next',' 3 03/18 U ◇ next']),[1])
        with self.assertRaises(ValueError):board_metadata.ccns_star_indices(['1 x','★ x','4 x'])
    def test_inventory_walks_to_oldest_and_queries_only_stars(self):
        class Inventory(c.CCNSSession):
            def __init__(self):super().__init__();self.page=1;self.queries=[];self.show()
            def show(self):
                rows=(['1 03/18 SampleUser ◇ first','★ 03/18 SampleUser ◇ old','3 03/18 SampleUser ◇ third'] if self.page==0 else ['4 03/18 SampleUser ◇ fourth','★ 03/18 SampleUser ◇ newer','6 03/18 SampleUser ◇ last'])
                self.terminal.feed(frame(['【板主:Sample】 heading 看板《B.A.95》','[→]閱讀','編號 日 期 作 者',*rows],'文章選讀'))
            def _enter(self,board):self.board=board;self.view='list'
            def get_newest_index(self,**kw):self.page=1;self.show();return 6
            def _list_command(self,keys,board):self.page=0;self.show()
            def get_post(self,board,*,index,**kw):
                self.queries.append(index);return dict(aid='Sample0'+str(index),index=index,title='star',ccns_sticky=True)
        api=Inventory();snapshot=api.capture_board_metadata('B.A.95')
        self.assertEqual(api.queries,[2,5]);self.assertEqual(snapshot['title'],'heading');self.assertTrue(snapshot['complete'])
        class GapInventory(Inventory):
            def _list_command(self,keys,board):
                self.terminal.feed(frame(['【板主:Sample】 heading 看板《B.A.95》','[→]閱讀','編號 日 期 作 者','1 03/18 SampleUser ◇ first','2 03/18 SampleUser ◇ second'],'文章選讀'))
        with self.assertRaises(c.CCNSError):GapInventory().capture_board_metadata('B.A.95')

    def test_complete_empty_snapshot_clears_old_offline_stars(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'B.A.95',dict(aid='Sample01',title='old star',full_content='body',pass_format_check=True,ccns_sticky=True),site='CCNS',source_index=42)
            board_metadata.save(db,'CCNS','B.A.95',dict(board='B.A.95',title='current',pins=[],complete=True))
            archive.export_html(db,Path(tmp))
            self.assertNotIn('class="sticky-entry"',(Path(tmp)/'index.html').read_text(encoding='utf-8'))


class EntranceNavigationTests(unittest.TestCase):
    def test_only_board_interstitial_pages_are_saved_and_can_be_disabled(self):
        class Menu(c.CCNSSession):
            def __init__(self,capture):
                super().__init__();self.capture_entrance=capture;self.view='main';self.keys=[]
                self.terminal.feed(frame(['【主功能表】','> (B)oards 【 佈告討論區 】']))
            def _command(self,keys,predicate,**kw):
                self.keys.append(keys)
                if keys=='\r':lines=['boards directory']
                elif keys=='s':lines=['看板搜尋']
                elif keys=='B.A.95\r':lines=['synthetic board entrance','請按任意鍵繼續']
                elif keys==' ':lines=['【板主:Sample】 title 看板《B.A.95》','[→]閱讀','編號 日 期 作 者','> 1 03/18 SampleUser ◇ first','文章選讀']
                else:raise AssertionError(repr(keys))
                self.terminal.feed(frame(lines))
                if not predicate(self.terminal.text):raise AssertionError('wrong board state')
                return self.terminal.text
        for enabled in (True,False):
            with self.subTest(enabled=enabled):
                api=Menu(enabled);api._enter('B.A.95')
                self.assertTrue(api.confirm_list('B.A.95'));self.assertEqual(len(api.entrance_pages),int(enabled))
                self.assertEqual(api.keys,['\r','s','B.A.95\r',' '])
                if enabled:self.assertIn('synthetic board entrance',api.entrance_pages[0]['screen'])
    def test_invalid_facsimile_sequence_returns_classified_recoverable_error(self):
        api=FacsimileSession()
        with patch.object(api,'_read_colored_post',side_effect=c.CCNSError('來源行號與正文列數不符')),patch.object(api,'read_page_backup',side_effect=ValueError('逐頁原貌頁序不連續')):
            with self.assertRaises(c.CCNSError) as caught:api.read_colored_post('B.A.95','Sample01')
            self.assertEqual(caught.exception.capture_diagnostics['reader'],'ccns_page_facsimile')


class BoardMemoTests(unittest.TestCase):
    def session(self,configured):
        class Memo(c.CCNSSession):
            def __init__(self):super().__init__();self.board='B.A.95';self.view='list';self.sent=[];self.show_list()
            def show_list(self):self.terminal.feed(frame(['【板主:Sample】 heading 看板《B.A.95》','[→]閱讀','編號 日 期 作 者','> 1 03/18 SampleUser ◇ first'],'文章選讀'))
            def _enter(self,board):assert self.confirm_list(board)
            def _command(self,keys,predicate,**kw):
                self.sent.append(keys)
                if keys=='b':self.terminal.feed(frame(['synthetic board art' if configured else '★ 本看板尚無「備忘錄」'],'請按任意鍵繼續'))
                elif keys==' ':self.show_list()
                else:raise AssertionError(repr(keys))
                if not predicate(self.terminal.text):raise AssertionError('unexpected memo state')
                return self.terminal.text
        return Memo()
    def test_station_empty_memo_is_not_archived_as_art(self):
        api=self.session(False);self.assertEqual(api.capture_board_entrance('B.A.95'),[])
        self.assertEqual(api.entrance_status,'not_configured');self.assertTrue(api.confirm_list('B.A.95'))
    def test_station_b_command_captures_art_and_verifies_return(self):
        api=self.session(True);pages=api.capture_board_entrance('B.A.95')
        self.assertEqual(len(pages),1);self.assertIn('synthetic board art',pages[0]['screen'])
        self.assertEqual(api.sent,['b',' ']);self.assertTrue(api.confirm_list('B.A.95'))

class EntranceLabelTests(unittest.TestCase):
    def test_standalone_entrance_omits_page_heading_including_history(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            for text in ('older','newer'):s.save_entrance(db,'PTT2','SampleBoard',[dict(rows=[[[text,[]]]],screen=text)])
            html=s.entrance_html(db,'PTT2','SampleBoard',standalone=True)
            self.assertNotIn('<h3>第 ',html);self.assertIn('newer',html);self.assertIn('older',html)
            self.assertIn('<h3>第 ',s.render_pages([dict(rows=[[['test',[]]]])]))
