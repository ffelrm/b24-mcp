"""База знаний портала через документированные методы landing (stdlib-only)."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlsplit

from .read_support import clamp, clipped, request, required, sanitize_file_links, warn

_PAGE_FIELDS = ['ID', 'TITLE', 'SITE_ID', 'FOLDER_ID', 'CODE']


def _scope(scope):
    if scope not in {'KNOWLEDGE', 'GROUP'}:
        raise ValueError('scope: KNOWLEDGE или GROUP')
    return scope


def _list(client, method, params, warnings):
    data = request(client, method, params, warnings)
    if not isinstance(data, list):
        warn(warnings, f'{method}: отсутствует массив result')
        return None
    return data


def _page(row, warnings):
    return {out: clipped(required(row, key, warnings, 'landing page'), 1000, warnings, key)
            for out, key in [('id', 'ID'), ('title', 'TITLE'), ('site_id', 'SITE_ID'),
                             ('folder_id', 'FOLDER_ID'), ('url', 'PUBLIC_URL')]}


def kb_bases(client, *, scope='KNOWLEDGE', limit=20, offset=0):
    warnings, limit, offset = [], clamp(limit, 1, 50), max(0, int(offset))
    rows = _list(client, 'landing.site.getList', {'scope': _scope(scope), 'params': {
        'select': ['ID', 'TITLE', 'TYPE', 'PUBLIC_URL'], 'order': {'ID': 'ASC'},
        'limit': limit + 1, 'offset': offset}}, warnings)
    items = None if rows is None else [
        {key.lower(): clipped(required(row, key, warnings, 'landing.site.getList'), 1000, warnings, key)
         for key in ('ID', 'TITLE', 'TYPE', 'PUBLIC_URL')} for row in rows[:limit] if isinstance(row, dict)]
    return {'items': items, 'count': len(items) if items is not None else None, 'limit': limit,
            'next_offset': offset + limit if rows is not None and len(rows) > limit else None, 'warnings': warnings}


def _pages(client, scope, filters, limit, offset, warnings):
    return _list(client, 'landing.landing.getList', {'scope': _scope(scope), 'params': {
        'select': _PAGE_FIELDS, 'filter': filters, 'order': {'ID': 'ASC'},
        'get_urls': True, 'limit': limit, 'offset': offset}}, warnings)


def kb_search(client, query, *, site_id=None, scope='KNOWLEDGE', limit=20, offset=0):
    """Поиск по названию страниц, не полнотекстовый поиск содержимого блоков."""
    warnings, limit, offset = [], clamp(limit, 1, 50), max(0, int(offset))
    if not str(query).strip() or len(query) > 500:
        raise ValueError('query: от 1 до 500 символов')
    filters = {'%TITLE': query}
    if site_id is not None:
        if int(site_id) <= 0:
            raise ValueError('site_id должен быть положительным')
        filters['=SITE_ID'] = int(site_id)
    rows = _pages(client, scope, filters, limit + 1, offset, warnings)
    items = None if rows is None else [_page(row, warnings) for row in rows[:limit] if isinstance(row, dict)]
    return {'items': items, 'count': len(items) if items is not None else None, 'limit': limit,
            'next_offset': offset + limit if rows is not None and len(rows) > limit else None, 'warnings': warnings}


class _Markdown(HTMLParser):
    """Читаем текст и базовую семантику; скрипты, CSS, iframe не исполняются."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'iframe', 'object'}:
            self.skip += 1
        if self.skip:
            return
        attrs = dict(attrs)
        if tag in {'p', 'div', 'section', 'article', 'blockquote', 'tr'}:
            self.parts.append('\n\n')
        elif re.fullmatch('h[1-6]', tag):
            self.parts.append('\n\n' + '#' * int(tag[1]) + ' ')
        elif tag == 'br':
            self.parts.append('\n')
        elif tag == 'li':
            self.parts.append('\n- ')
        elif tag in {'strong', 'b'}:
            self.parts.append('**')
        elif tag in {'em', 'i'}:
            self.parts.append('*')
        elif tag == 'code':
            self.parts.append('`')
        elif tag == 'a':
            href = attrs.get('href') or ''
            try:
                safe = bool(href) and urlsplit(href).scheme.lower() in {'', 'http', 'https', 'mailto'}
            except ValueError:
                safe = False
            self.links.append(href if safe else '')
            self.parts.append('[' if safe else '')
        elif tag == 'img' and attrs.get('alt'):
            self.parts.append(attrs['alt'])

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'iframe', 'object'} and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag in {'strong', 'b'}:
            self.parts.append('**')
        elif tag in {'em', 'i'}:
            self.parts.append('*')
        elif tag == 'code':
            self.parts.append('`')
        elif tag == 'a' and self.links:
            href = self.links.pop()
            if href:
                self.parts.append('](' + href.replace(')', '%29') + ')')
        elif tag in {'p', 'div', 'section', 'article', 'li'} or re.fullmatch('h[1-6]', tag):
            self.parts.append('\n\n')

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self):
        return re.sub(r'\n{3,}', '\n\n', ''.join(self.parts)).strip()


def _article_page(client, article, scope, warnings):
    value = str(article)
    if value.isdigit() and int(value) > 0:
        rows = _pages(client, scope, {'=ID': int(value)}, 2, 0, warnings)
    else:
        parsed = urlsplit(value)
        if parsed.scheme not in {'http', 'https'} or not parsed.netloc or parsed.username:
            raise ValueError('article: положительный id или http(s) ссылка на статью')
        # Не ходим по ссылке. В том числе не делаем HTTP к домену из аргумента.
        ids = parse_qs(parsed.query).get('landingId') or parse_qs(parsed.query).get('lid')
        match = re.search(r'/view/(\d+)/?$', parsed.path)
        if ids and ids[0].isdigit() or match:
            portal_url = getattr(client, '_webhook', None)
            portal_host = urlsplit(portal_url).hostname if isinstance(portal_url, str) else None
            if not portal_host or parsed.hostname != portal_host:
                raise ValueError('Домен ссылки не подтверждён подключённым порталом; используйте id из kb_search')
            lid = int(ids[0]) if ids and ids[0].isdigit() else int(match.group(1))
            rows = _pages(client, scope, {'=ID': lid}, 2, 0, warnings)
        else:
            code = unquote(parsed.path.rstrip('/').rsplit('/', 1)[-1])
            if not code:
                raise ValueError('Ссылка не содержит кода статьи; используйте id из kb_search')
            rows = _pages(client, scope, {'=CODE': code}, 51, 0, warnings)
            if rows is not None:
                if len(rows) > 50:
                    raise ValueError('Слишком много совпадений кода; используйте id из kb_search')
                matched, unverifiable = [], False
                for candidate in rows:
                    public_url = required(candidate, 'PUBLIC_URL', warnings, 'landing page') if isinstance(candidate, dict) else None
                    if not isinstance(public_url, str) or not public_url:
                        warn(warnings, 'landing page: отсутствует PUBLIC_URL; используйте id из kb_search')
                        unverifiable = True
                        continue
                    try:
                        if _url_key(public_url) == _url_key(value):
                            matched.append(candidate)
                    except ValueError:
                        warn(warnings, 'landing page: некорректный PUBLIC_URL; используйте id из kb_search')
                        unverifiable = True
                if not matched and unverifiable:
                    return None
                rows = matched
    if rows is None:
        return None
    if len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError('Статья не найдена или неоднозначна; проверьте доступ и id через kb_search')
    return rows[0]


def _url_key(value):
    parsed = urlsplit(value)
    return parsed.netloc.lower(), unquote(parsed.path).rstrip('/')


def kb_article(client, article, *, scope='KNOWLEDGE', offset=0, max_chars=8000):
    warnings, offset, max_chars = [], max(0, int(offset)), clamp(max_chars, 1, 20000)
    row = _article_page(client, article, scope, warnings)
    info = _page(row, warnings) if row is not None else {k: None for k in ('id', 'title', 'site_id', 'folder_id', 'url')}
    text = None
    if info['id'] is not None:
        blocks = _list(client, 'landing.block.getList', {'scope': _scope(scope), 'lid': info['id'],
                        'params': {'get_content': True}}, warnings)
        if blocks is not None:
            parts, budget, has_content = [], 1000000, not blocks
            for block in blocks[:200]:
                if not isinstance(block, dict):
                    warn(warnings, 'landing.block.getList: некорректный блок')
                    continue
                if block.get('active') in (False, 'N', 0):
                    continue
                content = required(block, 'content', warnings, 'landing block')
                if isinstance(content, str):
                    has_content = True
                    bounded = clipped(content, min(budget, 200000), warnings, 'landing block HTML')
                    budget -= len(bounded)
                    parser = _Markdown()
                    parser.feed(bounded)
                    parser.close()
                    parts.append(parser.text())
                    if not budget:
                        warn(warnings, 'Статья обрезана: предел 1000000 символов HTML')
                        break
            if len(blocks) > 200:
                warn(warnings, 'Статья обрезана до 200 блоков; REST не поддерживает пагинацию блоков')
            if has_content:
                text = '\n\n'.join(parts)
    # Очищаем целиком: следующая страница может начинаться внутри URL.
    text = sanitize_file_links(text)
    return {**info, 'text': text[offset:offset + max_chars] if text is not None else None,
            'offset': offset, 'max_chars': max_chars,
            'next_offset': offset + max_chars if text is not None and len(text) > offset + max_chars else None,
            'warnings': warnings}


def _folders(client, site_id, scope, warnings):
    """Не более 10 страниц / 500 папок; сохраняем next из REST-конверта."""
    folders, start = [], 0
    for _ in range(10):
        payload = request(client, 'landing.site.getFolders', {
            'scope': _scope(scope), 'siteId': int(site_id), 'start': start}, warnings, page=True)
        rows = payload.get('result') if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            warn(warnings, 'landing.site.getFolders: отсутствует массив result; дерево неполное')
            return folders or None, True
        remaining = 500 - len(folders)
        folders.extend(rows[:remaining])
        nxt = payload.get('next')
        if len(rows) > remaining:
            break
        if nxt is None:
            return folders, False
        if type(nxt) is not int or nxt <= start:
            warn(warnings, 'landing.site.getFolders: некорректный next; дерево неполное')
            return folders, True
        if len(folders) >= 500:
            break
        start = nxt
    warn(warnings, 'landing.site.getFolders: предел 10 страниц / 500 папок; дерево неполное')
    return folders, True


def kb_tree(client, site_id, *, scope='KNOWLEDGE', depth=3, max_nodes=50):
    """Папки и страницы: реальные PARENT_ID/FOLDER_ID, без выдуманной иерархии."""
    warnings, depth, max_nodes = [], clamp(depth, 1, 6), clamp(max_nodes, 1, 100)
    if int(site_id) <= 0:
        raise ValueError('site_id должен быть положительным')
    folders, truncated = _folders(client, site_id, scope, warnings)
    if folders is None:
        return {'items': None, 'warnings': warnings, 'truncated': True}
    # По одному ограниченному запросу страниц на посещённый раздел. На уровне
    # всей базы limit потерял бы страницы вложенных папок за пределом выборки.
    queue, seen, nodes = [(None, 1)], set(), []
    known_folders = []
    for folder in folders:
        if not isinstance(folder, dict):
            warn(warnings, 'landing.site.getFolders: некорректная папка')
            truncated = True
        elif 'PARENT_ID' not in folder:
            required(folder, 'PARENT_ID', warnings, 'folder')
            truncated = True
            if len(nodes) < max_nodes:
                nodes.append({'kind': 'folder', 'id': required(folder, 'ID', warnings, 'folder'),
                              'parent_id': None, 'depth': None,
                              'title': clipped(required(folder, 'TITLE', warnings, 'folder'), 1000, warnings, 'TITLE')})
        else:
            known_folders.append(folder)
    while queue and len(nodes) < max_nodes:
        parent, level = queue.pop(0)
        key = str(parent or '0')
        if key in seen:
            warn(warnings, 'Циклическая ссылка папок: обход остановлен')
            truncated = True
            continue
        seen.add(key)
        children = [f for f in known_folders if str(f.get('PARENT_ID') or '0') == key]
        for folder in children:
            if len(nodes) >= max_nodes:
                truncated = True
                break
            fid = required(folder, 'ID', warnings, 'folder')
            nodes.append({'kind': 'folder', 'id': fid, 'parent_id': parent, 'depth': level,
                          'title': clipped(required(folder, 'TITLE', warnings, 'folder'), 1000, warnings, 'TITLE')})
            if fid is not None:
                if level < depth:
                    queue.append((fid, level + 1))
                else:
                    truncated = True
        remaining = max_nodes - len(nodes)
        if remaining <= 0:
            truncated = True
            break
        pages = _pages(client, scope, {'=SITE_ID': int(site_id), '=FOLDER_ID': int(parent or 0)}, remaining + 1, 0, warnings)
        if pages is None:
            truncated = True
            continue
        # Сервер применяет фильтр; защитно не приклеиваем чужие страницы к корню.
        pages = [p for p in pages if isinstance(p, dict) and str(p.get('FOLDER_ID') or '0') == key]
        if len(pages) > remaining:
            truncated = True
        for page in pages[:remaining]:
            nodes.append({**_page(page, warnings), 'kind': 'page', 'parent_id': parent, 'depth': level})
    if queue:
        truncated = True
    return {'items': nodes, 'count': len(nodes), 'depth': depth, 'max_nodes': max_nodes,
            'truncated': truncated, 'warnings': warnings}
