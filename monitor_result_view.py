"""Native rich-text results for the desktop task monitor."""
from pathlib import Path
import json
import re
from urllib.parse import unquote, urlparse

import tkinter as tk
from tkinter import font as tkfont

from monitor_widgets import (
    COLOR_NORMAL, COLOR_WARN, UI_BG, UI_CARD, UI_STRIPE, UI_MUTED, UI_RULE,
    UI_SUBTLE, UI_TEAL, UI_VIOLET, _mix,
)


__all__ = [
    'ResultView', 'parse_receipt_header', 'parse_acceptance', 'classify_local_target',
    'TAG_HEAD', 'TAG_HEAD_ANTI', 'TAG_HEAD_CODEX', 'TAG_BODY', 'TAG_HEADINGS',
    'TAG_BOLD', 'TAG_INLINE_CODE', 'TAG_CODE_BLOCK', 'TAG_LIST',
    'TAG_LIST_MARK', 'TAG_LINK', 'TAG_LINK_OFF', 'TAG_HREF', 'TAG_RULE',
    'TAG_RECEIPT_TOGGLE', 'TAG_RECEIPT_RAW', 'TAG_TRUNC', 'TAG_EMPTY',
    'TAG_ACCEPT', 'TAG_ACCEPT_TITLE', 'TAG_ACCEPT_SOURCE', 'TAG_ACCEPT_KEY',
    'TAG_ACCEPT_TEXT', 'TAG_ACCEPT_OK', 'TAG_ACCEPT_MISS', 'TAG_ACCEPT_HINT',
    'BLOCKED_SUFFIXES',
]


TAG_HEAD = 'rv_head'
TAG_HEAD_ANTI = 'rv_head_anti'
TAG_HEAD_CODEX = 'rv_head_codex'
TAG_BODY = 'rv_body'
TAG_HEADINGS = {1: 'rv_h1', 2: 'rv_h2', 3: 'rv_h3', 4: 'rv_h4', 5: 'rv_h5', 6: 'rv_h6'}
TAG_BOLD = 'rv_bold'
TAG_INLINE_CODE = 'rv_code'
TAG_CODE_BLOCK = 'rv_block'
TAG_LIST = 'rv_list'
TAG_LIST_MARK = 'rv_list_mark'
TAG_QUOTE = 'rv_quote'
TAG_QUOTE_MARK = 'rv_quote_mark'
TAG_BLANK = 'rv_blank'
TAG_LINK = 'rv_link'
TAG_LINK_OFF = 'rv_link_off'
TAG_HREF = 'rv_href'
TAG_RULE = 'rv_rule'
TAG_RECEIPT_TOGGLE = 'rv_receipt_toggle'
TAG_RECEIPT_RAW = 'rv_receipt_raw'
TAG_TRUNC = 'rv_trunc'
TAG_EMPTY = 'rv_empty'

TAG_TARGET_PREFIX = 'rv_target_'

# 验收卡：卡内文字仍用控件同一字体族（Times New Roman + 中文宋体回退）。
TAG_ACCEPT = 'rv_accept'
TAG_ACCEPT_TITLE = 'rv_accept_title'
TAG_ACCEPT_SOURCE = 'rv_accept_source'
TAG_ACCEPT_KEY = 'rv_accept_key'
TAG_ACCEPT_TEXT = 'rv_accept_text'
TAG_ACCEPT_OK = 'rv_accept_ok'
TAG_ACCEPT_MISS = 'rv_accept_miss'
TAG_ACCEPT_HINT = 'rv_accept_hint'

AGENTS = ('antigravity_agent', 'codex_agent')
AGENT_COLORS = {'antigravity_agent': TAG_HEAD_ANTI, 'codex_agent': TAG_HEAD_CODEX}

# 只认第一行，且必须以已知 agent 开头；正文里 [1]、[antigravity_agent | ok] 等不动。
_HEADER_RE = re.compile(r'^\[(antigravity_agent|codex_agent)\s*\|(?P<rest>.*)\]\s*$')
_DURATION_RE = re.compile(r'^(?:\d+(?:\.\d+)?\s*[hms]\s*)+$', re.IGNORECASE)
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.*?)\s*$')
_LIST_RE = re.compile(r'^(\s*)([-*+]|\d{1,3}[.)])(\s+)(.*)$')
_QUOTE_RE = re.compile(r'^ {0,3}>[ \t]+(.*)$')
_HR_RE = re.compile(r'^\s{0,3}([-*_])(?:\s*\1){2,}\s*$')
_FENCE_RE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')

# inline code > 链接 > 粗体。粗体两侧要求非 ASCII 标识符字符，避免把 a**2 + b**2、
# x__1 这类算式/下标当成强调吞掉；单星号与下划线一律按原样显示。
_INLINE_RE = re.compile(
    r'`(?P<code>[^`\n]{1,400})`'
    r'|!?\[(?P<label>[^\[\]\n]{1,300})\]\((?P<target>(?:[^()\n]|\([^()\n]{0,200}\)){1,1024})\)'
    r'|(?<![A-Za-z0-9_*])\*\*(?=\S)(?P<bold>[^\n]{1,600}?)(?<=\S)\*\*(?![A-Za-z0-9_*])'
)

_PATH_RE = re.compile(
    r'(?P<url>file://[^\s<>"\'`]+)'
    r'|(?P<win>(?<![\w:/\\])[A-Za-z]:[\\/][^\s<>"\'`|?*]+)'
    r'|(?P<posix>(?<![\w./\\])(?:/[\w.\-]+){2,})'
)

_SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.\-]*:')
_DRIVE_RE = re.compile(r'^[A-Za-z]:[\\/]')
_TRAILING = '.,;:!?)]}\'"»”’>'

# 交给 on_open 也不会“运行”的文件类型；程序/脚本/快捷方式一律不给开。
BLOCKED_SUFFIXES = frozenset({
    '.exe', '.com', '.bat', '.cmd', '.ps1', '.psm1', '.vbs', '.vbe', '.js',
    '.jse', '.wsf', '.wsh', '.scr', '.msi', '.msix', '.msp', '.lnk', '.url',
    '.reg', '.hta', '.cpl', '.jar', '.pif', '.scf', '.application', '.gadget',
    '.inf', '.ins', '.isp', '.job', '.shs', '.vb', '.ws',
})

_MAX_HREF = 1024


def _alive(widget):
    try:
        return bool(widget.winfo_exists())
    except (tk.TclError, AttributeError):
        return False


def _clean_label(label):
    """链接标签里若带 ** / ` 标记，只保留文字，避免显示裸标记。"""
    label = re.sub(r'\*\*(.+?)\*\*', r'\1', label)
    label = label.replace('`', '')
    return label


def _file_url_to_path(url):
    """file:///C:/x → C:/x；带主机名（网络共享）或非绝对路径一律拒绝。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != 'file':
        return None
    host = (parsed.netloc or '').lower()
    raw = unquote(parsed.path or '')
    if host and host != 'localhost':
        # file://C:/x 会被解析成 netloc='c:'，单独兼容；其余主机名视为网络路径
        if re.match(r'^[A-Za-z]:$', parsed.netloc or ''):
            raw = parsed.netloc + raw
        else:
            return None
    if not raw:
        return None
    if re.match(r'^/[A-Za-z]:([\\/]|$)', raw):
        raw = raw[1:]
    path = Path(raw)
    return path if path.is_absolute() else None


def classify_local_target(href, cwd='', must_exist=True):
    """把链接/路径文本判成可安全交给 on_open 的本地路径。

    返回 ``pathlib.Path``（已 resolve）或 ``None``。以下一律 ``None``：
    网络地址与伪协议（http/https/ftp/mailto/javascript/data/tel/smb…）、
    UNC 共享路径、命令行、空串、锚点、超长串，以及（默认）不存在的路径和
    可执行/脚本类文件。本函数只做判定，不打开、不运行任何东西。
    """
    if href is None:
        return None
    href = str(href).strip()
    if len(href) < 2 or len(href) > _MAX_HREF:
        return None
    if href.startswith('<') and href.endswith('>'):
        href = href[1:-1].strip()
    if not href or href.startswith('#') or '\x00' in href:
        return None
    if href.startswith(('\\\\', '//')):
        return None                      # UNC / 协议相对地址，属于网络
    if _DRIVE_RE.match(href):
        path = Path(href)
    elif href[:5].lower() == 'file:':
        path = _file_url_to_path(href)
        if path is None:
            return None
    elif _SCHEME_RE.match(href):
        return None                      # http:、mailto:、javascript: 等
    else:
        candidate = Path(href)
        if candidate.is_absolute():
            path = candidate
        else:
            if not cwd:
                return None
            path = Path(str(cwd)) / candidate
    try:
        if not path.is_absolute() or path.drive.startswith('\\\\'):
            return None
        path = path.resolve()
        if path.drive.startswith('\\\\'):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    if must_exist:
        try:
            if not path.is_file():
                return None
        except (OSError, ValueError):
            return None
    if path.suffix.lower() in BLOCKED_SUFFIXES:
        return None
    return path


def parse_receipt_header(raw):
    """拆出顶行回执抬头，返回 ``(header, body)``。

    ``header`` 是 dict：``agent`` ``segments`` ``tool`` ``model`` ``duration``
    ``line``；不是该形状时返回 ``(None, 原文)``，正文一个字都不动。
    """
    text = '' if raw is None else str(raw)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    first, sep, rest = text.partition('\n')
    match = _HEADER_RE.match(first.strip())
    if not match:
        return None, text
    segments = [s.strip() for s in match.group('rest').split('|') if s.strip()]
    header = {'agent': match.group(1), 'segments': segments, 'line': first.strip(),
              'tool': '', 'model': '', 'duration': ''}
    for segment in segments:
        low = segment.lower()
        if low.startswith(('tool-use:', 'tool_use:')):
            header['tool'] = segment.split(':', 1)[1].strip()
        elif low.startswith('model='):
            header['model'] = segment.split('=', 1)[1].strip()
        elif not header['duration'] and _DURATION_RE.match(segment):
            header['duration'] = segment
    if not any((header['tool'], header['model'], header['duration'])):
        return None, text
    body = rest.lstrip('\n') if sep else ''
    return header, body


# ---------------------------------------------------------------------------
# 验收卡：只提取回执里写明的信息；不读文件正文、不执行命令、不推断结论
# ---------------------------------------------------------------------------

_ACCEPT_FIELDS = {
    'summary': ('摘要', '概要', '总结', '结论', '完成内容', '任务结果', 'summary'),
    'artifacts': ('产物', '交付物', '文件', '产出', '改动文件', '变更文件', '交付文件',
                  'artifacts', 'files', 'files_modified', 'deliverables'),
    'tests': ('测试', '验证', '自检', '测试结果', '验证结果', '已运行测试',
              'tests', 'test', 'verification', 'validation'),
    'issues': ('遗留问题', '未完成', '待办', '后续', '风险', '未验证',
               'open issues', 'remaining', 'risks_or_followups', 'known issues'),
}
_ACCEPT_LABELS = {name: key for key, names in _ACCEPT_FIELDS.items() for name in names}
_ACCEPT_KEYS = {key: frozenset(names) for key, names in _ACCEPT_FIELDS.items()}

_BULLET_RE = re.compile(r'^(?:[-*+•·]|\d{1,3}[.)])\s+')
_JSON_FENCE_RE = re.compile(r'```[ \t]*(?:json)?[ \t]*\n(?P<body>.*?)```', re.S | re.I)
_LINK_PARTS_RE = re.compile(r'!?\[[^\[\]\n]{0,200}\]\(([^()\n]{1,400})\)')
_CODE_SPAN_RE = re.compile(r'`([^`\n]{1,300})`')
_PATHLIKE_RE = re.compile(r'(?:[\\/]|\.[A-Za-z0-9]{1,8}$)')
_MAX_CARD_ITEM = 300


def _clip(text, limit):
    text = re.sub(r'\s+', ' ', str(text)).strip()
    return text if len(text) <= limit else text[:max(1, limit - 1)].rstrip() + '…'


def _label_key(line):
    """整行只是已知小节名时返回字段名；带正文的「摘要：…」不算小节。"""
    if not line:
        return None
    text = line.strip()
    if not text or len(text) > 40:
        return None
    heading = _HEADING_RE.match(text)
    if heading:
        text = heading.group(2)
    text = text.strip().strip('*_` ').strip()
    wrapped = re.fullmatch(r'【(.{1,30})】|\[(.{1,30})\]', text)
    if wrapped:
        text = (wrapped.group(1) or wrapped.group(2) or '').strip()
    text = text.rstrip('：:').strip().lower()
    return _ACCEPT_LABELS.get(re.sub(r'\s+', ' ', text))


def _section_fields(body):
    fields = {}
    current = None
    fence = None
    for raw in body.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = raw.rstrip()
        marker = _FENCE_RE.match(line)
        if marker:
            symbol = marker.group(1)[0]
            if fence is None or symbol == fence:
                fence = symbol if fence is None else None
            continue
        if fence:
            continue
        label, sep, inline = re.split(r'([：:])', line, maxsplit=1) if re.search('[：:]', line) else (line, '', '')
        key = _label_key(label.strip().strip('*')) if sep else _label_key(line)
        if key is not None:
            current = key
            items = fields.setdefault(key, [])
            if sep and inline.strip('* '):
                items.append(_clip(inline.strip('* '), _MAX_CARD_ITEM))
            continue
        if _HEADING_RE.match(line.strip()) or _HR_RE.match(line):
            current = None
            continue
        if current is None:
            continue
        text = _BULLET_RE.sub('', line.strip()).strip().strip('`').strip()
        if not text or text.startswith('```'):
            continue
        fields[current].append(_clip(text, _MAX_CARD_ITEM))
    return {key: items for key, items in fields.items() if items}


def _json_dict(text):
    text = (text or '').strip()
    if not text.startswith('{'):
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _json_field(data, key):
    wanted = _ACCEPT_KEYS[key]
    for name, value in data.items():
        if isinstance(name, str) and re.sub(r'\s+', ' ', name.strip().lower()) in wanted:
            return value
    return None


def _has_acceptance(data):
    return bool(data.get('commands_run')) or type(data.get('verification_passed')) is bool or any(_json_field(data, key) not in (None, '', [], {}) for key in _ACCEPT_FIELDS)


def _json_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return '\n'.join(v.strip() for v in value if isinstance(v, str) and v.strip())
    if isinstance(value, dict):
        for key in ('text', 'summary', 'value'):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
    return ''


def _json_items(value, kind):
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        return []
    items = []
    for entry in values[:40]:
        text = ''
        if isinstance(entry, str):
            text = entry.strip()
        elif isinstance(entry, dict):
            keys = ('name', 'test', 'command', 'text') if kind == 'tests' else (
                'path', 'file', 'name', 'artifact', 'text')
            for key in keys:
                if isinstance(entry.get(key), str) and entry[key].strip():
                    text = entry[key].strip()
                    break
            if kind == 'tests':
                for key in ('result', 'status', 'ok', 'passed'):
                    if key in entry:
                        extra = str(entry[key]).strip()
                        if extra:
                            text = (text + ' — ' + extra) if text else extra
                        break
        if text:
            items.append({'text': _clip(text, _MAX_CARD_ITEM)})
    return items


def _looks_like_path(raw):
    raw = raw.strip().strip('`').strip()
    if not raw or any(ch in raw for ch in '\n\x00'):
        return False
    if ' ' in raw:
        return False
    return bool(_PATHLIKE_RE.search(raw))


def _artifact_item(text, cwd):
    """Only check a named local output. Do not stat URLs, UNC paths or commands."""
    item = {'text': text, 'path': None, 'state': ''}
    raw = text.strip().strip('`"')
    if raw.startswith(('\\\\', '//')) or (_SCHEME_RE.match(raw) and not _DRIVE_RE.match(raw) and not raw.lower().startswith('file:')):
        return item
    candidates = [(m.group(1), True) for m in _LINK_PARTS_RE.finditer(text)]
    if candidates:
        raw = candidates[0][0]
        if not classify_local_target(raw, cwd, must_exist=False):
            return item
    candidates.extend((m.group(1), True) for m in _CODE_SPAN_RE.finditer(text))
    if _PATHLIKE_RE.search(raw) and not re.search(r'[<>|*?\n]', raw):
        candidates.append((raw, True))
    candidates.extend((m.group(0), False) for m in _PATH_RE.finditer(text))
    for raw, explicit in candidates:
        if not explicit and not _looks_like_path(raw):
            continue
        if any(ch in raw for ch in ('|', '>', '<', ';', '\n')):
            continue
        path = classify_local_target(raw, cwd, must_exist=False)
        if path is not None:
            try:
                item['state'] = '存在' if path.is_file() else '未找到'
            except (OSError, ValueError):
                item['state'] = '无法核对'
            if item['state'] == '存在':
                item['path'] = path
            break
    return item


def parse_acceptance(body, cwd=''):
    """从显式 JSON 回执或已标注小节提取验收信息；没有足够结构时返回 ``None``。

    只解析回执文字：不打开或读取文件正文、不执行命令、不根据工作目录、改动
    记录或文件是否存在推断任务结论。产物仅标注本机能否看到该路径；测试条目
    一律是执行端自述（``verified`` 恒为 ``False``），文件存在不等于测试通过。
    """
    if not body:
        return None
    text = str(body)
    data = None
    match = _JSON_FENCE_RE.fullmatch(text.strip())
    if match:
        candidate = _json_dict(match.group('body'))
        if candidate is not None and _has_acceptance(candidate):
            data = candidate
    if data is None:
        candidate = _json_dict(text)
        if candidate is not None and _has_acceptance(candidate):
            data = candidate
    if data is not None:
        card = {
            'kind': 'json',
            'summary': _clip(_json_text(_json_field(data, 'summary')), 600),
            'artifacts': _json_items(_json_field(data, 'artifacts'), 'artifacts'),
            'tests': _json_items(_json_field(data, 'tests'), 'tests'),
            'issues': _json_items(_json_field(data, 'issues'), 'issues'),
        }
        card['tests'].extend(_json_items(data.get('commands_run'), 'tests'))
        if type(data.get('verification_passed')) is bool:
            card['tests'].append({'text': '报告通过' if data['verification_passed'] else '报告未通过'})
        if not any((card['summary'], card['artifacts'], card['tests'], card['issues'])):
            return None
        card['artifacts'] = [_artifact_item(item['text'], cwd) for item in card['artifacts']]
        card['tests'] = [dict(item, verified=False) for item in card['tests']]
        return card

    fields = _section_fields(text)
    if len([key for key in ('summary', 'artifacts', 'tests', 'issues') if key in fields]) < 2:
        return None
    card = {
        'kind': 'sections',
        'summary': _clip('  '.join(fields.get('summary', [])), 600),
        'artifacts': [_artifact_item(item, cwd) for item in fields.get('artifacts', [])],
        'tests': [{'text': item, 'verified': False} for item in fields.get('tests', [])],
        'issues': [{'text': item} for item in fields.get('issues', [])],
    }
    if not any((card['summary'], card['artifacts'], card['tests'], card['issues'])):
        return None
    return card


class ResultView:
    """把 ``raw_result`` 画成可读富文本；同一 task 与同一原文不重画。"""

    def __init__(self, text, px, on_open=None, *, empty_hint='（暂无结果）',
                 max_chars=200_000):
        if not isinstance(text, tk.Text):
            raise TypeError('text 必须是 tk.Text（含子类）实例')
        self.text = text
        self.px = px if callable(px) else (lambda value: int(value))
        self.on_open = on_open
        self.empty_hint = empty_hint
        self.max_chars = max(1000, int(max_chars))
        self.task_id = ''
        self.raw_text = ''
        self.header = None
        self.acceptance = None
        self.expanded = False
        self.cwd = ''
        self.last_error = None
        self._rendered = False
        self._link_targets = {}
        self._link_tags = set()
        self._press = None
        self._base_cursor = 'xterm'
        try:
            self._base_cursor = text.cget('cursor') or 'xterm'
        except tk.TclError:
            pass
        self._fonts = self._font_specs()
        self._setup_tags()
        self._bind()
        self.text.tag_raise('sel')

    # ------------------------------------------------------------------
    # 字体与 tag
    # ------------------------------------------------------------------
    def _font_specs(self):
        text = self.text
        try:
            base = tkfont.Font(root=text, font=text['font'])
            family = base.actual('family')
            size = int(base.actual('size'))
        except (tk.TclError, ValueError, TypeError):
            family, size = 'Times New Roman', 11
        if not family:
            family = 'Times New Roman'
        if size <= 0:
            size = 11
        small = max(7, size - 1)
        blank = max(5, size // 2)
        return {
            'h': {1: (family, size + 4, 'bold'), 2: (family, size + 2, 'bold'),
                  3: (family, size + 1, 'bold'), 4: (family, size, 'bold'),
                  5: (family, size, 'bold'), 6: (family, size, 'bold')},
            'bold': (family, size, 'bold'),
            'body': (family, size),
            'code': (family, size),
            'head': (family, small),
            'head_bold': (family, small, 'bold'),
            'blank': (family, blank),
        }

    def _setup_tags(self):
        px = self.px
        fonts = self._fonts
        text = self.text
        well = _mix(UI_BG, UI_CARD, .38)
        code_chip = _mix(UI_CARD, UI_TEAL, .11)
        code_ink = _mix(UI_TEAL, COLOR_NORMAL, .24)
        h3_ink = _mix(COLOR_NORMAL, UI_TEAL, .26)
        quote_ink = _mix(COLOR_NORMAL, UI_SUBTLE, .42)

        text.tag_configure(TAG_HEAD, foreground=UI_SUBTLE, font=fonts['head'],
                           spacing1=px(2), spacing3=px(8))
        text.tag_configure(TAG_HEAD_ANTI, foreground=UI_TEAL)
        text.tag_configure(TAG_HEAD_CODEX, foreground=UI_VIOLET)
        text.tag_configure(TAG_BODY, foreground=COLOR_NORMAL,
                           spacing1=px(1), spacing2=px(3), spacing3=px(5), wrap='char')
        text.tag_configure(TAG_BLANK, font=fonts['blank'], spacing1=0, spacing3=px(2))
        for level, name in TAG_HEADINGS.items():
            text.tag_configure(
                name, font=fonts['h'][level],
                foreground=h3_ink if level == 3 else COLOR_NORMAL,
                spacing1=px(12 if level == 1 else 10 if level == 2 else 7),
                spacing3=px(4 if level == 1 else 3))
        text.tag_configure(TAG_BOLD, font=fonts['bold'], foreground=COLOR_NORMAL)
        text.tag_configure(TAG_INLINE_CODE, font=fonts['code'],
                           background=code_chip, foreground=code_ink)
        text.tag_configure(TAG_CODE_BLOCK, font=fonts['code'],
                           background=well, foreground=COLOR_NORMAL,
                           lmargin1=px(12), lmargin2=px(12), rmargin=px(8),
                           spacing1=px(2), spacing2=px(1), spacing3=px(2))
        text.tag_configure(TAG_LIST, wrap='char', lmargin1=px(14), lmargin2=px(28),
                           spacing1=px(1), spacing2=px(3), spacing3=px(3))
        for depth in (1, 2):
            shift = px(14 * depth)
            text.tag_configure(f'rv_list_{depth}', lmargin1=px(14) + shift, lmargin2=px(28) + shift)
        text.tag_configure(TAG_LIST_MARK, foreground=UI_TEAL, font=fonts['bold'])
        text.tag_configure(TAG_QUOTE, foreground=quote_ink, wrap='char',
                           lmargin1=px(10), lmargin2=px(20),
                           spacing1=px(1), spacing2=px(3), spacing3=px(4))
        text.tag_configure(TAG_QUOTE_MARK, foreground=UI_MUTED, font=fonts['bold'])
        text.tag_configure(TAG_LINK, foreground=UI_TEAL, underline=True)
        text.tag_configure(TAG_LINK_OFF, foreground=UI_SUBTLE, underline=False)
        text.tag_configure(TAG_HREF, foreground=UI_MUTED, font=fonts['head'])
        text.tag_configure(TAG_RULE, foreground=UI_RULE, spacing1=px(6),
                           spacing3=px(6))
        text.tag_configure(TAG_RECEIPT_TOGGLE, foreground=UI_VIOLET,
                           font=fonts['head'], spacing1=px(12), spacing3=px(3))
        text.tag_configure(TAG_RECEIPT_RAW, font=fonts['code'],
                           foreground=UI_SUBTLE, background=well,
                           lmargin1=px(10), lmargin2=px(10), rmargin=px(8),
                           spacing1=px(2), spacing2=px(1), spacing3=px(2))
        text.tag_configure(TAG_TRUNC, foreground=COLOR_WARN, font=fonts['head'],
                           spacing1=px(6))
        text.tag_configure(TAG_EMPTY, foreground=UI_MUTED, font=fonts['head'],
                           spacing1=px(6))
        accept_bg = _mix(UI_CARD, UI_STRIPE, .6)
        text.tag_configure(TAG_ACCEPT, background=accept_bg, wrap='char',
                           lmargin1=px(10), lmargin2=px(10), rmargin=px(10),
                           spacing1=px(1), spacing2=px(2), spacing3=px(2))
        text.tag_configure(TAG_ACCEPT_TITLE, foreground=UI_TEAL, font=fonts['bold'],
                           spacing1=px(5), spacing3=px(3))
        text.tag_configure(TAG_ACCEPT_SOURCE, foreground=UI_SUBTLE, font=fonts['head'])
        text.tag_configure(TAG_ACCEPT_KEY, foreground=UI_VIOLET, font=fonts['head_bold'],
                           spacing1=px(6), spacing3=px(2))
        text.tag_configure(TAG_ACCEPT_TEXT, foreground=COLOR_NORMAL, font=fonts['body'])
        text.tag_configure('rv_accept_item', lmargin1=px(14), lmargin2=px(24),
                           spacing1=px(1), spacing2=px(2), spacing3=px(2))
        text.tag_configure(TAG_ACCEPT_OK, foreground=UI_TEAL, font=fonts['head'],
                           background=_mix(accept_bg, UI_TEAL, .15))
        text.tag_configure(TAG_ACCEPT_MISS, foreground=COLOR_WARN, font=fonts['head'],
                           background=_mix(accept_bg, COLOR_WARN, .18))
        text.tag_configure(TAG_ACCEPT_HINT, foreground=UI_MUTED, font=fonts['head'])

    def _bind(self):
        text = self.text
        text.bind('<ButtonPress-1>', self._on_press, add='+')
        text.bind('<ButtonRelease-1>', self._on_release, add='+')
        text.bind('<Motion>', self._on_motion, add='+')
        text.bind('<Leave>', self._on_leave, add='+')

    # ------------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------------
    def render(self, task_id, raw_result, cwd='', source='回执', *, observed=(), empty_notice=''):
        """重画结果。内容没变时返回 False 且完全不动控件（滚动/选区保留）。"""
        text = self.text
        if not _alive(text):
            return False
        raw = '' if raw_result is None else str(raw_result)
        task = '' if task_id is None else str(task_id)
        cwd = str(cwd or '')
        if self._rendered and (task, raw, cwd, source, observed, empty_notice) == (self.task_id, self.raw_text, self.cwd, self.source, self._observed, self._empty_notice):
            return False
        same_task = self._rendered and task == self.task_id
        anchor = None
        if same_task:
            try:
                anchor = text.index('@0,0')
            except tk.TclError:
                anchor = None
        self.task_id, self.raw_text, self.source = task, raw, source
        self._observed = observed
        self._empty_notice = empty_notice
        self.cwd = cwd
        self.header, body = parse_receipt_header(raw)
        self._reset_targets()

        state = ''
        try:
            state = str(text.cget('state'))
            if state == 'disabled':
                text.configure(state='normal')
        except tk.TclError:
            state = ''
        try:
            text.delete('1.0', 'end')
            segments = []
            truncated = len(body) > self.max_chars
            if truncated:
                body = body[:self.max_chars]
            self.acceptance = parse_acceptance(body, cwd) if body.strip() else None
            if observed and not self.acceptance:
                self.acceptance = dict(kind='observed', summary='', artifacts=[], tests=[], issues=[])
            if empty_notice and not raw.strip():
                segments.append((empty_notice + '\n', (TAG_BODY,)))
            if self.acceptance:
                segments.extend(self._accept_segments(self.acceptance))
            if body.strip():
                if not self.acceptance or self.acceptance['kind'] != 'json':
                    segments.extend(self._body_segments(body))
            elif not self.acceptance and not empty_notice:
                segments.append((self.empty_hint + '\n', (TAG_EMPTY,)))
            if truncated:
                segments.append(('（已截断，仅显示前 %d 字符）\n' % self.max_chars,
                                 (TAG_TRUNC,)))
            styled = any(tag not in (TAG_BODY, TAG_EMPTY, TAG_BLANK) for _, tags in segments for tag in tags)
            if self.header or styled or truncated:
                self._insert(segments)
                keep_expanded = same_task and self.expanded
                self._place_toggle()
                if keep_expanded:
                    self._expand()
            else:
                self.expanded = False
                if raw.strip():
                    text.insert('1.0', raw, (TAG_BODY,))
                else:
                    self._insert(segments)
            if anchor is not None:
                try:
                    text.yview(anchor)
                except tk.TclError:
                    text.yview_moveto(0)
            else:
                text.yview_moveto(0)
            text.tag_raise('sel')
        finally:
            if state == 'disabled':
                try:
                    text.configure(state='disabled')
                except tk.TclError:
                    pass
        self._rendered = True
        return True

    def clear(self):
        """清空控件内容，不显示空提示（由调用方决定占位文字）。"""
        text = self.text
        self.task_id = ''
        self.raw_text = ''
        self.header = None
        self.acceptance = None
        self.expanded = False
        self._rendered = False
        self._reset_targets()
        if not _alive(text):
            return
        state = ''
        try:
            state = str(text.cget('state'))
            if state == 'disabled':
                text.configure(state='normal')
            text.delete('1.0', 'end')
        except tk.TclError:
            pass
        finally:
            if state == 'disabled':
                try:
                    text.configure(state='disabled')
                except tk.TclError:
                    pass

    # ---- 内部：清理与插入 ----
    def _accept_segments(self, card):
        pieces = [('验收摘要\n', (TAG_ACCEPT, TAG_ACCEPT_TITLE))]
        if card['summary']:
            pieces.append((card['summary']+'\n', (TAG_ACCEPT, TAG_ACCEPT_TEXT)))
        for group, label in (('artifacts','交付文件'), ('tests','执行端自报验证'), ('issues','待跟进')):
            items = card[group]
            if not items:
                continue
            pieces.append((label+'\n', (TAG_ACCEPT, TAG_ACCEPT_KEY)))
            for item in items[:8]:
                item_tags = (TAG_ACCEPT, 'rv_accept_item')
                pieces.append(('· ', item_tags + (TAG_ACCEPT_SOURCE,)))
                tags = item_tags + (TAG_ACCEPT_TEXT,)
                if item.get('path'):
                    tags += (TAG_LINK, self._target_tag(item['path']))
                pieces.append((item['text'], tags))
                if item.get('state'):
                    tone = TAG_ACCEPT_OK if item['state'] == '存在' else TAG_ACCEPT_MISS
                    pieces.append(('  ', item_tags))
                    pieces.append((' 本机'+item['state']+' ', item_tags + (tone,)))
                pieces.append(('\n', item_tags))
            if len(items)>8:
                pieces.append(('其余条目见下方原文\n', (TAG_ACCEPT, 'rv_accept_item', TAG_ACCEPT_SOURCE)))
        if self._observed:
            pieces.append(('本机执行记录\n', (TAG_ACCEPT, TAG_ACCEPT_KEY)))
            for item in self._observed[:8]:
                item_tags = (TAG_ACCEPT, 'rv_accept_item')
                pieces.append(('· ', item_tags + (TAG_ACCEPT_SOURCE,)))
                pieces.append((item+'\n', item_tags + (TAG_ACCEPT_TEXT,)))
        pieces.append(('\n', (TAG_BLANK,)))
        return pieces

    def _reset_targets(self):
        for name in self._link_tags:
            try:
                self.text.tag_delete(name)
            except tk.TclError:
                pass
        self._link_tags = set()
        self._link_targets = {}

    def _insert(self, segments):
        text = self.text
        buffer, buffer_tags = '', None
        for chunk, tags in segments:
            if not chunk:
                continue
            tags = tuple(tags)
            mergeable = not any(tag.startswith(TAG_TARGET_PREFIX) for tag in tags)
            if buffer and mergeable and tags == buffer_tags:
                buffer += chunk
                continue
            if buffer:
                self._insert_one(buffer, buffer_tags)
            buffer, buffer_tags = chunk, tags
        if buffer:
            self._insert_one(buffer, buffer_tags)

    def _insert_one(self, chunk, tags):
        if tags:
            self.text.insert('end', chunk, tags)
        else:
            self.text.insert('end', chunk, ())

    def _place_toggle(self):
        text = self.text
        self.expanded = False
        if not self.raw_text:
            return
        try:
            start = text.index('end-1c')
            label = self._toggle_label()
            text.insert('end', label, (TAG_RECEIPT_TOGGLE,))
            text.mark_set('rv_toggle', start)
            text.mark_gravity('rv_toggle', 'left')
            text.insert('end', '\n')
            # 回执正文从这行换行之后开始；用字符数算，避免 end-1c 落在换行符上
            raw_start = text.index('%s + %d chars' % (start, len(label) + 1))
            text.mark_set('rv_receipt_start', raw_start)
            text.mark_gravity('rv_receipt_start', 'left')
        except tk.TclError:
            pass

    # ---- 内部：正文解析 ----
    def _body_segments(self, body):
        out = []
        in_code = False
        fence = ''
        for line in body.split('\n'):
            fence_match = _FENCE_RE.match(line)
            if fence_match:
                mark = fence_match.group(1)[0]
                if not in_code:
                    in_code, fence = True, mark
                elif mark == fence:
                    in_code = False
                continue
            if in_code:
                out.append((line + '\n', (TAG_CODE_BLOCK,)))
                continue
            if not line.strip():
                out.append(('\n', (TAG_BLANK,)))
                continue
            heading = _HEADING_RE.match(line)
            if heading:
                level = len(heading.group(1))
                out.append((heading.group(2).strip() + '\n',
                            (TAG_HEADINGS[level],)))
                continue
            if _HR_RE.match(line):
                out.append(('─' * 28 + '\n', (TAG_RULE,)))
                continue
            quote = _QUOTE_RE.match(line)
            if quote:
                out.append(('> ', (TAG_QUOTE, TAG_QUOTE_MARK)))
                out.extend(self._inline(quote.group(1), (TAG_QUOTE,)))
                out.append(('\n', (TAG_QUOTE,)))
                continue
            item = _LIST_RE.match(line)
            if item:
                depth = min(2, len(item.group(1).expandtabs(2)) // 2)
                base_tags = (TAG_LIST, f'rv_list_{depth}') if depth else (TAG_LIST,)
                marker = item.group(2)
                bullet = '• ' if marker in ('-', '*', '+') else (marker + ' ')
                out.append((bullet, base_tags + (TAG_LIST_MARK,)))
                out.extend(self._inline(item.group(4), base_tags))
                out.append(('\n', base_tags))
                continue
            out.extend(self._inline(line, (TAG_BODY,)))
            out.append(('\n', (TAG_BODY,)))
        return out

    def _inline(self, chunk, base=()):
        out = []
        position = 0
        for match in _INLINE_RE.finditer(chunk):
            if match.start() < position:
                continue
            if match.start() > position:
                self._plain(chunk[position:match.start()], base, out)
            if match.group('code') is not None:
                out.append((match.group('code'), tuple(base) + (TAG_INLINE_CODE,)))
            elif match.group('target') is not None:
                label = _clean_label(match.group('label'))
                target = match.group('target').strip()
                path = classify_local_target(target, getattr(self, 'cwd', ''))
                if path is not None:
                    out.append((label, tuple(base) + (TAG_LINK, self._target_tag(path))))
                else:
                    out.append((label, tuple(base) + (TAG_LINK_OFF,)))
                    if target and target not in label:
                        out.append((' (%s)' % target, tuple(base) + (TAG_HREF,)))
            else:
                out.append((match.group('bold'), tuple(base) + (TAG_BOLD,)))
            position = match.end()
        if position < len(chunk):
            self._plain(chunk[position:], base, out)
        return out

    def _plain(self, chunk, base, out):
        position = 0
        for match in _PATH_RE.finditer(chunk):
            if match.start() > position:
                out.append((chunk[position:match.start()], base))
            raw = match.group(0)
            path, used = self._match_path(raw)
            if path is None:
                out.append((raw, base))
            else:
                out.append((used, tuple(base) + (TAG_LINK, self._target_tag(path))))
                if len(used) < len(raw):
                    out.append((raw[len(used):], base))
            position = match.start() + len(raw)
        if position < len(chunk):
            out.append((chunk[position:], base))

    def _match_path(self, raw):
        """路径文本可能带句末标点，从长到短试，命中即用命中的那段。"""
        candidate = raw
        for _ in range(4):
            path = classify_local_target(candidate, getattr(self, 'cwd', ''))
            if path is not None:
                return path, candidate
            trimmed = candidate.rstrip(_TRAILING)
            if trimmed == candidate or not trimmed:
                break
            candidate = trimmed
        return None, raw

    def _target_tag(self, path):
        name = '%s%d' % (TAG_TARGET_PREFIX, len(self._link_targets))
        self._link_targets[name] = Path(path)
        self._link_tags.add(name)
        return name

    # ------------------------------------------------------------------
    # 回执原文
    # ------------------------------------------------------------------
    def _toggle_label(self):
        if self.expanded:
            return f'▾ 收起{self.source}原文'
        return f'▸ {self.source}原文（{len(self.raw_text)} 字符）'

    def toggle_receipt(self, expand=None):
        """开合末尾回执原文；``expand`` 缺省表示取反。返回是否有变化。"""
        if not self._rendered or not self.text.tag_ranges(TAG_RECEIPT_TOGGLE):
            return False
        want = (not self.expanded) if expand is None else bool(expand)
        if want == self.expanded:
            return False
        if not _alive(self.text):
            return False
        if want:
            self._expand()
        else:
            self._collapse()
        return True

    def _expand(self):
        text = self.text
        try:
            text.insert('end', self._raw_block(), (TAG_RECEIPT_RAW,))
        except tk.TclError:
            return
        self.expanded = True
        self._relabel_toggle()

    def _collapse(self):
        text = self.text
        try:
            text.delete('rv_receipt_start', 'end')
        except tk.TclError:
            return
        self.expanded = False
        self._relabel_toggle()

    def _relabel_toggle(self):
        text = self.text
        try:
            start = text.index('rv_toggle')
            end = text.index('%s lineend' % start)
            text.delete(start, end)
            text.insert(start, self._toggle_label(), (TAG_RECEIPT_TOGGLE,))
        except tk.TclError:
            pass

    def _raw_block(self):
        raw = self.raw_text.replace('\r\n', '\n').replace('\r', '\n')
        return raw if raw.endswith('\n') else raw + '\n'

    # ------------------------------------------------------------------
    # 点击 / 悬停
    # ------------------------------------------------------------------
    def target_at(self, index):
        """返回该索引上的可打开本地路径（Path）或 None。"""
        try:
            names = set(self.text.tag_names(index))
        except tk.TclError:
            return None
        for name in names:
            if name in self._link_targets:
                return self._link_targets[name]
        return None

    def _on_press(self, event):
        try:
            had_selection = bool(self.text.tag_ranges('sel'))
        except tk.TclError:
            had_selection = False
        self._press = (event.x, event.y, had_selection)
        return None

    def _on_release(self, event):
        press = self._press
        self._press = None
        if press is None or press[2]:
            return None
        try:
            if self.text.tag_ranges('sel'):
                return None      # 用户在拖选文字，尊重选区，不打开
            index = self.text.index('@%d,%d' % (event.x, event.y))
            tags = set(self.text.tag_names(index))
        except tk.TclError:
            return None
        if abs(event.x - press[0]) > 3 or abs(event.y - press[1]) > 3:
            return None
        if TAG_RECEIPT_TOGGLE in tags:
            self.toggle_receipt()
            return None
        target = self.target_at(index)
        if target is not None:
            self._open(target)
        return None

    def _open(self, path):
        if self.on_open is None:
            return
        try:
            self.on_open(Path(path))
        except Exception as error:      # 回调失败不能打断文本控件
            self.last_error = error

    def _on_motion(self, event):
        try:
            index = self.text.index('@%d,%d' % (event.x, event.y))
            tags = set(self.text.tag_names(index))
        except tk.TclError:
            return None
        interactive = TAG_RECEIPT_TOGGLE in tags or bool(tags & set(self._link_targets))
        want = 'hand2' if interactive else self._base_cursor
        try:
            if self.text.cget('cursor') != want:
                self.text.configure(cursor=want)
        except tk.TclError:
            pass
        return None

    def _on_leave(self, _event=None):
        try:
            if self.text.cget('cursor') != self._base_cursor:
                self.text.configure(cursor=self._base_cursor)
        except tk.TclError:
            pass
        return None
