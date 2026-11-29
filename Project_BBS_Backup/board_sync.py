"""List ratings with bounded identity verification; never rename articles."""
import json,re
from hashlib import sha256
from article_metadata import author_id, posting_date, parse_date, list_month_day

def title_key(value):
    return re.sub(r'^(?:\s*(?:re|r)\s*:\s*)+', '', str(value or ''),flags=re.I).strip()

def restore_article_titles(db):
    changes=[]
    for site,board,aid,data in db.execute("SELECT site,board,aid,data FROM articles WHERE data LIKE '%original_header_title%'").fetchall():
        try:post=json.loads(data)
        except (ValueError,TypeError):continue
        if not isinstance(post,dict):continue
        original=post.get('original_header_title')
        if post.get('list_metadata_source')!='verified_board_list' or not isinstance(original,str) or not original:continue
        post['title']=post.pop('original_header_title')
        changes.append((post['title'],json.dumps(post,ensure_ascii=False),site,board,aid))
    with db:db.executemany('UPDATE articles SET title=?,data=? WHERE site=? AND board=? AND aid=?',changes)
    return len(changes)

def row_fingerprint(row):
    identity=[row['index'],author_id(row['author']).casefold(),list_month_day(row['list_date']),row['title']]
    return sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()


def compatible_title(post_title, list_title):
    # Only a substantial literal prefix is accepted as list clipping. Short,
    # empty, edited, or encoding-damaged titles require an AID query.
    left,right=title_key(post_title),title_key(list_title)
    if left==right and right:return 'title'
    if len(right)>=16 and left.startswith(right):return 'clipped_title'
    return None


def sync_list_rows(db,site,board,snapshot,*,check_stop=lambda:None,resolve_identity=None):
    if snapshot.get('board')!=board or snapshot.get('complete') is not True:raise ValueError('Incomplete list snapshot')
    rows={}
    for row in snapshot.get('rows',[]):
        if row['index'] in rows:raise ValueError('Duplicate list index')
        rows[row['index']]=row
    changes=[];unmatched=[];matched=0;blank=0;missing_rows=0;updated=0
    verified_queries=0;cached=0;reasons={}
    for aid,index,data in db.execute('SELECT aid,source_index,data FROM articles WHERE site=? AND board=?',(site,board)).fetchall():
        check_stop();row=rows.get(index)
        if not row or row.get('metadata_source')!='verified_board_list':missing_rows+=1;continue
        post=json.loads(data);day=list_month_day(post.get('list_date'))
        if day is None:
            display,_=posting_date(post,post.get('full_content',''),site=site,board=board,aid=aid)
            parsed=parse_date(display);day=(parsed.month,parsed.day) if parsed else None
        same_author=author_id(post.get('author')).casefold()==author_id(row['author']).casefold()
        same_date=day is not None and day==list_month_day(row['list_date'])
        method=compatible_title(post.get('original_header_title') or post.get('title'),row['title'])
        fingerprint=row_fingerprint(row)
        proof=post.get('list_identity') or {}
        if same_author and same_date and not method:
            if proof==dict(index=index,aid=aid,fingerprint=fingerprint,method='aid_query'):
                method='cached_aid';cached+=1
            elif resolve_identity is not None:
                check_stop()
                current=resolve_identity(index)
                if (current and current.get('index')==index and current.get('aid')==aid
                        and all(current.get(k)==row.get(k) for k in ('author','title','list_date'))):
                    method='aid_query';verified_queries+=1
                    post['list_identity']=dict(index=index,aid=aid,fingerprint=fingerprint,method='aid_query')
                    # The query is newer than the scanned row; retain its count.
                    row=dict(row,push_number=current.get('push_number'))
        if not (same_author and same_date and method):
            unmatched.append(index)
            reasons[str(index)]='author_or_date_mismatch' if not (same_author and same_date) else 'identity_not_verified'
            continue
        matched+=1;blank+=row.get('push_number') is None
        post['push_number']=row.get('push_number');post['list_date']=row['list_date'];post['list_metadata_source']='verified_board_list'
        encoded=json.dumps(post,ensure_ascii=False)
        if encoded!=data:changes.append((encoded,site,board,aid));updated+=1
        if method=='aid_query':
            # Preserve verified identity work if the connection drops later.
            with db:db.executemany('UPDATE articles SET data=? WHERE site=? AND board=? AND aid=?',changes)
            changes.clear()
    with db:db.executemany('UPDATE articles SET data=? WHERE site=? AND board=? AND aid=?',changes)
    return dict(updated=updated,matched=matched,station_blank=blank,missing_rows=missing_rows,unmatched=unmatched,identity_queries=verified_queries,cached_identities=cached,unmatched_reasons=reasons)
