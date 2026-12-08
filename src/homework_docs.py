"""Safe offline document extraction (DOCX, PPTX, PDF), caching, and Windows OCR.

Security invariants:
- OOXML archives reject XXE (<!DOCTYPE / <!ENTITY), path traversal (../),
  ZipBomb compression ratios (> 100), and excessive entry counts/byte sizes.
- OCR results are stored strictly in question['ocr_text'] and never overwrite
  images or pollute question['text'].
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from urllib.parse import quote
import zipfile
import xml.etree.ElementTree as ET

try:
    import pypdf
    from pypdf.errors import FileNotDecryptedError, PdfReadError, PdfStreamError
except ImportError:  # pragma: no cover - pypdf is bundled in vendor/wheels
    pypdf = None
    FileNotDecryptedError = PdfReadError = PdfStreamError = Exception


W_NS = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
A_NS = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
C_NS = '{http://schemas.openxmlformats.org/drawingml/2006/chart}'

MAX_ARCHIVE_ENTRIES = 2000
MAX_ENTRY_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_COMPRESS_RATIO = 100.0
MAX_DOC_CACHE_BYTES = 30 * 1024 * 1024
ALLOWED_DOC_EXTS = frozenset({'.docx', '.pptx', '.pdf'})

_XXE_RE = re.compile(br'<!\s*(?:DOCTYPE|ENTITY)\b', re.IGNORECASE)
_SLIDE_RE = re.compile(r'^ppt/slides/slide(\d+)\.xml$', re.IGNORECASE)
_CHART_RE = re.compile(r'^word/charts/chart(\d+)\.xml$', re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r'[^A-Za-z0-9._\-\u4e00-\u9fff]+')


class UnsafeArchiveError(ValueError):
    """Raised when an OOXML archive fails ZipBomb, traversal, or XXE checks."""


def _validate_member_name(name: str) -> None:
    if not name or '\x00' in name or name.startswith(('/', '\\')) or '\\' in name:
        raise UnsafeArchiveError(f'非法归档路径: {name!r}')
    if ':' in name:
        raise UnsafeArchiveError(f'非法归档盘符路径: {name!r}')
    parts = PurePosixPath(name).parts
    if any(part in ('..', '') for part in parts):
        raise UnsafeArchiveError(f'检测到路径穿越: {name!r}')


def _check_xml_safe(xml_bytes: bytes, label: str = '') -> None:
    if _XXE_RE.search(xml_bytes):
        raise UnsafeArchiveError(f'检测到潜在 XXE 声明，已拒绝解析: {label}')


def _read_safe_zip_members(source, wanted_predicate=None) -> dict[str, bytes]:
    """Open a ZIP/OOXML source safely, enforcing ZipBomb & path traversal limits."""
    stream = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
    try:
        zf = zipfile.ZipFile(stream, 'r')
    except zipfile.BadZipFile as exc:
        raise ValueError('文档压缩包损坏或格式无效') from exc

    members: dict[str, bytes] = {}
    total_uncompressed = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise UnsafeArchiveError(f'归档条目过多 ({len(infos)} > {MAX_ARCHIVE_ENTRIES})')
        for info in infos:
            _validate_member_name(info.filename)
            if info.is_dir():
                continue
            if info.file_size > MAX_ENTRY_BYTES:
                raise UnsafeArchiveError(f'单文件解压体积超限: {info.filename}')
            if info.compress_size == 0 and info.file_size > 0:
                raise UnsafeArchiveError(f'异常压缩比 (0 压缩体积): {info.filename}')
            if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESS_RATIO:
                raise UnsafeArchiveError(f'压缩比超过安全阈值 ({MAX_COMPRESS_RATIO}): {info.filename}')
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_TOTAL_BYTES:
                raise UnsafeArchiveError('归档总解压体积超过安全上限')

            if wanted_predicate is not None and not wanted_predicate(info.filename):
                continue

            with zf.open(info, 'r') as fp:
                data = fp.read(MAX_ENTRY_BYTES + 1)
            if len(data) > MAX_ENTRY_BYTES:
                raise UnsafeArchiveError(f'实际解压体积超限: {info.filename}')
            if info.compress_size > 0 and (len(data) / info.compress_size) > MAX_COMPRESS_RATIO:
                raise UnsafeArchiveError(f'实际压缩比超过安全阈值: {info.filename}')
            members[info.filename] = data
    return members


def _parse_xml_safe(xml_bytes: bytes, label: str = '') -> ET.Element:
    _check_xml_safe(xml_bytes, label)
    return ET.fromstring(xml_bytes)


def _w_paragraph_text(p_elem: ET.Element) -> str:
    parts = []
    for node in p_elem.iter():
        if node.tag == f'{W_NS}t' and node.text:
            parts.append(node.text)
        elif node.tag == f'{W_NS}tab':
            parts.append('\t')
        elif node.tag in (f'{W_NS}br', f'{W_NS}cr'):
            parts.append('\n')
    return ''.join(parts).strip()


def _extract_docx_table(tbl_elem: ET.Element) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in tbl_elem:
        if tr.tag != f'{W_NS}tr':
            continue
        row_cells: list[str] = []
        for tc in tr:
            if tc.tag != f'{W_NS}tc':
                continue
            # Use tc.iter(W_NS + 'p') recursively to cover merged cells & nested tables.
            cell_paras = [_w_paragraph_text(p) for p in tc.iter(f'{W_NS}p')]
            cell_text = '\n'.join(text for text in cell_paras if text)
            row_cells.append(cell_text)
        if any(row_cells):
            rows.append(row_cells)
    return rows


def _extract_docx_chart(xml_bytes: bytes, name: str) -> dict:
    root = _parse_xml_safe(xml_bytes, name)
    titles = [t.text.strip() for t in root.iter(f'{A_NS}t') if t.text and t.text.strip()]
    series_list = []
    for ser in root.iter(f'{C_NS}ser'):
        ser_name_parts = [v.text.strip() for tx in ser.findall(f'.//{C_NS}tx') for v in tx.iter()
                          if v.tag in (f'{C_NS}v', f'{A_NS}t', f'{C_NS}t') and v.text and v.text.strip()]
        cats = [v.text.strip() for cat in ser.findall(f'.//{C_NS}cat') for v in cat.iter(f'{C_NS}v')
                if v.text and v.text.strip()]
        vals = [v.text.strip() for val in ser.findall(f'.//{C_NS}val') for v in val.iter(f'{C_NS}v')
                if v.text and v.text.strip()]
        series_list.append({
            'name': ' '.join(ser_name_parts),
            'categories': cats,
            'values': vals,
        })
    summary_parts = []
    if titles:
        summary_parts.append('图表: ' + ' / '.join(dict.fromkeys(titles)))
    for idx, ser in enumerate(series_list, 1):
        label = ser['name'] or f'系列{idx}'
        if ser['categories'] and ser['values']:
            pairs = [f'{c}={v}' for c, v in zip(ser['categories'], ser['values'])]
            summary_parts.append(f'{label}: ' + ', '.join(pairs))
        elif ser['values']:
            summary_parts.append(f'{label}: ' + ', '.join(ser['values']))
    return {
        'name': name,
        'titles': titles,
        'series': series_list,
        'summary': ' | '.join(summary_parts),
    }


def extract_docx(source) -> dict:
    """Safely extract paragraphs, tables (merged/nested), and charts from a DOCX."""
    def wanted(name: str) -> bool:
        return name == 'word/document.xml' or bool(_CHART_RE.match(name))

    members = _read_safe_zip_members(source, wanted_predicate=wanted)
    doc_bytes = members.get('word/document.xml')
    if not doc_bytes:
        raise ValueError('DOCX 缺少 word/document.xml')

    root = _parse_xml_safe(doc_bytes, 'word/document.xml')
    body = root.find(f'{W_NS}body')
    if body is None:
        body = root

    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    text_blocks: list[str] = []

    def _walk_body(container: ET.Element) -> None:
        for child in container:
            if child.tag == f'{W_NS}p':
                text = _w_paragraph_text(child)
                if text:
                    paragraphs.append(text)
                    text_blocks.append(text)
            elif child.tag == f'{W_NS}tbl':
                rows = _extract_docx_table(child)
                if rows:
                    tables.append(rows)
                    text_blocks.append('\n'.join(' | '.join(cell for cell in row) for row in rows))
            elif child.tag in (f'{W_NS}sdt', f'{W_NS}sdtContent'):
                _walk_body(child)

    _walk_body(body)

    charts: list[dict] = []
    chart_names = sorted(
        (n for n in members if _CHART_RE.match(n)),
        key=lambda n: int(_CHART_RE.match(n).group(1)),
    )
    for cname in chart_names:
        chart = _extract_docx_chart(members[cname], cname)
        charts.append(chart)
        if chart['summary']:
            text_blocks.append(chart['summary'])

    return {
        'ok': True,
        'kind': 'docx',
        'text': '\n\n'.join(text_blocks).strip(),
        'paragraphs': paragraphs,
        'tables': tables,
        'charts': charts,
        'warnings': [],
    }


def extract_pptx(source) -> dict:
    """Safely extract all <a:p> text across slides (including grouped shapes)."""
    def wanted(name: str) -> bool:
        return bool(_SLIDE_RE.match(name))

    members = _read_safe_zip_members(source, wanted_predicate=wanted)
    slide_names = sorted(
        (n for n in members if _SLIDE_RE.match(n)),
        key=lambda n: int(_SLIDE_RE.match(n).group(1)),
    )
    if not slide_names:
        raise ValueError('PPTX 未包含任何幻灯片 (ppt/slides/slide*.xml)')

    slides: list[dict] = []
    text_blocks: list[str] = []
    for sname in slide_names:
        idx = int(_SLIDE_RE.match(sname).group(1))
        root = _parse_xml_safe(members[sname], sname)
        paras = []
        for p in root.iter(f'{A_NS}p'):
            line = ''.join(t.text for t in p.iter(f'{A_NS}t') if t.text).strip()
            if line:
                paras.append(line)
        slide_text = '\n'.join(paras)
        slides.append({'index': idx, 'text': slide_text})
        if slide_text:
            text_blocks.append(f'[第 {idx} 页]\n{slide_text}')

    return {
        'ok': True,
        'kind': 'pptx',
        'slide_count': len(slides),
        'slides': slides,
        'text': '\n\n'.join(text_blocks).strip(),
        'warnings': [],
    }


def _garbled_ratio(text: str) -> float:
    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return 0.0
    bad = 0
    for ch in non_ws:
        code = ord(ch)
        if ch == '\ufffd' or code < 32 or (0xE000 <= code <= 0xF8FF):
            bad += 1
    return bad / len(non_ws)


def extract_pdf(source) -> dict:
    """Extract text and page summary from PDF using pypdf, with fallback markers."""
    if pypdf is None:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'dependency_missing',
            'reason': '缺少 pypdf 依赖，无法提取 PDF 正文',
            'page_count': 0,
            'pages': [],
            'text': '',
        }

    data = Path(source).read_bytes() if isinstance(source, (str, Path)) else bytes(source)
    try:
        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
    except (PdfStreamError, PdfReadError, ValueError, OSError) as exc:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'corrupted',
            'reason': f'PDF 文件损坏或无法解析: {type(exc).__name__}',
            'page_count': 0,
            'pages': [],
            'text': '',
        }

    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt('')
        except Exception:
            decrypted = 0
        if not decrypted:
            return {
                'ok': False,
                'kind': 'pdf',
                'fallback': 'encrypted',
                'reason': 'PDF 已加密，无法直接提取正文，请下载原文件查看',
                'page_count': 0,
                'pages': [],
                'text': '',
            }

    pages: list[str] = []
    try:
        for page in reader.pages:
            pages.append((page.extract_text() or '').strip())
    except (FileNotDecryptedError,) as exc:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'encrypted',
            'reason': f'PDF 已加密: {type(exc).__name__}',
            'page_count': len(pages),
            'pages': pages,
            'text': '',
        }
    except (PdfStreamError, PdfReadError, ValueError, TypeError, KeyError) as exc:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'corrupted',
            'reason': f'PDF 页面流损坏: {type(exc).__name__}',
            'page_count': len(pages),
            'pages': pages,
            'text': '',
        }

    page_count = len(pages)
    full_text = '\n\n'.join(p for p in pages if p).strip()
    non_ws_count = sum(1 for ch in full_text if not ch.isspace())
    avg_chars = non_ws_count / max(1, page_count)
    garbled = _garbled_ratio(full_text)

    if page_count == 0 or avg_chars < 30:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'scanned',
            'reason': 'PDF 疑似扫描件或图片型文档（平均每页有效字符不足 30），请查看原文件',
            'page_count': page_count,
            'avg_chars_per_page': round(avg_chars, 1),
            'pages': pages,
            'text': full_text,
        }
    if garbled > 0.35:
        return {
            'ok': False,
            'kind': 'pdf',
            'fallback': 'garbled',
            'reason': 'PDF 提取文本存在较高乱码率，请查看原文件',
            'page_count': page_count,
            'garbled_ratio': round(garbled, 3),
            'pages': pages,
            'text': full_text,
        }

    return {
        'ok': True,
        'kind': 'pdf',
        'fallback': '',
        'page_count': page_count,
        'avg_chars_per_page': round(avg_chars, 1),
        'pages': pages,
        'text': full_text,
        'warnings': [],
    }


def extract_document(source, ext: str = '') -> dict:
    """Dispatch document extraction by file extension."""
    suffix = (ext or (Path(source).suffix if isinstance(source, (str, Path)) else '')).lower()
    if suffix == '.docx':
        return extract_docx(source)
    if suffix == '.pptx':
        return extract_pptx(source)
    if suffix == '.pdf':
        return extract_pdf(source)
    return {
        'ok': False,
        'kind': suffix.lstrip('.'),
        'fallback': 'unsupported_ext',
        'reason': f'暂不支持的文档格式: {suffix or "未知"}',
        'text': '',
    }


def _run_windows_ocr_subprocess(image_path: Path, lang: str = 'zh-Hans-CN') -> dict:
    """Preprocess with System.Drawing (white background + upscale, NO binarization) and run Windows.Media.Ocr."""
    ps_script = r'''
param([string]$ImgPath, [string]$LangTag)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$bmp = [System.Drawing.Bitmap]::FromFile($ImgPath)
try {
    $w = $bmp.Width
    $h = $bmp.Height
    $scale = 1
    if ($w -lt 1200 -or $h -lt 1200) {
        $scale = 2
        if (($w * $scale) -gt 4000 -or ($h * $scale) -gt 4000) { $scale = 1 }
    }
    $nw = [int]($w * $scale)
    $nh = [int]($h * $scale)
    $canvas = New-Object System.Drawing.Bitmap($nw, $nh, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
    $g = [System.Drawing.Graphics]::FromImage($canvas)
    try {
        $g.Clear([System.Drawing.Color]::White)
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g.DrawImage($bmp, 0, 0, $nw, $nh)
    } finally {
        $g.Dispose()
    }
    $tmp = [System.IO.Path]::ChangeExtension([System.IO.Path]::GetTempFileName(), ".png")
    try {
        $canvas.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png)
    } finally {
        $canvas.Dispose()
    }
} finally {
    $bmp.Dispose()
}

try {
    [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
    function Await($WinRtTask, $ResultType) {
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    try {
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $softBmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -eq $engine) {
            $langObj = New-Object Windows.Globalization.Language($LangTag)
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
        }
        if ($null -eq $engine) {
            Write-Output '{"ok":false,"reason":"no_ocr_engine","text":""}'
        } else {
            $res = Await ($engine.RecognizeAsync($softBmp)) ([Windows.Media.Ocr.OcrResult])
            $out = @{ ok = $true; text = [string]$res.Text } | ConvertTo-Json -Compress
            Write-Output $out
        }
    } finally {
        $stream.Dispose()
    }
} finally {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
}
'''
    with tempfile.TemporaryDirectory(prefix='hw_ocr_ps_') as ps_dir:
        ps_file = Path(ps_dir) / 'run_ocr.ps1'
        ps_file.write_text(ps_script, encoding='utf-8-sig')
        try:
            completed = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                 '-File', str(ps_file), '-ImgPath', str(image_path), '-LangTag', lang],
                capture_output=True, text=True, encoding='utf-8', timeout=25, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {'ok': False, 'text': '', 'reason': f'OCR 进程执行失败: {type(exc).__name__}'}

    if completed.returncode != 0:
        return {'ok': False, 'text': '', 'reason': 'Windows.Media.Ocr 不可用或执行失败'}

    raw = (completed.stdout or '').strip().splitlines()
    if not raw:
        return {'ok': False, 'text': '', 'reason': 'OCR 无输出'}
    try:
        parsed = json.loads(raw[-1])
        return {
            'ok': bool(parsed.get('ok')),
            'text': str(parsed.get('text') or '').strip(),
            'reason': str(parsed.get('reason') or ''),
        }
    except ValueError:
        return {'ok': False, 'text': '', 'reason': 'OCR 输出解析失败'}


def ocr_image_bytes(image_bytes: bytes, *, lang: str = 'zh-Hans-CN') -> dict:
    """Run offline Windows.Media.Ocr on image bytes with white-bg & upscale preprocessing."""
    if not image_bytes or len(image_bytes) < 256 or len(image_bytes) > 20 * 1024 * 1024:
        return {'ok': False, 'text': '', 'reason': '图片为空、过小或体积超限'}
    with tempfile.TemporaryDirectory(prefix='hw_ocr_') as tmpdir:
        img_path = Path(tmpdir) / 'input.png'
        img_path.write_bytes(image_bytes)
        return _run_windows_ocr_subprocess(img_path, lang=lang)


def _extract_img_srcs(html_fragment: str) -> list[str]:
    if not html_fragment:
        return []
    return re.findall(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', html_fragment, re.IGNORECASE)


def enrich_questions_ocr(questions: list[dict], asset_reader=None, *, ocr_fn=None) -> list[dict]:
    """Populate question['ocr_text'] for questions containing images without mutating text/html."""
    if not isinstance(questions, list):
        return questions
    runner = ocr_fn or ocr_image_bytes

    def _enrich_one(item: dict) -> None:
        if not isinstance(item, dict):
            return
        if not item.get('ocr_text'):
            srcs = _extract_img_srcs(item.get('html') or '')
            if srcs:
                chunks = []
                for src in srcs[:4]:
                    raw_bytes = None
                    if src.startswith('data:image/') and ';base64,' in src:
                        try:
                            raw_bytes = base64.b64decode(src.split(';base64,', 1)[1], validate=True)
                        except ValueError:
                            raw_bytes = None
                    elif callable(asset_reader):
                        raw_bytes = asset_reader(src)
                    if not raw_bytes:
                        continue
                    res = runner(raw_bytes)
                    if isinstance(res, dict) and res.get('ok') and res.get('text'):
                        chunks.append(res['text'].strip())
                if chunks:
                    # Strictly isolated in ocr_text; never touch question['text'] or question['html'].
                    item['ocr_text'] = '\n'.join(chunks)
        if isinstance(item.get('sub_questions'), list):
            for sub in item['sub_questions']:
                _enrich_one(sub)

    for question in questions:
        _enrich_one(question)
    return questions


def _safe_doc_filename(name: str, ext: str, digest: str) -> str:
    stem = Path(name or 'document').stem
    cleaned = _SAFE_NAME_RE.sub('_', stem).strip('._')[:48] or 'document'
    return f'{digest[:12]}_{cleaned}{ext}'


def cache_document(data: bytes, filename: str, *, docs_dir: Path, source_url: str = '', extract: bool = True) -> dict:
    """Validate extension/size, store document safely in docs_dir, and return /api/doc metadata."""
    ext = Path(filename or '').suffix.lower()
    if ext not in ALLOWED_DOC_EXTS:
        raise ValueError(f'不支持缓存的文档后缀: {ext or "无"}')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError('文档内容为空')
    if len(data) > MAX_DOC_CACHE_BYTES:
        raise ValueError(f'文档体积超过 {MAX_DOC_CACHE_BYTES // (1024 * 1024)} MB 上限')

    docs_root = Path(docs_dir)
    docs_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    stored_name = _safe_doc_filename(filename, ext, digest)
    target_path = (docs_root / stored_name).resolve()
    if target_path.parent != docs_root.resolve():
        raise UnsafeArchiveError('非法缓存文件路径')
    target_path.write_bytes(bytes(data))

    meta = {
        'doc_id': stored_name,
        'name': Path(filename).name or stored_name,
        'ext': ext,
        'size': len(data),
        'sha256': digest,
        'local_path': str(target_path),
        'api_url': f'/api/doc?id={quote(stored_name, safe="")}',
        'source_url': source_url,
    }
    if extract:
        try:
            meta['extracted'] = extract_document(bytes(data), ext=ext)
        except (UnsafeArchiveError, ValueError) as exc:
            meta['extracted'] = {
                'ok': False,
                'kind': ext.lstrip('.'),
                'fallback': 'extract_error',
                'reason': str(exc),
                'text': '',
            }
    return meta


def resolve_cached_doc(doc_id: str, docs_dir: Path) -> Path | None:
    """Resolve a cached doc_id strictly inside docs_dir without traversal."""
    if not doc_id or '/' in doc_id or '\\' in doc_id or '..' in doc_id or '\x00' in doc_id:
        return None
    if not re.fullmatch(r'[A-Za-z0-9._\-\u4e00-\u9fff]{1,120}', doc_id):
        return None
    root = Path(docs_dir).resolve()
    candidate = (root / doc_id).resolve()
    if candidate.parent != root or candidate.suffix.lower() not in ALLOWED_DOC_EXTS:
        return None
    return candidate if candidate.is_file() else None
