"""Files attached to a question: looked up live, previewed in the page, downloadable.

The platform inserts an attachment as an empty shell page plus a file id. The
real addresses are signed and expire, so only the id is stored with the
assignment and the address is asked for again each time the file is opened.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import PurePosixPath
import re
import threading
from urllib.parse import urlsplit

import homework_http as http_pool
import homework_school as school

MAX_FILE_BYTES = 100 * 1024 * 1024
IMAGE_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
               '.gif': 'image/gif', '.webp': 'image/webp', '.bmp': 'image/bmp'}
_CACHE_ITEMS = 6
_CACHE_ITEM_BYTES = 20 * 1024 * 1024
_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()


def find_attachment(record, object_id):
    """The record's own attachment with this id; never an arbitrary file."""
    for item in record.get('attachments') or []:
        if object_id and item.get('object_id') == object_id:
            return item
    raise ValueError('这份作业里没有这个附件，请重新读取题目')


def _status(context, item):
    """Ask the platform where the file is now."""
    page = urlsplit(item.get('url') or '')
    if page.scheme not in {'http', 'https'} or not school.is_platform_host(page.hostname):
        raise ValueError('附件不在学习通站点上，请在原网页查看')
    response = None
    try:
        response = context.request.get(f'https://{page.netloc}/ananas/status/{item["object_id"]}',
                                       timeout=15000, fail_on_status_code=False)
        data = response.json() if response.status == 200 else None
    except ValueError:
        data = None  # a login or error page instead of JSON
    finally:
        http_pool.dispose_response(response)
    if not isinstance(data, dict) or data.get('status') != 'success':
        raise ValueError('学习通没有返回附件信息，请确认登录后重试')
    return data


def _name(item, data):
    name = PurePosixPath(str(item.get('name') or data.get('filename') or '附件').replace('\\', '/')).name
    return re.sub(r'[\x00-\x1f]', '', name)[:180] or '附件'


def _preview_kind(name, data):
    ext = PurePosixPath(name).suffix.lower()
    if ext in IMAGE_TYPES:
        return 'image'
    if ext == '.pdf' or data.get('pdf'):
        return 'pdf'
    return 'text' if ext == '.txt' else ''


def _length(data):
    try:
        return int(data.get('length') or 0)
    except (TypeError, ValueError):
        return 0


def info(context, record, object_id):
    """Name, size and preview kind ('pdf', 'image', 'text' or '' for none)."""
    item = find_attachment(record, object_id)
    if item.get('no_download'):
        return {'name': item.get('name'), 'size': 0, 'pages': 0, 'preview': '', 'download': False}
    data = _status(context, item)
    name, size = _name(item, data), _length(data)
    return {'name': name, 'size': size, 'pages': data.get('pagenum') or 0,
            'preview': _preview_kind(name, data) if size <= MAX_FILE_BYTES else '',
            'download': size <= MAX_FILE_BYTES}


def _fetch(context, url):
    parsed = urlsplit(str(url or ''))
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or school._is_reserved_host(parsed.hostname):
        raise ValueError('学习通没有提供可用的附件地址')
    response = None
    try:
        # The platform hands out http:// addresses that its own page upgrades.
        response = context.request.get(re.sub(r'^http:', 'https:', url), timeout=60000, fail_on_status_code=False)
        if response.status != 200:
            raise ValueError(f'附件读取失败（HTTP {response.status}），请稍后重试')
        return response.body()
    finally:
        http_pool.dispose_response(response)


def read(context, record, object_id, *, preview=False, scope=''):
    """Return (bytes, mime, file name) of the original file or of its preview."""
    item = find_attachment(record, object_id)
    if item.get('no_download'):
        raise ValueError('老师没有开放这个附件的下载，请在学习通查看')
    cache_key = (scope, object_id, bool(preview))
    with _CACHE_LOCK:
        if cache_key in _CACHE:
            _CACHE.move_to_end(cache_key)
            return _CACHE[cache_key]
    data = _status(context, item)
    if _length(data) > MAX_FILE_BYTES:
        raise ValueError('附件超过 100 MB，请在学习通下载')
    name, mime = _name(item, data), 'application/octet-stream'
    if preview:
        kind = _preview_kind(name, data)
        if not kind:
            raise ValueError('这种文件不能在页面里预览，请下载后查看')
        body = _fetch(context, (data.get('pdf') if kind == 'pdf' else '') or data.get('download'))
        if kind == 'pdf':
            if not body.startswith(b'%PDF-'):
                raise ValueError('学习通还没有生成预览，请下载后查看')
            mime = 'application/pdf'
        elif kind == 'image':
            mime = IMAGE_TYPES[PurePosixPath(name).suffix.lower()]
        else:
            try:
                text = body.decode('utf-8-sig')
            except UnicodeDecodeError:
                text = body.decode('gb18030', errors='replace')
            body, mime = text.encode('utf-8'), 'text/plain; charset=utf-8'
    else:
        body = _fetch(context, data.get('download'))
    result = (body, mime, name)
    if len(body) <= _CACHE_ITEM_BYTES:
        with _CACHE_LOCK:
            _CACHE[cache_key] = result
            while len(_CACHE) > _CACHE_ITEMS:
                _CACHE.popitem(last=False)
    return result
