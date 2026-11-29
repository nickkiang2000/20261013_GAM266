"""Verified screen sequences; deliberately separate from merged article text."""
from copy import deepcopy
from hashlib import sha256
import json

class PageSequence:
    def __init__(self):self.pages=[];self.repeats=0
    def add(self, rows, extent):
        if not extent or len(rows)!=24:raise ValueError('逐頁原貌缺少完整畫面或閱讀列')
        page=extent['page']
        if not self.pages and (page!=1 or extent['first']!=1):raise ValueError('逐頁原貌未從第一頁開始')
        if self.pages:
            previous=self.pages[-1]['extent']
            if page not in (previous['page'],previous['page']+1):raise ValueError('逐頁原貌頁序不連續')
            if previous.get('pages') and extent.get('pages')!=previous['pages']:raise ValueError('逐頁原貌總頁數變更')
            if page==previous['page']:
                self.repeats+=1
                if (self.repeats>3 or extent==previous or extent['percent']!=100 or
                        previous['percent']>=100 or page!=extent['pages']):raise ValueError('逐頁原貌翻頁未前進')
                self.pages.pop()
            else:self.repeats=0
        self.pages.append(dict(rows=deepcopy(rows),extent=dict(extent)))
        return extent['percent']==100 and page==extent['pages']

def same_pages(left,right):
    from ccns_session import visible_runs
    return len(left)==len(right) and all(a['extent']==b['extent'] and
        [visible_runs(r) for r in a['rows']]==[visible_runs(r) for r in b['rows']] for a,b in zip(left,right))

def render_pages(pages,*,show_page_numbers=True):
    from ansi_style import render_run, ANSI_STYLE
    sections=[]
    for i,page in enumerate(pages,1):
        lines=[''.join(render_run(text,style) for text,style in row) for row in page['rows']]
        heading='<h3>第 '+str(i)+' 頁</h3>' if show_page_numbers else ''
        sections.append('<section class="screen-page">'+heading+'<pre class="ansi-screen">'+ '\n'.join(lines)+'</pre></section>')
    return '<style>'+ANSI_STYLE+'.ansi-screen{white-space:pre;overflow:auto;background:#000;color:#c0c0c0;font:20px/.96 MingLiU,PMingLiU,monospace;font-variant-ligatures:none}.screen-page{margin:1em 0}</style>'+''.join(sections)

def save_entrance(db,site,board,pages):
    if not pages:return None
    encoded=json.dumps(pages,ensure_ascii=False,sort_keys=True)
    digest=sha256(encoded.encode()).hexdigest()
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS board_entrances(site TEXT,board TEXT,digest TEXT,data TEXT,created REAL,PRIMARY KEY(site,board,digest))')
        db.execute("INSERT OR IGNORE INTO board_entrances VALUES(?,?,?,?,strftime('%s','now'))",(site,board,digest,encoded))
    return digest

def entrance_html(db,site,board,*,standalone=False):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='board_entrances'").fetchone():return ''
    rows=db.execute('SELECT data,created FROM board_entrances WHERE site=? AND board=? ORDER BY created DESC,rowid DESC',(site,board)).fetchall()
    if not rows:return ''
    if standalone:
        latest=render_pages(json.loads(rows[0][0]),show_page_numbers=False)
        history=''.join('<details><summary>版本 '+str(len(rows)-i)+'</summary>'+render_pages(json.loads(data),show_page_numbers=False)+'</details>' for i,(data,_) in enumerate(rows[1:],1))
        return '<div class="entrance-current">'+latest+'</div>'+('<details class="entrance-history"><summary>歷次進版畫面</summary>'+history+'</details>' if history else '')
    return '<details class="board-entrance"><summary>進版畫面（靜態原貌／歷次版本）</summary>'+''.join(
        '<details><summary>版本 '+str(len(rows)-i)+'</summary>'+render_pages(json.loads(data))+'</details>' for i,(data,_) in enumerate(rows))+'</details>'
