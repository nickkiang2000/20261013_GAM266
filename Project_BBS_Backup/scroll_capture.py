"""Join scrolling screens by visible overlap, independently of footer line offsets."""
from collections import deque
from PyPtt import screens


def station_clock_row(row):
    """Normalize only the observed PTT reader clock template; keep paint and count."""
    import re
    from datetime import datetime
    from itertools import groupby
    text,runs=row
    match=re.fullmatch(r'現在已經(?P<clock>\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2} (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun))了,時間是不會等待任何人的,而你只不過是\d+人之一',text)
    if not match:return row,None
    clock=match['clock']
    try:
        moment=datetime.strptime(clock[:19],'%m/%d/%Y %H:%M:%S')
        if ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][moment.weekday()]!=clock[-3:]:return row,None
    except ValueError:return row,None
    start,end=match.span('clock');normalized=text[:start]+'00/00/0000 00:00:00 Xxx'+text[end:]
    if not runs:return (normalized,()),clock
    styles=[tuple(style) for value,style in runs for _ in value]
    if ''.join(value for value,style in runs)!=text or len(styles)!=len(text):return row,None
    cells=list(zip(normalized,styles));packed=tuple((''.join(char for char,style in group),key) for key,group in groupby(cells,key=lambda pair:pair[1]))
    return (normalized,packed),clock


def station_control_row(row):
    """Comparison-only keys for two explicit PTT control-code guide fields.

    Caller must have observed the station's personalization footer. All literal
    labels and paint remain significant; archived rows keep the observed value.
    """
    import re
    from datetime import datetime
    from itertools import groupby
    text,runs=row
    online=re.fullmatch(r' *線上總人數 \*\*u +(?P<value>[1-9][0-9]{0,8})',text)
    clock=re.fullmatch(r' *中原標準時間 \*\*t +(?P<value>\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2} (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun))',text)
    match=online or clock
    if not match:return row,None,None
    value=match['value'];kind='station_online_users' if online else 'station_control_clock'
    if clock:
        try:
            date=datetime.strptime(value[:19],'%m/%d/%Y %H:%M:%S')
            if ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][date.weekday()]!=value[-3:]:return row,None,None
        except ValueError:return row,None,None
    start,end=match.span('value');styles=[tuple(style) for part,style in runs for _ in part] if runs else [()]*len(text)
    if len(styles)!=len(text) or runs and ''.join(part for part,_ in runs)!=text or len(set(styles[start:end]))!=1:return row,None,None
    replacement='0' if online else '00/00/0000 00:00:00 Xxx'
    normalized=text[:start]+replacement+text[end:]
    styles=styles[:start]+[styles[start]]*len(replacement)+styles[end:]
    packed=tuple((''.join(char for char,_ in group),style) for style,group in groupby(zip(normalized,styles),key=lambda p:p[1]))
    return (normalized,packed if any(styles) else ()),kind,value


def padding(row):
    text, runs = row
    return not text.strip() and not any(token.startswith('b') for _, style in runs for token in style)


def visible_row(row):
    """Remove only trailing backspace residue after terminal rendering.

    Interior controls and all spaces remain untouched. Colored text must
    still describe the same visible string; raw traffic stays in diagnostics.
    """
    text, runs = row
    visible = text.rstrip('\x08')
    if visible == text:
        return text, runs
    painted = ''.join(value for value, _ in runs)
    if not runs or painted == visible:
        return visible, runs
    if painted != text:
        return text, runs
    trimmed = []
    offset = 0
    for value, style in runs:
        if offset >= len(visible):
            break
        trimmed.append((value[:len(visible)-offset], style))
        offset += len(value)
    return visible, tuple(trimmed)


def wrap_prefix(row):
    text, runs = row
    last = text.rstrip(' ')
    if not last.endswith('\\') or screens._cell_len(last.replace('\x08', '')) not in (78, 79, 80):
        return None
    glyph = len(last) - 1
    prefix = []
    offset = 0
    for value, style in runs:
        if offset <= glyph < offset + len(value):
            if set(style) != {'f7', 'hl'}:
                return None
            if glyph > offset:
                prefix.append((value[:glyph-offset], style))
            return last[:-1], tuple(prefix)
        prefix.append((value, style))
        offset += len(value)
    return None


def painted_key(row):
    from itertools import groupby
    text, runs = row
    if not runs: return row
    cells=[]
    for value, style in runs:
        for char in value:
            # Foreground and intensity do not paint an ordinary space. Keep
            # every background and unknown attribute so visible fills cannot merge.
            space_style=tuple(token for token in style if token!='hl' and not (len(token)==2 and token[0]=='f' and token[1] in '01234567'))
            cells.append((char, space_style if char==' ' else style))
    if ''.join(char for char,_ in cells) != text: return row
    normalized=[]
    for style, group in groupby(cells,key=lambda cell:cell[1]):
        normalized.append((''.join(char for char,_ in group),style))
    return text, tuple(normalized) if any(style for _,style in normalized) else ()


def viewport_key(row):
    """Comparison-only key for corroborated redraws; retain painted end cells.

    Actual archived rows are never stripped. A shorter trailing unpainted margin
    can arise when the same source row is repainted in another viewport.
    """
    text,runs=painted_key(row)
    styles=[style for value,style in runs for _ in value] if runs else [()]*len(text)
    if len(styles)!=len(text):return text,tuple((value,tuple(style)) for value,style in runs)
    stop=len(text)
    while stop and text[stop-1]==' ' and not styles[stop-1]:stop-=1
    return text[:stop],tuple(styles[:stop])


def edge_extension(a, b, *, allow_background=False):
    """Choose an observed longer row, never deleting painted background cells."""
    def parts(row):
        text,runs=row
        left=len(text)-len(text.lstrip(' '));right=len(text)-len(text.rstrip(' '))
        stop=len(text)-right if right else len(text)
        styles=[style for value,style in runs for _ in value] if runs else [()]*len(text)
        if len(styles)!=len(text):return None
        core=(text[left:stop],tuple((text[i],styles[i]) for i in range(left,stop)))
        return left,right,core,styles
    x,y=parts(a),parts(b)
    if x is None or y is None or x[2]!=y[2]:return None
    if x[0]<=y[0] and x[1]<=y[1]:short,long,small,large=a,b,x,y
    elif y[0]<=x[0] and y[1]<=x[1]:short,long,small,large=b,a,y,x
    else:return None
    if short[0]==long[0]:return None
    # Added cells must be ordinary spacing. Keep all raw observations in diagnostics.
    indices=list(range(large[0]-small[0]))
    if large[1]>small[1]:indices+=list(range(len(long[0])-(large[1]-small[1]),len(long[0])))
    if not allow_background and any(any(token.startswith('b') for token in large[3][i]) for i in indices):return None
    return long


def overlap_candidates(previous, current):
    """Require matching text AND color, with at least two distinct text anchors."""
    return [size for size in range(2, min(len(previous), len(current)) + 1)
            if previous[-size:] == current[:size]
            and len({text for text, _ in current[:size] if text.strip()}) >= 2]


class ScrollCapture:
    def __init__(self):
        self.rows = []
        self.ccns_terminal_wrap = False
        self.ccns_previous_observed = None
        self.dynamic_clock=False;self.dynamic_observations=set();self.tail_repaint_rows=set()
        self.previous = None
        self.last_range = None
        self.end = None
        self.waiting = 0
        self.moves = deque(maxlen=12)
        self.initial_extra = 0
        self.result = None
        self.error = None
        self.revision = 0
        self.known_markers = {}
        self.offsets = deque(maxlen=12)
        self.counted_prefix = 0
        self.prefix_lines = 0
        self.wrapped_lines = []
        self.first_failure = None
        self.last_accepted = None
        self.end_without_extent = False
        self.last_failure = None
        self.trailing_controls_removed = 0
        self.end_padding_rows = 0
        self.expected_end_lines = None
        self.edge_votes = {}
        self.edge_repaired_rows = set()
        self.viewport_edge_reused_rows = set()
        self.confirmed_repaint_rows = set()
        self.blank_source_advances = 0
        self.repaint_last_probe = None
        self.repaint_probe_repeats = 0
        self.range_reconciliations = []
        self.sparse_probes = {}
        self.sparse_initial_seams = []
        self.dynamic_controls = {}
        self.layout_views = []
        self.layout_proof = None
        self.layout_trimmed = False

    def dynamic_key(self,row):
        if self.dynamic_clock:
            row,value=station_clock_row(row)
            if value:self.dynamic_observations.add(value)
            row,kind,value=station_control_row(row)
            if kind:self.dynamic_controls.setdefault(kind,set()).add(value)
        return row

    @staticmethod
    def fold(rows):
        result = []
        text, runs = '', ()
        continuing = False
        for row in rows:
            row = visible_row(row)
            marker = wrap_prefix(row)
            if marker is not None:
                text += marker[0]
                runs += marker[1]
                continuing = True
            else:
                result.append((text + row[0], runs + row[1]))
                text, runs = '', ()
                continuing = False
        return result, continuing

    def comparison_key(self,row):
        return painted_key(self.dynamic_key(row))

    def row_key(self, row):
        row=self.dynamic_key(row)
        text, runs = row
        marker = wrap_prefix(row)
        base = marker[0] if marker else text.rstrip(' ').removesuffix('\\')
        if marker:
            self.known_markers[base] = marker[1]
        if base in self.known_markers and text.rstrip(' ') in (base, base + '\\'):
            text, runs = base, self.known_markers[base]
        # Adjacent SGR runs with the same color are equivalent.
        merged = []
        for value, style in runs:
            if merged and merged[-1][1] == style:
                merged[-1] = (merged[-1][0] + value, style)
            else:
                merged.append((value, style))
        return text, tuple(merged)

    def seam(self, current):
        previous = [painted_key(self.row_key(row)) for row in self.previous]
        observed = [painted_key(self.row_key(row)) for row in current]
        candidates = overlap_candidates(previous, observed)
        if candidates:
            return [(size, 0) for size in candidates]
        # A bottom cell outside the footer's advertised extent can be blank
        # until the next redraw. Require unique overlap and two text anchors.
        folded, pending = self.fold(self.previous)
        allowance = (max(0, len(folded) + int(pending) - (self.last_range[1]-self.last_range[0]+1))
                     if self.last_range else 0)
        choices = []
        for trim in range(1, min(allowance, len(previous)-2) + 1):
            if not all(padding(row) for row in self.previous[-trim:]):
                break
            choices.extend((size, trim) for size in overlap_candidates(previous[:-trim], observed))
        return choices

    def resolve_ambiguity(self, choices, first):
        if (len(choices) <= 1 or first is None or self.last_range is None
                or len(self.offsets) < 2 or self.offsets[-1] != self.offsets[-2]):
            return choices, False
        advance = first - self.last_range[0]
        if advance <= 0:
            return choices, False
        supported = []
        for overlap, trim in choices:
            removed = len(self.previous) - trim - overlap
            lines, pending = self.fold(self.previous[:removed])
            if not pending and len(lines) == advance:
                supported.append((overlap, trim))
        return (supported, True) if len(supported) == 1 else (choices, False)

    def source_advance_seam(self, current, first, last):
        # Three already connected windows establish the source/physical relation.
        # Only established, unpainted empty lines may advance without text anchors.
        if (self.revision < 3 or self.last_range is None or first is None or last is None): return []
        advance = first-self.last_range[0]
        end_advance = last-self.last_range[1]
        if advance <= 0 or end_advance <= 0: return []
        wrapped_transition = end_advance != advance
        if wrapped_transition:
            # A long source line can occupy two physical rows. Crossing its
            # complete wrap removes two display rows but only one source row.
            # Require established offsets and exact source extents on BOTH views.
            before_fold, before_pending = self.fold(self.previous)
            after_fold, after_pending = self.fold(current)
            if (len(self.offsets)<2 or self.offsets[-1]!=self.offsets[-2]
                    or before_pending or after_pending
                    or len(before_fold)!=self.last_range[1]-self.last_range[0]+1
                    or len(after_fold)!=last-first+1):return []
        if current == self.previous:
            # An established run of truly empty lines is still article content.
            # Painted blanks and repeated nonempty art do not take this path.
            if (len(self.offsets) >= 2 and self.offsets[-1] == self.offsets[-2]
                    and 0 < advance <= len(current)-2
                    and all(padding(row) for row in current)):
                self.blank_source_advances += advance
                return [(len(current)-advance, 0)]
            return []
        before=[painted_key(self.row_key(row)) for row in self.previous]
        after=[painted_key(self.row_key(row)) for row in current]
        candidates=[]
        for overlap in range(2,min(len(before),len(after))):
            removed=len(before)-overlap
            lines,pending=self.fold(self.previous[:removed])
            if not pending and len(lines)==advance and before[-overlap:]==after[:overlap]:
                if wrapped_transition:
                    suffix,unfinished=self.fold(current[overlap:])
                    shared,incomplete=self.fold(current[:overlap])
                    if (unfinished or incomplete or len(suffix)!=end_advance
                            or not any(wrap_prefix(row) for row in self.previous[:removed])
                            or not any(row[0].strip() for row in shared)):continue
                candidates.append((overlap,0))
        if wrapped_transition and len(candidates)==1:
            self.range_reconciliations.append(dict(first=first,last=last,physical_prefix=len(before)-candidates[0][0],source_advance=advance,method='complete_wrap_crossing'))
        return candidates if len(candidates)==1 else []

    def initial_sparse_seam(self, current, first, last):
        """Two numbered movements corroborate one unique anchor near the start.

        All overlapping glyphs and paint must agree. Unchanged/all-blank views,
        wrapped ranges, changed anchors and unnumbered screens remain pending.
        """
        if (self.revision not in (1,2) or not self.last_range or first is None or last is None
                or self.last_range[0] is None or self.last_range[1] is None):return []
        advance=first-self.last_range[0]
        if not 0<advance<len(self.previous)-1 or last-self.last_range[1]!=advance:return []
        if (len(self.previous)!=self.last_range[1]-self.last_range[0]+1
                or len(current)!=last-first+1 or current==self.previous
                or any(wrap_prefix(r) for r in (*self.previous,*current))):return []
        before=[painted_key(self.row_key(r)) for r in self.previous]
        after=[painted_key(self.row_key(r)) for r in current]
        size=len(before)-advance
        if before[-size:]!=after[:size]:return []
        anchors={r for r in after[:size] if r[0].strip()}
        if len(anchors)!=1:return []
        anchor=next(iter(anchors))
        if before.count(anchor)!=1 or after.count(anchor)!=1:return []
        # Both source labels and the unique anchor must move by the same amount.
        if before.index(anchor)-after.index(anchor)!=advance:return []
        key=(tuple(before),self.last_range,anchor)
        votes=self.sparse_probes.setdefault(key,{})
        for prior_first,prior in votes.items():
            shift=first-prior_first
            if shift>0 and shift<len(prior)-1 and prior[shift:]==after[:-shift]:
                self.sparse_initial_seams.append(dict(first=first,last=last,prior_first=prior_first,overlap=size))
                return [(size,0)]
        votes[first]=after
        return []

    def prove_visual_layout(self,rows,views):
        """Prove PTT's unmarked display expansion without joining/deleting rows.

        The standard four-row header plus blank separator and near-edge text
        continuations are only candidates. EVERY accepted viewport's first and
        last source labels must determine one unique set of boundaries.
        """
        import re
        from bisect import bisect_right
        if self.layout_trimmed or len(views)<3 or len(rows)<6 or any(wrap_prefix(r) for r in rows):return None
        if not all(re.match(r'\s*'+label+r'\s+\S',rows[i][0]) for i,label in enumerate(('作者','標題','時間'))):return None
        if not rows[3][0].strip() or not set(rows[3][0].strip())<=set('─━═-') or not padding(rows[4]):return None
        mandatory={4}
        candidates=[i for i in range(5,len(rows)) if rows[i][0].strip() and rows[i-1][0].strip()
                    and screens._cell_len(rows[i-1][0]) in (77,78,79,80)]
        constraints={}
        for begin,end,first,last in views:
            if first is None or last is None or not 0<=begin<=end<len(rows) or first<1 or last<first:return None
            for position,source in ((begin,first),(end,last)):
                required=position+1-source-sum(p<=position for p in mandatory)
                if required<0 or position in constraints and constraints[position]!=required:return None
                constraints[position]=required
        selected=[];prior=-1;count=0
        for position,required in sorted(constraints.items()):
            options=candidates[bisect_right(candidates,prior):bisect_right(candidates,position)];delta=required-count
            # Choosing only some indistinguishable boundaries would be guessing.
            if delta not in (0,len(options)):return None
            if delta:selected.extend(options)
            prior=position;count=required
        if views[0][0]!=0 or views[0][2]!=1:return None
        return dict(method='numbered_visual_layout',header_boundary=4,continuation_boundaries=selected,
                    view_count=len(views),display_rows=len(rows),source_end=views[-1][3])

    def sparse_header_seam(self,current,first,last):
        if self.revision<3 or not self.last_range or first is None or last is None or first<=self.last_range[0]:return []
        before=[self.comparison_key(r) for r in self.previous];after=[self.comparison_key(r) for r in current]
        anchors={r for r in after if r[0].strip() and before.count(r)==1 and after.count(r)==1}
        if len(anchors)!=1:return []
        anchor=next(iter(anchors));removed=before.index(anchor)-after.index(anchor)
        size=len(before)-removed
        if not 0<removed<len(before)-1 or not 2<=size<=len(after) or before[-size:]!=after[:size]:return []
        begin=len(self.rows)-size;rows=self.rows+current[size:]
        views=self.layout_views+[(begin,len(rows)-1,first,last)]
        proof=self.prove_visual_layout(rows,views)
        if not proof or proof['continuation_boundaries']:return []
        # This narrow recovery is for the observed header/separator crossing.
        old_begin=len(self.rows)-len(self.previous)
        if not old_begin<4<begin or removed-(first-self.last_range[0])!=1:return []
        key=('header',tuple(before),self.last_range,anchor);votes=self.sparse_probes.setdefault(key,{})
        for prior_first,(prior_begin,prior) in votes.items():
            shift=begin-prior_begin
            if first>prior_first and 0<shift<len(prior)-1 and prior[shift:]==after[:-shift]:
                self.range_reconciliations.append(dict(method='corroborated_header_crossing',first=first,last=last,physical_prefix=removed))
                return [(size,0)]
        votes[first]=(begin,after)
        return []

    def repair_observed_edges(self, current, first, last):
        # Require two distinct redraw positions plus unchanged neighbouring anchors.
        if (self.last_range is None or first is None or last is None or self.revision<3):return False
        advance=first-self.last_range[0]
        if advance<=0 or last-self.last_range[1]!=advance:return False
        size=len(self.previous)-advance
        if not 2<=size<=len(current):return False
        before=self.previous[-size:];after=current[:size]
        if any(wrap_prefix(row) for row in (*before,*after)):return False
        differences=[];anchors=set()
        for i,(old,new) in enumerate(zip(before,after)):
            if painted_key(self.row_key(old))==painted_key(self.row_key(new)):
                if old[0].strip():anchors.add(old[0])
            else:
                chosen=edge_extension(old,new)
                if chosen is None:return False
                differences.append((i,chosen))
        if not differences or len(differences)>2 or len(anchors)<2:return False
        if len(differences)==1 and differences[0][0]==0:
            # The top row may be repainted with different edge spacing. It is
            # already stored from the preceding full view; preserve that row.
            # All other overlap rows and at least two anchors still agree.
            current[0]=before[0]
            self.viewport_edge_reused_rows.add(first)
            return True
        ready=[]
        for i,chosen in differences:
            number=first+i;key=(number,chosen)
            self.edge_votes.setdefault(key,set()).add(first)
            if len(self.edge_votes[key])>=2:ready.append((i,chosen,number))
        if len(ready)!=len(differences):return False
        for i,chosen,number in ready:
            previous_index=advance+i
            absolute=len(self.rows)-len(self.previous)+previous_index
            self.rows[absolute]=chosen
            self.previous[previous_index]=chosen
            current[i]=chosen
            self.edge_repaired_rows.add(number)
        return True

    def confirmed_repaint_seam(self, current, first, last):
        """Retain an observed painted edge, or confirm a first-screen blank redraw.

        Two different source positions and at least three exact text/color anchors
        must identify the same row. Never replace a nonblank glyph or its color.
        """
        if self.last_range is None or first is None or last is None: return []
        advance = first-self.last_range[0]
        if advance <= 0: return []
        initial = self.revision == 1 and self.last_range[0] == 1
        if not initial and (self.revision < 3 or last-self.last_range[1] != advance): return []
        candidates = []
        for removed in range(1, len(self.previous)-1):
            overlap = len(self.previous)-removed
            if overlap > len(current): continue
            prefix, pending = self.fold(self.previous[:removed])
            if pending or not (len(prefix) == advance or (initial and len(prefix) == advance+1)): continue
            before, after = self.previous[removed:], current[:overlap]
            if any(wrap_prefix(row) for row in (*before, *after)): continue
            changes, anchors = [], set()
            for i, (old, new) in enumerate(zip(before, after)):
                if painted_key(self.row_key(old)) == painted_key(self.row_key(new)):
                    if old[0].strip(): anchors.add(old[0])
                    continue
                chosen = edge_extension(old, new, allow_background=True)
                if chosen is None and initial and padding(old) and new[0].strip(): chosen = new
                if chosen is None: break
                changes.append((i, chosen))
            else:
                if 0 < len(changes) <= 2 and len(anchors) >= 3:
                    candidates.append((removed, overlap, changes))
        if len(candidates) != 1: return []
        removed, overlap, changes = candidates[0]
        ready = []
        for i, chosen in changes:
            absolute = len(self.rows)-len(self.previous)+removed+i
            key = ('repaint', absolute, chosen)
            self.edge_votes.setdefault(key, set()).add(first)
            if len(self.edge_votes[key]) >= 2: ready.append((i, chosen, absolute))
        if len(ready) != len(changes): return []
        for i, chosen, absolute in ready:
            self.rows[absolute] = chosen
            self.previous[removed+i] = chosen
            current[i] = chosen
            self.confirmed_repaint_rows.add(absolute+1)
        return [(overlap, 0)]

    def confirm_colored_repaint(self, current, shifted, first, last):
        """A repeated repaint and distinct adjacent viewport confirm observed colors.

        Only identical glyph sequences with unique overlap may replace old paint.
        No row is added or removed here. Caller proves a second identical repaint.
        """
        if self.previous is None or self.last_range is None or first is None:return []
        old=self.previous
        matches=[k for k in range(3,min(len(old),len(current))+1)
                 if [viewport_key(r)[0] for r in old[-k:]]==[viewport_key(r)[0] for r in current[:k]]
                 and len({viewport_key(r)[0] for r in current[:k] if r[0].strip()})>=3]
        if len(matches)!=1:return []
        k=matches[0];changes=[i for i in range(k) if old[-k+i]!=current[i]]
        # Colors must be independently visible from the preceding source position.
        anchors=overlap_candidates([viewport_key(r) for r in shifted],[viewport_key(r) for r in current])
        if len(anchors)!=1 or not changes or max(changes)>=anchors[0]:return []
        # A source shift must agree with the established physical/logical prefix.
        removed=len(old)-k;prefix,pending=self.fold(old[:removed])
        if pending:return []
        if first-self.last_range[0]!=len(prefix):
            # A wrapped/clipped first-range label can lag one source row.
            # Require the end range, new logical suffix and established offset
            # to independently corroborate the exact physical seam.
            suffix,unfinished=self.fold(current[k:])
            stable=len(self.offsets)>=2 and self.offsets[-1]==self.offsets[-2]
            if (not stable or last is None or self.last_range[1] is None or unfinished
                    or not suffix or last-self.last_range[1]!=len(suffix)
                    or abs(first-self.last_range[0]-len(prefix))!=1):return []
            self.range_reconciliations.append(dict(first=first,last=last,physical_prefix=len(prefix),source_advance=first-self.last_range[0]))
        repaired=[]
        for i in changes:
            absolute=len(self.rows)-k+i
            self.rows[absolute]=current[i];self.previous[len(old)-k+i]=current[i]
            self.confirmed_repaint_rows.add(absolute+1);repaired.append(absolute+1)
        return repaired

    def confirm_tail_repaint(self,current,shifted,repeat):
        """Adopt only observed colors corroborated by a distinct shifted viewport.

        Glyphs, row order and body length cannot change. EOF identity/extent and
        stable repeated End are checked by the caller before this repair.
        """
        if self.result is None or self.error or current!=repeat:return []
        def trim(rows):
            rows=list(rows)
            while rows and padding(rows[-1]):rows.pop()
            return rows
        target=trim(current);known=trim(self.rows)
        if len(target)<3 or len(target)>len(known):return []
        before=known[-len(target):]
        if [r[0] for r in before]!=[r[0] for r in target]:return []
        changes=[i for i,(old,new) in enumerate(zip(before,target)) if self.comparison_key(old)!=self.comparison_key(new)]
        anchors={old[0] for old,new in zip(before,target) if old[0].strip() and self.comparison_key(old)==self.comparison_key(new)}
        overlap=overlap_candidates([self.comparison_key(r) for r in shifted],[self.comparison_key(r) for r in current])
        if not changes or len(anchors)<3 or len(overlap)!=1 or max(changes)>=overlap[0]:return []
        start=len(known)-len(target);updated=list(self.rows)
        for i in changes:updated[start+i]=target[i]
        folded,pending=self.fold(updated)
        if pending or len(folded)!=len(self.result):return []
        self.rows=updated;self.result=folded
        previous_start=len(self.rows)-len(self.previous)
        for i in changes:
            absolute=start+i
            if absolute>=previous_start:self.previous[absolute-previous_start]=target[i]
            self.tail_repaint_rows.add(absolute+1)
        return [start+i+1 for i in changes]

    def record_failure(self, current, first, last, reason):
        snapshot = {'accepted': list(self.previous), 'observed': list(current),
                    'accepted_range': self.last_range, 'reported': [first, last], 'reason': reason}
        if self.first_failure is None:
            self.first_failure = snapshot
        self.last_failure = snapshot
        probe=(first,last,current)
        self.repaint_probe_repeats=self.repaint_probe_repeats+1 if probe==self.repaint_last_probe else 1
        self.repaint_last_probe=probe

    @staticmethod
    def merge_ccns_repaint(old,new):
        """Retain observed foreground/intensity through default-color redraws."""
        from itertools import groupby

        def cells(row):
            return [style for value,style in row[1] for _ in value] if row[1] else [()] * len(row[0])

        def foreground(style):
            return next((t for t in style if t in ('f0','f1','f2','f3','f4','f5','f6','f7')), 'f7')

        merged=[]
        for char,a,b in zip(old[0],cells(old),cells(new)):
            fa,fb=foreground(a),foreground(b)
            stable=lambda style,fg:tuple(t for t in style if t not in (fg,'hl'))
            if stable(a,fa)!=stable(b,fb):return None
            if char==' ':
                merged.append((char,a))
                continue
            if fa!=fb and 'f7' not in (fa,fb):return None
            chosen=max((a,b),key=lambda style:(foreground(style)!='f7','hl' in style))
            if char=='\\' and chosen!=a and (wrap_prefix(old) or wrap_prefix(new)):return None
            merged.append((char,chosen))
        runs=tuple((''.join(c for c,_ in group),style)
                   for style,group in groupby(merged,key=lambda cell:cell[1]))
        return old[0],runs

    def ccns_repaint_seam(self,current,first,last,at_end):
        if not self.ccns_terminal_wrap or not self.last_range or first is None or last is None:
            return []
        old_first,old_last=self.last_range
        previous=self.previous
        advance=first-old_first
        if advance<=0 or last<old_last:return []
        placements=[]
        for size in range(3,min(len(previous),len(current)-1)+1):
            removed=len(previous)-size
            shared=list(zip(previous[removed:],current[:size]))
            if any(a[0]!=b[0] for a,b in shared):continue
            observed=self.ccns_previous_observed
            if observed is None or len(observed)!=len(previous):continue
            witnesses=list(zip(observed[removed:],current[:size]))
            if len({a[0] for a,b in witnesses if a[0].strip() and painted_key(a)==painted_key(b)})<3:continue
            prefix,pending=self.fold(previous[:removed])
            if pending or len(prefix)!=advance:continue
            before,before_pending=self.fold(previous)
            after,after_pending=self.fold(current)
            if len(before)+int(before_pending)!=old_last-old_first+1:continue
            if len(after)+int(after_pending)!=last-first+1 or at_end and after_pending:continue
            merged=[a if painted_key(a)==painted_key(b) else self.merge_ccns_repaint(a,b) for a,b in shared]
            if any(row is None for row in merged):continue
            # Two independently rendered positions can disprove a carried
            # foreground color. Compare raw windows, not a prior merge.
            for i,(a,b) in enumerate(witnesses):
                if painted_key(a)==painted_key(b):
                    merged[i]=b
            if any(bool(wrap_prefix(a))!=bool(wrap_prefix(m)) for (a,_),m in zip(shared,merged)):continue
            placements.append((size,merged))
        if len(placements)!=1:return []
        size,merged=placements[0]
        self.rows[-size:]=merged
        current[:size]=merged
        self.range_reconciliations.append(dict(first=first,last=last,method='ccns_foreground_repaint'))
        return [(size,0)]

    def ccns_wrapped_start_padding(self,current,first,last):
        previous=self.previous
        if (not self.ccns_terminal_wrap or self.last_range is None
                or first!=2 or self.last_range[0]!=1 or last!=self.last_range[1]+1
                or len(previous)!=len(current) or len(previous)!=last
                or not padding(previous[-1]) or not padding(current[-1])
                or padding(current[-2]) or wrap_prefix(current[-2])
                or wrap_prefix(previous[0])):
            return []
        if sum(wrap_prefix(row) is not None for row in previous)!=1:return []
        before=[self.comparison_key(row) for row in previous[:-1]]
        after=[self.comparison_key(row) for row in current]
        expected=len(previous)-2
        if overlap_candidates(before,after)!=[expected]:return []
        if len({row[0] for row in after[:expected] if row[0].strip()})<3:return []
        self.range_reconciliations.append(dict(first=first,last=last,method='ccns_wrapped_start_padding'))
        return [(expected,1)]

    def ccns_final_wrap_seam(self,current,first,last):
        if not self.ccns_terminal_wrap or not self.last_range or first is None:
            return []
        old_first,old_last=self.last_range
        previous=self.previous
        if (first!=old_first+1 or last!=old_last or len(current)!=len(previous)
                or len(previous)<4 or not padding(current[-1])
                or wrap_prefix(previous[-1]) is None or current[-2]!=previous[-1]):
            return []
        pairs=list(zip(previous[1:],current[:-1]))
        if any(old[0]!=new[0] for old,new in pairs):return []
        changes=[i for i,(old,new) in enumerate(pairs) if painted_key(old)!=painted_key(new)]
        if len(changes)>1 or any(pairs[i][0][0]!='--' for i in changes):return []
        if len({old[0] for old,new in pairs if old==new and old[0].strip()})<2:return []
        folded,pending=self.fold(self.rows+current[-1:])
        if pending or len(folded)!=last:return []
        for i in changes:
            # The complete terminal redraw supplies the separator's color.
            self.rows[len(self.rows)-len(previous)+i+1]=current[i]
        return [(len(previous)-1,0)]

    def observe(self, styled, first, last, at_end, *, start_verified=False):
        self.result = None
        if styled is None:
            self.waiting += 1
            self.error = 'colors_unavailable'
            return
        raw = [(str(row), tuple((text, tuple(style)) for text, style in row.color_runs)) for row in styled]
        current = [visible_row(row) for row in raw]
        ccns_observed=current[:] if self.ccns_terminal_wrap else None
        self.trailing_controls_removed += sum(len(old[0])-len(new[0]) for old, new in zip(raw, current))
        if self.previous is None:
            if first != 1 and not (start_verified and first is None and last is None):
                self.error = 'missing_start'
                self.waiting += 1
                return
            self.rows = current[:]
            self.previous = current
            self.last_range = (first, last) if first is not None else None
            self.last_accepted = current
            folded, pending = self.fold(current)
            # A first screen can expose one extra source line. A blank final
            # cell alone cannot establish that offset.
            self.initial_extra = int(last is not None and bool(current) and len(folded) + int(pending) == last + 1 and not padding(current[-1]))
            self.revision += 1
        elif current == self.previous and ((first, last) == self.last_range or first is None):
            pass
        else:
            choices = self.seam(current)
            if not choices:
                choices=self.ccns_wrapped_start_padding(current,first,last)
            if not choices and at_end:
                choices=self.ccns_final_wrap_seam(current,first,last)
            if not choices:
                choices=self.ccns_repaint_seam(current,first,last,at_end)
            if not choices and self.repair_observed_edges(current, first, last):
                choices = self.seam(current)
            candidates = [size for size, _ in choices]
            choices, resolved = self.resolve_ambiguity(choices, first)
            if not choices:
                choices = self.confirmed_repaint_seam(current, first, last)
            if not choices and self.repaint_probe_repeats>=2 and self.repaint_last_probe is not None:
                prior_first,prior_last,prior_rows=self.repaint_last_probe
                if first is not None and prior_first is not None and first>prior_first:
                    if self.confirm_colored_repaint(current,prior_rows,first,last):choices=self.seam(current)
            if not choices:
                choices = self.initial_sparse_seam(current, first, last)
            if not choices:
                choices = self.sparse_header_seam(current, first, last)
            if not choices:
                choices = self.source_advance_seam(current, first, last)
                resolved = bool(choices)
            self.moves.append({'reported': [first, last], 'overlaps': candidates,
                               'padding_trims': [trim for _, trim in choices],
                               'resolved_by_source_advance': resolved,
                               'selected_overlap': choices[0][0] if len(choices) == 1 else None})
            if len(choices) != 1 or (first is not None and self.last_range and first < self.last_range[0]):
                self.record_failure(current, first, last, 'overlap_ambiguous' if candidates else 'overlap_missing')
                self.waiting += 1
                self.error = 'overlap_ambiguous' if candidates else 'overlap_missing'
                return
            overlap, trim = choices[0]
            # A fully identical window with advancing source numbers could be
            # a repeated paragraph. It is not evidence that nothing was skipped.
            if overlap == len(current) and first is not None and (first, last) != self.last_range:
                self.waiting += 1
                self.error = 'repeated_window'
                self.record_failure(current, first, last, self.error)
                return
            if trim:
                self.layout_trimmed=True
                del self.rows[-trim:]
            self.rows.extend(current[overlap:])
            self.previous = current
            self.last_accepted = current
            if first is not None:
                self.last_range = (first, last)
            self.revision += 1
        self.waiting = 0
        self.repaint_probe_repeats=0
        self.repaint_last_probe=None
        self.error = None
        self.ccns_previous_observed=ccns_observed
        if first is not None and last is not None:
            view=(len(self.rows)-len(current),len(self.rows)-1,first,last)
            if not self.layout_views or self.layout_views[-1]!=view:self.layout_views.append(view)
        if not at_end:
            # Only the current viewport can be repainted on the next move.
            # Each display row without a wrap marker completes one source line.
            boundary = len(self.rows) - len(current)
            if boundary < self.counted_prefix:
                self.counted_prefix = self.prefix_lines = 0
            self.prefix_lines += sum(wrap_prefix(row) is None
                                     for row in self.rows[self.counted_prefix:boundary])
            self.counted_prefix = boundary
            if last is not None and current and wrap_prefix(self.rows[-1]) is None:
                difference = self.prefix_lines + sum(wrap_prefix(row) is None
                                                     for row in self.rows[boundary:]) - last
                anchored = (first is not None and self.revision >= 3
                            and (not boundary or wrap_prefix(self.rows[boundary-1]) is None)
                            and self.prefix_lines + 1 - first == difference)
                if not padding(current[-1]) or anchored:self.offsets.append(difference)
            return
        folded, pending = self.fold(self.rows)
        difference = len(folded) - last if last is not None else None
        if last is None:
            # Only the recognized personalized footer reaches this path.
            # PostEnd plus an unbroken, colored screen chain provides EOF
            # evidence even though the station deliberately hides numbering.
            if pending or self.previous is None or self.revision < 2 and not start_verified:
                self.error = 'end_extent_unavailable'
                return
            self.end_without_extent = True
            last = len(folded)
            difference = 0
        self.end = last
        # Source numbering is corroborating evidence. Work out the expected
        # extent from prior connected screens BEFORE considering trailing blanks.
        stable_offset = (self.offsets[-1] if len(self.offsets) >= 2
                         and self.offsets[-1] == self.offsets[-2]
                         and self.revision >= 3 and abs(self.offsets[-1]) <= len(current) else None)
        if difference == 0:
            expected = last
        elif stable_offset is not None:
            expected = last + stable_offset
        else:
            expected = last + self.initial_extra if len(folded) > last else last
        self.expected_end_lines = expected
        extra = folded[max(expected, 0):]
        if (pending or expected < 1 or len(folded) < expected
                or any(not padding(row) for row in extra)):
            proof=self.prove_visual_layout(self.rows,self.layout_views)
            if not proof or pending or len(folded)!=len(self.rows) or self.last_range!=(first,last):
                self.error = 'end_line_count_mismatch'
                return
            self.layout_proof=proof;expected=len(folded);extra=[]
            self.expected_end_lines=expected
        # Retain harmless tail blanks in the stored body, rather than refusing
        # or deleting them just to force equality with the footer count.
        self.end_padding_rows = len(extra)
        self.result = folded
        self.wrapped_lines = []
        logical = 0
        for row in self.rows:
            if wrap_prefix(row) is not None:
                if logical not in self.wrapped_lines:
                    self.wrapped_lines.append(logical)
            else:
                logical += 1

    def diagnostics(self):
        return {'method': 'screen_overlap', 'display_rows': len(self.rows),
                'waiting_frames': self.waiting, 'error': self.error,
                'initial_extra': self.initial_extra, 'moves': list(self.moves),
                'end_without_extent': self.end_without_extent,
                'complete': self.result is not None, 'observed_offsets': list(self.offsets),
                'first_failed_seam': self.first_failure, 'last_failed_seam': self.last_failure,
                'trailing_controls_removed': self.trailing_controls_removed,
                'end_padding_rows_retained': self.end_padding_rows, 'expected_end_lines': self.expected_end_lines,
                'edge_repaired_rows': sorted(self.edge_repaired_rows),
                'viewport_edge_reused_rows': sorted(self.viewport_edge_reused_rows),
                'confirmed_repaint_rows': sorted(self.confirmed_repaint_rows),
                'blank_source_advances': self.blank_source_advances,
                'visual_layout':self.layout_proof,'dynamic_control_values':{k:sorted(v) for k,v in self.dynamic_controls.items()},
                'sparse_initial_seams':list(self.sparse_initial_seams),'range_reconciliations':list(self.range_reconciliations),'tail_repaint_rows':sorted(self.tail_repaint_rows),'dynamic_clock_values':sorted(self.dynamic_observations),
                'accepted_display_rows': self.rows if self.error and self.end is not None else None}
