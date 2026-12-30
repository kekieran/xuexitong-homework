"""Read-only HTML parsing and safe, structured homework content (standard library)."""
from __future__ import annotations
import base64
import hashlib
import html
import re
import json
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import homework_school as school
import homework_shared as shared

VOID = {'img', 'input', 'br', 'hr', 'meta', 'link', 'source', 'wbr', 'area', 'base', 'embed', 'param', 'col'}
BLOCK = {'div', 'p', 'li', 'h1', 'h2', 'h3', 'h4', 'tr', 'br', 'section'}

class Node:
    def __init__(self, tag='', attrs=(), parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    def all(self, tag=None, cls=None, attr=None):
        result = []
        for n in self.children:
            if isinstance(n, Node):
                if (tag is None or n.tag == tag) and (cls is None or cls in n.attrs.get('class', '').split()) and (attr is None or attr in n.attrs):
                    result.append(n)
                result.extend(n.all(tag, cls, attr))
        return result

    def first(self, tag=None, cls=None, attr=None):
        return next(iter(self.all(tag, cls, attr)), None)

    def text(self):
        if self.tag in {'script', 'style', 'noscript'}:
            return ''
        content = ''.join(c.text() if isinstance(c, Node) else c for c in self.children)
        if self.tag in {'td', 'th'}:
            return content + ' '
        return content + ('\n' if self.tag in BLOCK else '')

class Parser(HTMLParser):
    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        if tag == 'li' and self.stack[-1].tag == 'li':
            self.stack.pop()
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

def parse(markup):
    return Parser(markup).root

def clean_text(node):
    return re.sub(r'[ \t\xa0]+', ' ', node.text()).strip()

def fields(root):
    return {n.attrs.get('name') or n.attrs.get('id'): n.attrs.get('value', '') for n in root.all('input')}

def platform_url(url):
    try:
        return school.is_platform_url(url)
    except ValueError:
        return False

PAGE_PATH_HEADS = ('/mooc-ans/', '/work/', '/course/', '/mycourse/', '/exam/', '/notice/',
                   '/task-list', '/getallwork', '/page/renwu')


def platform_page_url(url):
    """True for a platform navigation page (work, course, notice...).

    Such links are inserted by the editor around the assignment title and point
    back to the platform itself; they are neither attachments nor content links.
    Files served from a platform CDN keep a different path and are not matched.
    """
    if not platform_url(url):
        return False
    try:
        path = (urlsplit(url).path or '/').lower()
    except ValueError:
        return False
    if '/ueditorupload/' in path:  # the platform's viewer for one attached file
        return False
    return path.startswith(PAGE_PATH_HEADS) or '/work/' in path


def platform_host(host):
    """Fold the Chaoxing hosts (bare domain and sub-domains) onto one prefix.

    Identity strings must be built the same way everywhere, otherwise the same
    work crawled from two hosts never matches.
    """
    host = host or ''
    return 'chaoxing' if host == 'chaoxing.com' or host.endswith('.chaoxing.com') else host


def query_params(url):
    """Return lower-cased single-value query parameters for a URL, or {} on malformed URL."""
    try:
        return {k.lower(): v[0] for k, v in parse_qs(urlsplit(url or '').query).items() if v}
    except ValueError:
        return {}


def course_class_pair(url):
    """Extract (course_id, class_id) from a URL's query parameters, accepting classId or clazzId."""
    q = query_params(url)
    return q.get('courseid', ''), q.get('classid') or q.get('clazzid', '')


def url_identity(url):
    """Taskref and work IDs are aliases, not interchangeable numbers."""
    try:
        u = urlsplit(url or '')
    except ValueError:
        return []
    q = query_params(url)
    host = platform_host(u.hostname)
    course, clazz = course_class_pair(url)
    return [f'{host}:{course}:{clazz}:{k}:{q[k]}' for k in ('taskrefid', 'workid', 'activeid') if q.get(k) and course and clazz]


# Keep the candidate URL order and identity inputs identical for navigation and
# answer filling. Legacy field names remain part of the record contract.
RECORD_URL_FIELDS = ('entry_url', 'answer_url', 'work_url', 'url', 'list_url')

def record_urls(record):
    """Candidate URLs in contract order, de-duplicated for every caller."""
    return list(dict.fromkeys(record.get(field) for field in RECORD_URL_FIELDS if record.get(field)))

def record_identities(record):
    result = set(record.get('identities') or [])
    for url in record_urls(record):
        result.update(url_identity(url))
    return result

ALLOWED = set('p div span br strong b em i u sub sup ol ul li table thead tbody tr td th blockquote pre code h3 h4 img a audio video source math mi mn mo mrow mfrac msqrt mroot msub msup msubsup munder mover munderover mtable mtr mtd mtext semantics annotation'.split())
DROP = {'script', 'style', 'input', 'textarea', 'button', 'iframe', 'object', 'embed', 'select'}

# The platform wraps whole question stems in <i>/<em> and resets the italics
# with its own CSS, which is dropped here. Italics around whole paragraphs are
# never real emphasis, so such wrappers are unwrapped; inline italics stay.
_ITALIC_WRAPPERS = {'i', 'em'}
_BLOCK_CONTENT = {'p', 'div', 'ul', 'ol', 'li', 'table', 'blockquote', 'pre', 'h3', 'h4'}

def _wraps_blocks(node):
    return node.tag in _ITALIC_WRAPPERS and any(
        isinstance(c, Node) and (c.tag in _BLOCK_CONTENT or (c.tag not in ALLOWED and _wraps_blocks_any(c)))
        for c in node.children)

def _wraps_blocks_any(node):
    return any(isinstance(c, Node) and (c.tag in _BLOCK_CONTENT or _wraps_blocks_any(c)) for c in node.children)

def _attachment_link(node, base_url):
    """Link for the platform's attachment frame, or None for any other iframe.

    The frame's src is an empty shell. The file is described by the frame's
    name (base64 of URL-encoded JSON, which the shell reads itself) and
    repeated in plain attributes.
    """
    src = node.attrs.get('src') or ''
    if 'attachment/insertCloud' not in src and node.attrs.get('module') != 'insertAttach':
        return None
    try:
        info = json.loads(unquote(base64.b64decode(node.attrs.get('name') or '').decode('ascii')))
    except ValueError:
        info = {}
    if not isinstance(info, dict):
        info = {}
    object_id = str(info.get('objectid') or node.attrs.get('objectid') or '')
    name = str(info.get('name') or node.attrs.get('filename') or '').strip() or '题目附件'
    link = str(info.get('url') or '')
    extra = ''
    if str(info.get('type') or '') not in {'url', 'note', 'zt', 'periodical'} and re.fullmatch(r'[A-Za-z0-9]{8,64}', object_id):
        link = urljoin(base_url, f'/mooc-ans/ueditorupload/read?objectId={object_id}&fileOriName={quote(name, safe="")}')
        extra = f' data-attach-id="{object_id}"'
    if not link.startswith(('https://', 'http://')):
        return f'<span>{html.escape(name)}（请在学习通原网页查看）</span>'
    return f'<a href="{html.escape(link, quote=True)}"{extra} target="_blank" rel="noopener noreferrer">{html.escape(name)}</a>'


def attachment_view_only_path(markup):
    """The page's view-only viewer path when downloads are not allowed, else ''."""
    found = re.search(r'ATTACH__NO_DOWNLOAD_PATH\s*=\s*["\']([^"\']+)', markup or '')
    if not found:
        return ''
    allow = next((n for n in parse(markup).all('input') if n.attrs.get('id') == 'allowDownloadAttachment'), None)
    return found.group(1) if allow is None or (allow.attrs.get('value') or '0') == '0' else ''


def safe_html(node, base_url='', asset=None):
    if isinstance(node, str):
        return html.escape(node)
    if node.tag == 'iframe':
        attachment = _attachment_link(node, base_url)
        if attachment is not None:
            return attachment
        src = urljoin(base_url, node.attrs.get('src') or '')
        if src.startswith(('https://', 'http://')):
            return f'<a href="{html.escape(src, quote=True)}" target="_blank" rel="noopener noreferrer">打开题目中的附件或媒体</a>'
        return ''
    if node.tag in DROP:
        return ''
    inside = ''.join(safe_html(c, base_url, asset) for c in node.children)
    if node.tag not in ALLOWED or _wraps_blocks(node):
        return inside
    attrs = ''
    if node.tag == 'img':
        src = node.attrs.get('data-original') or node.attrs.get('data-src') or node.attrs.get('src') or ''
        src = urljoin(base_url, src)
        if not src.startswith(('https://', 'http://', 'data:image/png;base64,', 'data:image/jpeg;base64,', 'data:image/gif;base64,')):
            return html.escape(node.attrs.get('alt', '[图片]'))
        if asset and not src.startswith('data:'):
            src = asset(src)
        attrs += f' src="{html.escape(src, quote=True)}" loading="lazy"'
        attrs += f' alt="{html.escape(node.attrs.get("alt") or "题目原图", quote=True)}"'
    elif node.tag == 'a':
        href = urljoin(base_url, node.attrs.get('href') or '')
        if href.startswith(('https://', 'http://')) and not platform_page_url(href):
            attrs += f' href="{html.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer"'
    elif node.tag in {'audio', 'video', 'source'}:
        src = urljoin(base_url, node.attrs.get('src') or '')
        if src.startswith(('https://', 'http://')):
            attrs += f' src="{html.escape(src, quote=True)}"'
        if node.tag != 'source':
            attrs += ' controls preload="none"'
    for key in ('colspan', 'rowspan'):
        value = node.attrs.get(key, '')
        if value.isdigit():
            attrs += f' {key}="{value}"'
    if node.tag == 'annotation':
        attrs += ' encoding="application/x-tex"'
    if node.attrs.get('data-latex'):
        attrs += f' data-latex="{html.escape(node.attrs["data-latex"], quote=True)}"'
    return f'<{node.tag}{attrs}>' + ('' if node.tag in VOID else inside + f'</{node.tag}>')

# Codes above 8 include compound, matching, ordering and language exercises.
# They must never silently become a free-text answer with the wrong encoding.
TYPE_MAP = {'0': 'single', '1': 'multiple', '2': 'blank', '3': 'judgment', '4': 'essay', '5': 'essay', '6': 'essay', '7': 'essay', '8': 'essay'}
SPECIAL_TYPE_MAP = {'9': 'compound', '10': 'matching', '11': 'ordering', '12': 'oral', '13': 'coding', '14': 'compound', '15': 'compound'}
# API-facing labels shipped with each parsed question. The front end keeps its
# own display table (ui/ui.js TYPES, preferred over q.label) - keep both in step
# when a question type is added.
TYPE_LABELS = {
    'single': '单选题', 'multiple': '多选题', 'blank': '填空题', 'judgment': '判断题',
    'essay': '简答 / 论述题', 'upload': '上传题', 'compound': '复合题',
    'matching': '连线题', 'ordering': '排序题', 'oral': '口语题', 'coding': '程序题',
    'unsupported': '特殊题型',
}

_SUB_QUESTION_CLASSES = {'subQuestion', 'subTiMu', 'clozeItem', 'readingSub', 'childQuestion'}

def question_nodes(root):
    candidates = [n for n in root.all() if set(n.attrs.get('class', '').split()) & {'singleQuesId', 'questionLi', 'TiMu'}]
    # Some PC skins wrap questionLi in TiMu. Keep the innermost actual question,
    # unless the outer node explicitly wraps compound sub-questions.
    sub_containers = {n for n in root.all() if set(n.attrs.get('class', '').split()) & _SUB_QUESTION_CLASSES}
    result = []
    for n in candidates:
        inner_candidates = [child for child in n.all() if child in candidates]
        if inner_candidates and not any(sub in n.all() for sub in sub_containers):
            continue
        if any(parent in sub_containers for parent in _ancestors(n)):
            continue
        result.append(n)
    return result


def _ancestors(node):
    cur = node.parent
    while cur is not None:
        yield cur
        cur = cur.parent


def question_id(n):
    f = fields(n)
    choices = [n.attrs.get('data'), n.attrs.get('data-questionid'), n.attrs.get('data-question-id'), f.get('questionId')]
    choices += [m.group(1) for k in f if (m := re.fullmatch(r'(?:answer)?type(\d+)', k or ''))]
    return next((str(v) for v in choices if re.fullmatch(r'\d+', str(v or ''))), '')


def _content_fingerprint(node, base_url=''):
    """Ignore layout wrappers; include original media, not just its alt text."""
    text = shared.collapse_whitespace(clean_text(node))
    text = re.sub(r'^\d+\s*[.、．]\s*', '', text)
    text = re.sub(r'^[(（【]?(?:单选题|多选题|判断题|填空题|简答题|论述题|计算题)[)）】]?[\s:：]*', '', text)
    media = [urljoin(base_url, x.attrs.get('data-original') or x.attrs.get('data-src') or x.attrs.get('src') or '') for x in node.all() if x.tag in {'img', 'iframe', 'audio', 'video', 'source'}]
    maths = [safe_html(x, base_url) for x in node.all('math')]
    links = [urljoin(base_url, x.attrs.get('href', '')) for x in node.all('a') if x.attrs.get('href')]
    return [text, media, maths, links]

def _extract_options(node, kind, base_url='', asset=None):
    options = []
    candidates = node.all(cls='answerBg') or node.all(cls='answerList') or node.all(cls='optionCon')
    # PC: ul.mark_letter > li; phone: div.answerList.radio / .check.
    if not candidates:
        for container in node.all(cls='mark_letter') + node.all(cls='stem_answer'):
            candidates.extend(container.all('li'))
    if not candidates and kind in {'single', 'multiple', 'judgment'}:
        candidates = node.all('li')
    for opt in candidates:
        opt_text = clean_text(opt)
        radio = next((x for x in opt.all('input') if x.attrs.get('type', '').lower() in {'radio', 'checkbox'}), None)
        label = (radio.attrs.get('value') if radio else None) or opt.attrs.get('data') or opt.attrs.get('data-value') or ''
        marker = opt.first(cls='num_option') or opt.first(cls='num_option_dx')
        if not label and marker:
            label = marker.attrs.get('data') or marker.attrs.get('data-value') or clean_text(marker)
        prefix = re.match(r'^\s*([A-Z])\s*[.．、:：\s]', opt_text)
        if not label and prefix:
            label = prefix.group(1)
        label = str(label or '').strip()
        if kind == 'judgment' and label.lower() in {'true', 'false'}:
            label = label.lower()
        if not re.fullmatch(r'[A-Z]|true|false|0|1', label):
            continue
        if any(o['value'] == label for o in options):
            continue
        content = opt.first(cls='after') or opt.first(cls='answer_p') or opt.first(cls='optionContent') or opt.first(cls='qtDetail') or opt
        options.append({'value': label, 'text': clean_text(content), 'html': safe_html(content, base_url, asset), '_fingerprint': _content_fingerprint(content, base_url)})
    if kind == 'judgment' and not options:
        options = [{'value': 'true', 'text': '正确', 'html': '正确'}, {'value': 'false', 'text': '错误', 'html': '错误'}]
    return options


def _parse_sub_questions(node, parent_qid, base_url='', asset=None):
    sub_nodes = [c for c in node.all() if set(c.attrs.get('class', '').split()) & _SUB_QUESTION_CLASSES]
    # Keep outermost sub-question containers inside this parent.
    sub_nodes = [s for s in sub_nodes if not any(p in sub_nodes for p in _ancestors(s))]
    subs = []
    for idx, sub in enumerate(sub_nodes, 1):
        sf = fields(sub)
        sub_qid = question_id(sub) or f'{parent_qid}_{idx}'
        sub_stem = sub.first(cls='qtContent') or sub.first(cls='workTextWrap') or sub.first(cls='timuStyle') or sub.first(cls='mark_name') or sub.first(cls='Zy_TItle') or sub
        sub_text = clean_text(sub_stem)
        sub_code = sf.get('type' + sub_qid, sf.get('answertype' + sub_qid, sf.get('questionType', '')))
        sub_kind = TYPE_MAP.get(sub_code) or SPECIAL_TYPE_MAP.get(sub_code) or 'essay'
        if not sub_code:
            for label, val in [('多选', 'multiple'), ('单选', 'single'), ('判断', 'judgment'), ('填空', 'blank')]:
                if label in sub_text[:50]:
                    sub_kind = val
                    break
        sub_opts = _extract_options(sub, sub_kind, base_url, asset)
        if sub_opts and sub_kind == 'essay':
            sub_kind = 'single'
        subs.append({
            'id': sub_qid,
            'index': idx,
            'type': sub_kind,
            'type_code': sub_code,
            'label': TYPE_LABELS.get(sub_kind, '子题'),
            'text': sub_text,
            'html': safe_html(sub_stem, base_url, asset),
            'options': [{k: v for k, v in o.items() if k != '_fingerprint'} for o in sub_opts],
        })
    return subs


def _media_hints(node):
    hints = []
    if node.all('audio'):
        hints.append('含音频媒体')
    if node.all('video'):
        hints.append('含视频媒体')
    for src in node.all('source'):
        t = (src.attrs.get('type') or '').lower()
        if 'audio' in t and '含音频媒体' not in hints:
            hints.append('含音频媒体')
        if 'video' in t and '含视频媒体' not in hints:
            hints.append('含视频媒体')
    return hints


def _infer_blank_count(text, stem=None):
    """Infer fill-in-the-blank slot count on read-only pages without input controls."""
    raw = str(text or '')
    underscores = re.findall(r'_{3,}|＿{2,}', raw)
    if underscores:
        return min(len(underscores), 20)
    parens = re.findall(r'[（(][\s\u3000]{2,}[）)]', raw)
    if parens:
        return min(len(parens), 20)
    if stem is not None:
        empty_u = [u for u in stem.all('u') if not clean_text(u) and len(u.text()) >= 2]
        if empty_u:
            return min(len(empty_u), 20)
    return 1


_BADGE_TYPE_KEYWORDS = [
    ('不定项', 'multiple'), ('多选', 'multiple'), ('单选', 'single'), ('判断', 'judgment'), ('填空', 'blank'),
    ('简答', 'essay'), ('论述', 'essay'), ('计算', 'essay'), ('问答', 'essay'), ('名词解释', 'essay'),
    ('分析', 'essay'), ('主观', 'essay'), ('作文', 'essay'), ('写作', 'essay'), ('材料', 'essay'),
    ('完形', 'compound'), ('阅读', 'compound'), ('复合', 'compound'),
    ('连线', 'matching'), ('排序', 'ordering'), ('口语', 'oral'), ('程序', 'coding'), ('编程', 'coding'),
]
_TYPE_TO_CODE = {
    'single': '0', 'multiple': '1', 'blank': '2', 'judgment': '3', 'essay': '4',
    'compound': '9', 'matching': '10', 'ordering': '11', 'oral': '12', 'coding': '13',
}


def parse_questions(markup, base_url='', asset=None):
    root = parse(markup)
    result = []
    for n in question_nodes(root):
        f = fields(n)
        qid = question_id(n)
        sub_set = {c for c in n.all() if set(c.attrs.get('class', '').split()) & _SUB_QUESTION_CLASSES}
        def _outer_first(cls_name):
            for hit in n.all(cls=cls_name):
                if hit not in sub_set and not any(p in sub_set for p in _ancestors(hit)):
                    return hit
            return None
        stem = _outer_first('qtContent') or _outer_first('workTextWrap') or _outer_first('timuStyle') or _outer_first('mark_name') or _outer_first('Zy_TItle')
        if not stem or not qid:
            continue
        text = clean_text(stem)
        if not text and not any(stem.all(tag) for tag in ('img', 'math', 'audio', 'video', 'iframe')):
            continue
        code = f.get('type' + qid, f.get('answertype' + qid, f.get('questionType', f.get('questionDataType', ''))))
        kind = TYPE_MAP.get(code) or SPECIAL_TYPE_MAP.get(code) or 'unsupported'
        heading = (
            _outer_first('mark_name')
            or _outer_first('titType')
            or _outer_first('stemGray')
            or _outer_first('stemDiv')
            or _outer_first('tit')
            or stem
        )
        heading_text = clean_text(heading)
        type_text = n.attrs.get('typename', '') + ' ' + heading_text[:70]
        if not code:
            badge_m = re.match(r'^\s*(?:\d+\s*[.、．]\s*)?[(（【]\s*([^)）】]{1,24})[)）】]', heading_text)
            badge_text = (n.attrs.get('typename', '') + ' ' + (badge_m.group(1) if badge_m else '')).strip()
            matched_kind = None
            if badge_text:
                for label, value in _BADGE_TYPE_KEYWORDS:
                    if label in badge_text:
                        matched_kind = value
                        break
            if matched_kind is None:
                for label, value in [
                    ('多选', 'multiple'), ('单选', 'single'), ('判断', 'judgment'), ('填空', 'blank'),
                    ('简答', 'essay'), ('论述', 'essay'), ('计算', 'essay'),
                    ('完形', 'compound'), ('阅读', 'compound'), ('复合', 'compound'),
                    ('连线', 'matching'), ('排序', 'ordering'), ('口语', 'oral'), ('程序', 'coding'), ('编程', 'coding'),
                ]:
                    if label in type_text:
                        matched_kind = value
                        break
            if matched_kind is not None:
                kind = matched_kind
                code = _TYPE_TO_CODE[kind]
        elif code.isdigit() and int(code) > 8 and kind == 'unsupported':
            for label, value in [('完形', 'compound'), ('阅读', 'compound'), ('连线', 'matching'), ('排序', 'ordering'), ('口语', 'oral'), ('程序', 'coding'), ('编程', 'coding')]:
                if label in type_text:
                    kind = value
                    break

        sub_questions = _parse_sub_questions(n, qid, base_url, asset)
        if sub_questions and kind == 'unsupported':
            kind = 'compound'

        options = [] if sub_questions else _extract_options(n, kind, base_url, asset)
        # 'answertype{qid}' is platform metadata, never an answer blank.
        # Match supported answer field shapes for this exact question instead
        # of treating every field beginning with 'answer' as an editor.
        answer_pattern = re.compile(r'(?:answers?' + re.escape(qid) + r'(?:[_-][\w-]+)?|answerEditor' + re.escape(qid) + r'(?:[_-]?\d+)?|answerEditor)')
        def answer_name(control):
            return next((control.attrs.get(key) for key in ('name', 'id')
                         if answer_pattern.fullmatch(control.attrs.get(key, ''))), None)
        answers = [x for x in n.all() if x.tag in {'textarea', 'input'}
                   and x.attrs.get('type', '').lower() not in {'radio', 'checkbox'} and answer_name(x)]
        blank_names = list(dict.fromkeys(answer_name(x) for x in answers
                                        if re.match(r'answers?\d+[_-]', answer_name(x))))
        if kind == 'blank' and not blank_names:
            blank_names = list(dict.fromkeys(answer_name(x) for x in answers
                                            if answer_name(x) != 'answer' + qid))
        # The school PC page explicitly declares the number of UEditor blanks.
        # Prefer those editors over any hidden aggregate or mirror field.
        school_count = f.get('tiankongsize' + qid, '')
        if kind == 'blank' and str(school_count).isdigit() and 0 < int(school_count) <= 200:
            exact = ['answerEditor' + qid + str(i) for i in range(1, int(school_count) + 1)]
            if all(any(answer_name(x) == name for x in answers) for name in exact):
                blank_names = exact
        # Phone blankNum lists the exact suffix for each blank; do not infer by order.
        suffixes = f.get('blankNum' + qid, '')
        if kind == 'blank' and suffixes:
            exact = ['answer' + qid + s for s in suffixes.split(',') if s]
            if exact and all(any(x.attrs.get('name') == name or x.attrs.get('id') == name for x in answers) for name in exact):
                blank_names = exact
        # Upload-only questions are commonly reported with an unknown type
        # code, but their question container exposes a native file input.  Keep
        # them distinct so saved attachments can be filled automatically.
        has_file_input = any(x.tag == 'input' and x.attrs.get('type', '').lower() == 'file' for x in n.all())
        if kind == 'unsupported' and has_file_input:
            kind = 'upload'
        if kind == 'unsupported' and not options:
            label_or_text = f'{type_text} {text}'
            if (any(tok in base_url for tok in ('/exam-ans/', '/exam/phone/', '/mooc2/exam/'))
                    or any(tok in label_or_text for tok in ('其它', '其他', '论文', '论述'))
                    or re.search(r'(?:论文|论述|写作|字数|电子版|PDF|附件提交)', text, re.I)):
                kind = 'essay'
        if kind in {'single', 'multiple'} and not options:
            kind = 'unsupported'
        fingerprint = [qid, code or kind, _content_fingerprint(stem, base_url), [(o['value'], o.pop('_fingerprint', o['text'])) for o in options], blank_names]
        signature = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()[:24]
        type_label = '论文题' if (kind == 'essay' and '论文' in f'{type_text} {text}') else TYPE_LABELS[kind]
        item = {'id': qid, 'type': kind, 'type_code': code, 'label': type_label, 'text': text,
                'html': safe_html(stem, base_url, asset), 'options': options, 'blank_names': blank_names,
                'blank_count': len(blank_names) or (_infer_blank_count(text, stem) if kind == 'blank' else 0), 'signature': signature}
        if sub_questions:
            item['sub_questions'] = sub_questions
            sub_text = '\n'.join(f'({s["index"]}) {s["text"]}' for s in sub_questions if s.get('text'))
            if sub_text:
                item['text'] = (text + '\n' + sub_text).strip()
            sub_html = ''.join(f'<div class="sub-question"><strong>({s["index"]}) {html.escape(s["label"])}</strong>{s["html"]}</div>' for s in sub_questions)
            if sub_html:
                item['html'] = item['html'] + sub_html
        hints = _media_hints(n)
        if hints:
            item['media_hints'] = hints
        result.append(item)
    return result


def extract_mobile_question_links(markup, base_url=''):
    """Extract per-question URLs from mobile answer sheet / pagination controls."""
    root = parse(markup)
    urls = []
    seen = set()

    def _add(url):
        if not url:
            return
        full = urljoin(base_url, html.unescape(url))
        if full.startswith(('http://', 'https://')) and full not in seen:
            seen.add(full)
            urls.append(full)

    for node in root.all():
        if node.tag in {'script', 'style'}:
            continue
        href = node.attrs.get('href') or node.attrs.get('data-url') or ''
        if href and re.search(r'(?:questionId|pageNum|questionIndex)=', href, re.I):
            _add(href)
        for attr in ('onclick', 'data-onclick'):
            val = node.attrs.get(attr) or ''
            m = re.search(r"getTheNextQuestion\(\s*['\"]?(\d+)['\"]?", val)
            if m and base_url:
                qid = m.group(1)
                parsed = urlsplit(base_url)
                qs = parse_qs(parsed.query)
                if 'questionId' in qs:
                    new_q = re.sub(r'([?&])questionId=\d+', rf'\1questionId={qid}', base_url)
                else:
                    sep = '&' if '?' in base_url else '?'
                    new_q = f'{base_url}{sep}questionId={qid}'
                _add(new_q)
    # Also check hidden questionIds list if present on mobile pages.
    f = fields(root)
    raw_ids = f.get('questionIds') or f.get('allQuestionIds') or ''
    if raw_ids and base_url:
        for qid in re.findall(r'\d+', raw_ids):
            if 'questionId=' in base_url:
                _add(re.sub(r'([?&])questionId=\d+', rf'\1questionId={qid}', base_url))
            else:
                sep = '&' if '?' in base_url else '?'
                _add(f'{base_url}{sep}questionId={qid}')
    return urls


def _has_mobile_pagination_controls(root):
    """Detect rendered mobile question-paging controls, not unused script helpers."""
    for node in root.all():
        if node.tag in {'script', 'style'}:
            continue
        for attr_name, attr_val in node.attrs.items():
            if attr_name != 'style' and attr_val and re.search(
                r'(?:getTheNextQuestion|gotoWorkAnswerSheet|answerSheet)\s*\(', attr_val
            ):
                return True
        if node.tag in {'a', 'button', 'span', 'div'} and re.fullmatch(
            r'(?:上一题|下一题|答题卡)', clean_text(node)
        ):
            return True
    return False


def question_diagnostics(markup, questions=None):
    """Report partial/ambiguous parses without claiming a phone page is the full work."""
    root = parse(markup)
    questions = parse_questions(markup) if questions is None else questions
    f = fields(root)
    counts = [int(f[k]) for k in ('questionCount', 'totalQuestion', 'totalQuestionCount', 'questionNum', 'totalCount') if str(f.get(k, '')).isdigit()]
    # Section headings such as 单选题（共10题） are not the whole work.
    # Read only explicitly named totals outside question bodies.
    question_roots = set(question_nodes(root))
    def summary_text(node):
        if isinstance(node, str):
            return node
        if node in question_roots or node.tag in {'script', 'style'}:
            return ''
        return ''.join(summary_text(child) for child in node.children) + ('\n' if node.tag in BLOCK else '')
    text = summary_text(root)
    if not counts:
        counts = [int(v) for v in re.findall(r'(?:总题数|题目总数|题量)\s*[：:]?\s*(\d+)\s*(?:题|道)?', text)]
    expected = max(counts) if counts else None
    ids = [q['id'] for q in questions]
    reasons = []
    if len(ids) != len(set(ids)):
        reasons.append('页面出现重复题目编号，不能安全对应答案')
    nodes = question_nodes(root)
    if len(questions) < len(nodes):
        reasons.append('部分题目未能识别，请在原网页核对')
    if expected is not None and len(questions) != expected:
        reasons.append(f'页面标示 {expected} 题，目前只识别到 {len(questions)} 题')
    phone = bool(root.all(cls='singleQuesId')) and _has_mobile_pagination_controls(root)
    # Single-question mobile navigation does not expose a trustworthy total on
    # every platform version. Do not mistake that page for the complete work.
    if phone and expected is None:
        reasons.append('当前为手机分页题目，尚未核实作业全部题数')
    return {'expected_count': expected, 'parsed_count': len(questions), 'complete': bool(questions) and not reasons, 'warnings': reasons}


def page_identity(markup, url):
    """Only URL/form identity fields; never mine arbitrary scripts or question text."""
    result = set(url_identity(url))
    f = {str(k).lower(): v for k, v in fields(parse(markup)).items() if k}
    course = f.get('courseid') or f.get('courseidinput')
    clazz = f.get('classid') or f.get('clazzid')
    host = platform_host(urlsplit(url).hostname)
    if course and clazz:
        for kind, names in [('taskrefid', ('taskrefid', 'workrelationid')), ('workid', ('workid',))]:
            for name in names:
                if f.get(name):
                    result.add(f'{host}:{course}:{clazz}:{kind}:{f[name]}')
    return sorted(result)

def is_login(markup, url):
    path = urlsplit(url).path.casefold()
    host = urlsplit(url).hostname or ''
    if 'passport' in host or any(x in path for x in ('login', 'fanyalogin')):
        return True
    root = parse(markup)
    return any(n.attrs.get('type') == 'password' for n in root.all('input'))

def _with_cp_prefix(path: str, markup: str, base: str) -> str:
    clean = path.replace('&amp;', '&').strip()
    if clean.startswith(('http://', 'https://')):
        return clean
    if clean.startswith('/work/') or clean.startswith('/exam/'):
        cp_match = re.search(r"""_CP_\s*=\s*['"]([^'"]+)['"]""", markup)
        if cp_match:
            cp = cp_match.group(1).rstrip('/')
            if cp and not clean.startswith(cp + '/'):
                clean = cp + clean
    return urljoin(base, clean)


def phone_entry(markup, base):
    match = re.search(r"['\"]((?:/mooc-ans)?/work/phone/doHomeWork\?[^'\"]+)", markup)
    return _with_cp_prefix(match.group(1), markup, base) if match else None


def phone_view_entry(markup, base):
    """Extract read-only view link (`selectWorkQuestionYiPiYue`) from mobile `task-work`."""
    match = re.search(r"['\"]((?:/mooc-ans)?/work/phone/selectWorkQuestionYiPiYue\?[^'\"]+)", markup)
    if not match or '+' in match.group(1):
        return None
    resolved = _with_cp_prefix(match.group(1), markup, base)
    return resolved if url_identity(resolved) else None


def phone_report_detail(markup, base):
    """Extract the read-only `isReport=false` detail link from mobile `作业报告` pages."""
    match = re.search(
        r"""['"]((?:/mooc-ans)?/work/(?:phone/)?selectWorkQuestionYiPiYue\?[^'"\r\n]*isReport=false[^'"\r\n]*)['"]""",
        markup,
    )
    if match and '+' not in match.group(1):
        candidate = match.group(1).replace('&amp;', '&')
        if candidate.endswith('times='):
            times_val = str(fields(parse(markup)).get('times') or '0')
            if times_val.isdigit():
                candidate += times_val
        resolved = _with_cp_prefix(candidate, markup, base)
        if url_identity(resolved):
            return resolved
    # Mobile 作业报告 pages sometimes assemble the redirect via JS string concatenation
    # (leaving `?courseId=` literal). Fall back to appending `isReport=false` on the current URL.
    if base and '/selectworkquestionyipiyue' in urlsplit(base).path.lower() and url_identity(base):
        if 'isReport=' in markup or '作业报告' in markup:
            sep = '&' if '?' in base else '?'
            if re.search(r'([?&])isReport=[^&]*', base):
                return re.sub(r'([?&])isReport=[^&]*', r'\1isReport=false', base)
            return f'{base}{sep}isReport=false'
    return None

def explicit_status(text):
    """Map a course-list row's own wording onto the canonical status.

    This is the list-row vocabulary. Two other readers keep narrower sets on
    purpose: engine.update_metadata matches the detail page's submit phrases and
    navigation matches the school row's 待做. Unifying them changes edge-case
    verdicts, so keep them in step deliberately rather than by accident.
    """
    if re.search(r'未交|未提交|未完成|未作答|待完成|待做', text):
        return 'pending'
    if re.search(r'已提交|已交|已完成|待批阅|已批阅|已作答|交卷成功', text):
        return 'submitted'
    if re.search(r'未开始|尚未开放|未开放', text):
        return 'not_started'
    return 'unknown'
