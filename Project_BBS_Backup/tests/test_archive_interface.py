import json
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PyPtt import command, screens
import app, archive, board_metadata, issue_records
from ansi_capture import ColorScreen, normalize_reserved_cells, read_colored_post
from article_frame import BlankScreenControls
from article_metadata import list_cells, push_cell
from board_session import BoardSession, END_KEY


class ArchiveInterfaceTests(unittest.TestCase):
    def test_push_labels_preserve_station_values_instead_of_counting_comments(self):
        for value in ('1','25','爆','X1','XX'):
            html=push_cell({'push_number':value,'comments':[{'type':'ARROW'}]*50})
            self.assertIn('>'+value+'</span>',html)
        self.assertNotIn('50',push_cell({'comments':[{'type':'PUSH'}]*50}))
        self.assertIn('未保存站方推文數',push_cell({}))
        self.assertNotIn('&lt;script',push_cell({'push_number':'<script>'}))

    def test_first_topic_mark_and_reply_title_do_not_duplicate(self):
        post={'author':'SampleUser (a very long nickname)','push_number':'2'}
        html=list_cells(1,post,'<title>')
        self.assertIn('topic-mark',html);self.assertIn('□',html);self.assertIn('&lt;title&gt;',html)
        self.assertIn('title="SampleUser"',html)
        for title in ('Re: title','re : title','R: title'):
            self.assertNotIn('topic-mark',list_cells(2,post,title))

    def test_report_groups_boards_outside_six_column_table_and_preserves_links(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'One',{'aid':'Sample01','full_content':'body','pass_format_check':True},site='PTT',source_index=1)
            issue_records.record(db,'PTT','One',1,'Sample01','first reason')
            issue_records.record(db,'PTT2','Two',2,'Sample02','second <reason>')
            html=issue_records.report(db)
            self.assertIn('PTT / One 錯漏文章',html);self.assertIn('PTT2 / Two 錯漏文章',html)
            self.assertEqual(html.count('<table '),2);self.assertEqual(html.count('<th scope="col">'),12)
            self.assertNotIn('<th>站台',html);self.assertNotIn('<td>PTT / One',html)
            self.assertIn('查看已存<br>文章',html);self.assertIn('尚無可讀<br>存檔',html)
            self.assertIn('&lt;reason&gt;',html)

    def test_index_title_and_spacing_are_updated_without_changing_stored_post(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            post={'aid':'Sample01','title':'title','author':'SampleUser (Nickname)','push_number':'3','full_content':'body','pass_format_check':True}
            app.save_article(db,'SampleBoard',post,site='PTT',source_index=1)
            original=db.execute('select body,data from articles').fetchone()
            archive.export_html(db,Path(tmp));html=(Path(tmp)/'index.html').read_text(encoding='utf-8')
            self.assertIn('<title>BBS時光庫 PTT / SampleBoard</title>',html)
            self.assertIn('--entry-columns: 42ch',html);self.assertIn('text-overflow: ellipsis',html)
            self.assertIn('.sticky-star { color: #ffff00; text-align: center; }',html)
            self.assertEqual(db.execute('select body,data from articles').fetchone(),original)
            self.assertIn('僅更新看板資訊',Path('web.html').read_text(encoding='utf-8'))

    def test_board_title_snapshot_survives_a_later_article_failure(self):
        import PyPtt
        with tempfile.TemporaryDirectory() as tmp,patch.object(PyPtt,'API') as factory,patch.object(app,'BoardSession',side_effect=lambda api:api),patch.object(app,'STATE',{'saved':0,'skipped':0,'unresolved':0}),patch.object(app.STOP,'is_set',return_value=False),patch('local_state.LOG_DIRECTORY',Path(tmp)/'logs'),patch('ansi_capture.read_colored_post',side_effect=app.ArticleReadError('article failed')):
            api=factory.return_value;api.operations={}
            api.capture_board_metadata.return_value={'board':'SampleBoard','title':'Saved title','pins':[],'complete':True}
            app.work(dict(site='PTT',board='SampleBoard',aid='Sample01',folder=tmp,user='sample',password='dummy',refresh_board_info=True))
            self.assertEqual(app.STATE['result'],'pending')
            with closing(app.database(Path(tmp))) as db:
                self.assertEqual(board_metadata.load(db,'PTT','SampleBoard')['title'],'Saved title')
                self.assertEqual(db.execute('select count(*) from articles').fetchone()[0],0)
            html=(Path(tmp)/'index.html').read_text(encoding='utf-8')
            # A failed first-ever article can leave no index rows; metadata is still persisted.
            self.assertTrue(html)

    def test_entrance_is_separate_view_and_switch_button_is_in_brand(self):
        from screen_backup import save_entrance
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'SampleBoard',dict(aid='Sample01',title='title',full_content='body',pass_format_check=True),site='PTT2',source_index=1)
            save_entrance(db,'PTT2','SampleBoard',[dict(rows=[[['latest art',[]]]],screen='latest art')])
            archive.export_html(db,Path(tmp));html=(Path(tmp)/'index.html').read_text(encoding='utf-8')
            self.assertIn('data-archive-view="entrance"',html)
            self.assertIn('data-archive-view="list"',html);self.assertIn('data-archive-view="digest"',html)
            self.assertIn('id="view-switch"',html);self.assertNotIn('<details class="board-entrance">',html)
            self.assertIn('latest art',html)
            guide=(Path(tmp)/'ReadMe.html').read_text(encoding='utf-8');self.assertIn('空白鍵',guide);self.assertIn('進版畫面 → 看板列表 → 精華區',guide)
    def test_no_entrance_has_no_entrance_panel_but_list_and_digest_remain(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'SampleBoard',dict(aid='Sample01',title='title',full_content='body',pass_format_check=True),site='PTT',source_index=1)
            archive.export_html(db,Path(tmp));html=(Path(tmp)/'index.html').read_text(encoding='utf-8')
            self.assertNotIn('data-archive-view="entrance"',html)
            self.assertIn('data-archive-view="list"',html);self.assertIn('data-archive-view="digest"',html)

    def test_offline_refresh_uses_current_generator_and_counts_existing_index_issue_as_readable(self):
        from screen_backup import save_entrance
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            with closing(app.database(folder)) as db:
                app.save_article(db,'SampleBoard',dict(aid='Sample01',title='title',full_content='body',pass_format_check=True),site='PTT2',source_index=1)
                save_entrance(db,'PTT2','SampleBoard',[dict(rows=[[['saved entrance',[]]]],screen='saved entrance')])
                issue_records.record(db,'PTT2','SampleBoard',1,None,'query failed');db.commit()
                original=db.execute('SELECT * FROM articles').fetchall()
            (folder/'index.html').write_text('obsolete HTML',encoding='utf-8')
            job=SimpleNamespace(path=folder/'logs'/'synthetic.log',event=Mock(),error=Mock())
            with patch.object(app,'JobLog',return_value=job),patch.object(app,'STATE',{}):
                app.export_existing(folder)
                self.assertEqual(app.STATE['result'],'done')
            html=(folder/'index.html').read_text(encoding='utf-8')
            self.assertIn('id="view-switch"',html);self.assertIn('saved entrance',html);self.assertNotIn('<h3>第 ',html)
            with closing(app.database(folder)) as db:self.assertEqual(db.execute('SELECT * FROM articles').fetchall(),original)
            event=next(call for call in job.event.call_args_list if call.args[0]=='offline_records')
            self.assertEqual(event.kwargs['unreadable'],0);self.assertEqual(event.kwargs['readable_with_history'],1)


class DigestHeaderFidelityTests(unittest.TestCase):
    def render_fixture(self,content):
        import digest_archive as d
        from tests.test_digest import node
        tmp=self.enterContext(tempfile.TemporaryDirectory());folder=Path(tmp)
        with closing(app.database(folder)) as db:
            d.save_directory(db,'PTT2','Fixture','',[node('1',title='Directory label')]);n=d.entries(db,'PTT2','Fixture')[0]
            rows=content.splitlines()
            post=dict(full_content=content,title='Directory label',ansi_lines={str(i):[[r,['f2']]] for i,r in enumerate(rows)},ansi_coverage={'total':len(rows),'matched':len(rows)},ansi_diagnostics={'reached_end':True})
            d.save_body(db,'PTT2','Fixture',n,post)
            before=db.execute('SELECT data FROM digest_bodies').fetchall()
            d.export_digest(db,folder,'PTT2','Fixture')
            self.assertEqual(db.execute('SELECT data FROM digest_bodies').fetchall(),before)
            return (folder/'digest'/d.article_name('PTT2','Fixture',n)).read_text(encoding='utf-8')
    def test_headerless_source_does_not_gain_title_or_board_metadata(self):
        html=self.render_fixture('Original first line\nColored body without a header')
        self.assertNotIn('<dl class="article-meta">',html)
        self.assertIn('Original first line',html);self.assertIn('Colored body without a header',html)
        self.assertIn('class="ansi-run f2"',html);self.assertIn('id="back"',html)
    def test_partial_header_is_preserved_without_inventing_missing_fields(self):
        html=self.render_fixture('標題 Source line\nBody without author or time')
        self.assertNotIn('<dl class="article-meta">',html)
        self.assertIn('Source line',html);self.assertIn('Body without author or time',html)
    def test_genuine_standard_header_remains_visible(self):
        html=self.render_fixture('作者 FixtureUser 看板 Fixture\n標題 Directory label\n時間 Sat Dec 5 01:00:00 2026\n────────────────\nOriginal body')
        self.assertIn('<dl class="article-meta">',html)
        self.assertIn('<dt>作者</dt>',html);self.assertIn('FixtureUser',html)
        self.assertIn('<dt>標題</dt>',html);self.assertIn('Original body',html)
