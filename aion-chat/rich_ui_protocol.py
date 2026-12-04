"""Pure, bounded declarative UI protocol. No command execution or application state.

The caller must quarantine the model's complete UI blocks *before* scanning
for chat commands, and append the validated document only *after* every
command, URL, image, and TTS processor. This module alone is not activation.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
from typing import Any

MAX_SPEC = 16000
MAX_NODES = 80
MAX_DEPTH = 7
OPEN = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\n]*)$')
CLOSE = re.compile(r'^ {0,3}(`{3,}|~{3,})[ \t]*$')
ID = re.compile(r'^[a-zA-Z][a-zA-Z0-9_-]{0,31}$')
FALLBACK = '这个小界面没有完整生成，正文仍可阅读。'


def _string(value: Any, maximum: int = 800) -> bool:
    # Match the browser's UTF-16 length limit. Reject unpaired surrogates so
    # the canonical block can safely enter an UTF-8 message store.
    if not isinstance(value, str):
        return False
    try:
        return len(value.encode('utf-16-le')) // 2 <= maximum
    except UnicodeEncodeError:
        return False


def _keys(value: dict, allowed: str) -> bool:
    return set(value) <= set(allowed.split())


def _number(value: Any) -> bool:
    return type(value) in (int, float) and -1e12 <= value <= 1e12 and math.isfinite(value)


def _integer(value: Any) -> bool:
    return _number(value) and value == int(value)


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate key')
        obj[key] = value
    return obj


def validate_spec(raw: str) -> str | None:
    """Return canonical compact JSON or None; never return unvalidated data."""
    if not _string(raw, MAX_SPEC):
        return None
    try:
        data = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not isinstance(data, dict) or not _keys(data, 'v title children') or type(data.get('v')) is not int or data['v'] != 1 or not _string(data.get('title'), 120):
            return None
        count = 0
        controls = set()
        numeric_controls = set()
        refs = set()
        expr_count = 0

        def expression(e, depth=1):
            nonlocal expr_count
            expr_count += 1
            if depth > 6 or expr_count > 160:
                return False
            if _number(e):
                return abs(e) <= 1e9
            if not isinstance(e,list) or not e or not isinstance(e[0],str):
                return False
            op=e[0]
            if op == "ref":
                if len(e)!=2 or not isinstance(e[1],str) or not ID.fullmatch(e[1]):
                    return False
                refs.add(e[1])
                return True
            return op in ("+","-","*","/","min","max") and len(e)==3 and all(expression(x,depth+1) for x in e[1:])

        def cases_ok(cases):
            if not isinstance(cases,list) or len(cases)>8:
                return False
            last=-math.inf
            for case in cases:
                if not isinstance(case,dict) or set(case)!={"lte","text"} or not _number(case["lte"]) or abs(case["lte"])>1e9 or case["lte"]<=last or not _string(case["text"],120):
                    return False
                last=case["lte"]
            return True

        def children_ok(children, depth):
            return isinstance(children, list) and bool(children) and all(check(n, depth) for n in children)

        def check(n, depth):
            nonlocal count
            count += 1
            if not isinstance(n, dict) or count > MAX_NODES or depth > MAX_DEPTH:
                return False
            t = n.get('type')
            if t in ('card', 'stack', 'row', 'grid', 'details'):
                return (_keys(n, 'type title children') and ('title' not in n or _string(n['title'], 120))
                        and (t != 'details' or bool(n.get('title'))) and children_ok(n.get('children'), depth+1))
            if t == 'carousel':
                children=n.get('children')
                return (_keys(n,'type title children') and ('title' not in n or _string(n['title'],120))
                        and isinstance(children,list) and 2<=len(children)<=8
                        and children_ok(children,depth+1))
            if t == 'chart':
                points=n.get('points')
                return (_keys(n,'type label kind points') and _string(n.get('label'),120)
                        and n.get('kind') in ('bar','line') and isinstance(points,list) and 2<=len(points)<=12
                        and all(isinstance(p,dict) and set(p)=={'label','value'} and _string(p['label'],60)
                                and _number(p['value']) and 0<=p['value']<=1e9 for p in points))
            if t == 'computed':
                return (_keys(n,'type label expr suffix decimals cases otherwise') and _string(n.get('label'),120)
                        and expression(n.get('expr')) and ('suffix' not in n or _string(n['suffix'],20))
                        and ('decimals' not in n or _integer(n['decimals']) and 0<=n['decimals']<=3)
                        and ('cases' not in n or cases_ok(n['cases']))
                        and ('otherwise' not in n or _string(n['otherwise'],120)))
            if t in ('heading','text','caption'):
                return _keys(n, 'type text') and _string(n.get('text'))
            if t == 'stat':
                return _keys(n, 'type label value') and _string(n.get('label'),120) and _string(n.get('value'),120)
            if t == 'progress':
                return (_keys(n, 'type label value') and _string(n.get('label'),120)
                        and _number(n.get('value')) and 0 <= n['value'] <= 100)
            ident=n.get('id')
            if not isinstance(ident,str) or not ID.fullmatch(ident) or ident in controls or not _string(n.get('label'),120):
                return False
            controls.add(ident)
            if t in ('slider','counter','checkbox'):
                numeric_controls.add(ident)
            if t == 'choice':
                options=n.get('options')
                return (_keys(n,'type id label options value') and isinstance(options,list) and 2 <= len(options) <= 8
                        and all(_string(o,120) and o for o in options) and len(set(options)) == len(options)
                        and ('value' not in n or n['value'] in options))
            if t == 'checkbox':
                return _keys(n,'type id label value') and type(n.get('value')) is bool
            if t == 'slider':
                return (_keys(n,'type id label min max value') and all(_integer(n.get(k)) for k in ('min','max','value'))
                        and -100000 <= n['min'] < n['max'] <= 100000 and n['max']-n['min'] <= 100000
                        and n['min'] <= n['value'] <= n['max'])
            if t == 'counter':
                return _keys(n,'type id label value') and _integer(n.get('value')) and 0 <= n['value'] <= 100000
            return False

        if not children_ok(data.get('children'),1) or not refs <= numeric_controls:
            return None
        canonical=json.dumps(data,ensure_ascii=False,separators=(',',':'),allow_nan=False)
        return canonical if _string(canonical,MAX_SPEC) else None
    except (ValueError,TypeError,OverflowError,RecursionError):
        return None


@dataclass(frozen=True)
class QuarantinedUI:
    text: str
    block: str | None = None
    recognized: bool = False

    def restore(self, processed_text: str) -> str:
        """Only call after all executable text processing, and at most once."""
        if not self.recognized:
            return processed_text
        suffix = '```aion-ui\n'+self.block+'\n```' if self.block is not None else FALLBACK
        return '\n\n'.join(part for part in (processed_text.rstrip(),suffix) if part)


def quarantine(source: str) -> QuarantinedUI:
    """Separate recognized standalone UI blocks, including incomplete/multiple.

    Ordinary Markdown fences are preserved, and a fence nested inside an
    ordinary code example is not an active UI document. This is intentionally
    not a general command sanitizer: command-looking prose outside the UI
    remains subject to existing policies. The caller must handle malformed
    *other* markup and all stream/error/retry paths before activation.
    """
    if 'aion-ui' not in source:
        return QuarantinedUI(source)
    lines=source.replace('\r\n','\n').replace('\r','\n').split('\n')
    text=[]; blocks=[]; fence=None; body=[]; size=0; oversized=False
    for line in lines:
        if fence:
            char,length,rich=fence
            close=CLOSE.fullmatch(line)
            closes=bool(close and close[1][0]==char and len(close[1])>=length)
            if rich:
                if closes:
                    blocks.append(None if oversized else '\n'.join(body))
                    body=[];fence=None
                elif not oversized:
                    size+=len(line)+1
                    if size>MAX_SPEC+1:
                        oversized=True;body=[]
                    else:
                        body.append(line)
            else:
                text.append(line)
                if closes:fence=None
            continue
        match=OPEN.fullmatch(line)
        if match:
            rich=match[1][0]=='`' and match[2].strip()=='aion-ui'
            fence=(match[1][0],len(match[1]),rich)
            if rich:
                body=[];size=0;oversized=False
            else:
                text.append(line)
        else:
            text.append(line)
    if fence and fence[2]:
        blocks.append(None)
    if not blocks:
        return QuarantinedUI(source)
    block=validate_spec(blocks[0]) if len(blocks)==1 and blocks[0] is not None else None
    return QuarantinedUI('\n'.join(text).strip(),block,True)
