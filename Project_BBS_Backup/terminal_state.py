"""Connection-lived VT terminal for digest navigation and article capture.

Pyte owns cursor/scroll/erase state. East Asian ambiguous glyphs reserve two
cells as required by PTT. Text and color snapshots come from the same cells.
Ordinary board downloads retain their existing SDK renderer.
"""
import codecs
import pyte
from wcwidth import wcwidth
from PyPtt import screens
from ansi_capture import StyledLine
from color_evidence import ALL
from article_frame import BlankScreenControls


class ConnectionScreen(pyte.Screen):
    def reset(self):
        super().reset()
        self.extents={}

    def draw(self,data):
        # Let pyte perform replacement, wrapping, charset and combining logic.
        for char in data:
            width=wcwidth(char)
            super().draw(char)
            if width==1 and screens._cell_width(char)==2:
                if self.cursor.x<self.columns:
                    self.buffer[self.cursor.y][self.cursor.x]=self.cursor.attrs._replace(data='')
                self.cursor.x=min(self.columns,self.cursor.x+1)
            if width>0:
                self.extents[self.cursor.y]=max(self.extents.get(self.cursor.y,0),self.cursor.x)

    def index(self):
        top,bottom=self.margins or (0,self.lines-1)
        scroll=self.cursor.y==bottom
        super().index()
        if scroll:
            for y in range(top,bottom):self.extents[y]=self.extents.get(y+1,0)
            self.extents[bottom]=0

    def reverse_index(self):
        top,bottom=self.margins or (0,self.lines-1)
        scroll=self.cursor.y==top
        super().reverse_index()
        if scroll:
            for y in range(bottom,top,-1):self.extents[y]=self.extents.get(y-1,0)
            self.extents[top]=0

    def erase_in_line(self,how=0,private=False):
        super().erase_in_line(how,private)
        painted=self.cursor.attrs.bg!='default' or self.cursor.attrs.reverse
        if how==0:self.extents[self.cursor.y]=self.columns if painted else min(self.extents.get(self.cursor.y,0),self.cursor.x)
        elif how==2:self.extents[self.cursor.y]=self.columns if painted else 0

    def erase_in_display(self,how=0,*args,**kwargs):
        super().erase_in_display(how,*args,**kwargs)
        painted=self.cursor.attrs.bg!='default' or self.cursor.attrs.reverse
        rows=range(self.cursor.y+1,self.lines) if how==0 else range(self.cursor.y) if how==1 else range(self.lines)
        for y in rows:self.extents[y]=self.columns if painted else 0


COLORS={'black':0,'red':1,'green':2,'brown':3,'blue':4,'magenta':5,'cyan':6,'white':7}


def classes(cell):
    fg=COLORS.get(cell.fg);bg=COLORS.get(cell.bg)
    if cell.reverse:fg,bg=(0 if bg is None else bg),(7 if fg is None else fg)
    result=[]
    if fg is not None or cell.bold:result.append('f'+str(7 if fg is None else fg))
    if bg is not None:result.append('b'+str(bg))
    if cell.bold:result.append('hl')
    return tuple(result)


class TerminalLane:
    def __init__(self,encoding,height):
        self.encoding=encoding;self.height=height;self.bytes_seen=0
        self.terminal=ConnectionScreen(80,height);self.stream=pyte.Stream(self.terminal)
        self.decoder=codecs.getincrementaldecoder(encoding)(errors='replace')
        self.controls=BlankScreenControls();self._bailed=False;self._snapshot=None
        self.parser=self

    def feed(self,chunk):
        self.bytes_seen+=len(chunk)
        text=self.decoder.decode(chunk)
        if text:
            self.stream.feed(text);self._snapshot=None

    def snapshot(self):
        if self._snapshot is None:
            rows=[]
            for y in range(self.height):
                line=self.terminal.buffer[y]
                # Include colored erased cells even beyond the explicit text.
                painted=max((x+1 for x,c in line.items() if c.data.strip() or c.bg!='default' or c.reverse),default=0)
                end=min(80,max(painted,self.terminal.extents.get(y,0)))
                text=[];styles=[]
                for x in range(end):
                    cell=line[x]
                    if not cell.data:continue
                    text.append(cell.data);styles.extend([classes(cell)]*len(cell.data))
                value=''.join(text)
                rows.append(StyledLine(value,None,tuple(styles),(ALL,)*len(value)))
            self._snapshot=rows
        return self._snapshot

    @property
    def screen(self):return '\n'.join(map(str,self.snapshot()))


class TerminalState:
    def __init__(self,height):
        self.height=height
        self.lanes={encoding:TerminalLane(encoding,height) for encoding in ('utf-8','big5uao')}
    def feed_all(self,chunk):
        if isinstance(chunk,str):chunk=chunk.encode('utf-8')
        for lane in self.lanes.values():lane.feed(chunk)
    def feed_one(self,encoding,chunk):
        if encoding not in self.lanes:self.lanes[encoding]=TerminalLane(encoding,self.height)
        self.lanes[encoding].feed(chunk)
    def parser(self,encoding):return self.lanes[encoding].parser
    def snapshot(self,encoding):return self.lanes[encoding].snapshot()
    def diagnostics(self):
        return {encoding:dict(bytes_seen=lane.bytes_seen,bailed=False,removed_controls=0,unsupported_controls=0,renderer='pyte-east-asian') for encoding,lane in self.lanes.items()}
