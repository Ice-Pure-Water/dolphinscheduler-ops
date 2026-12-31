"""Stateless page shape checks and request-local complete DS scans."""
from collections.abc import Awaitable, Callable
import re
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError


def metadata(page: dict, page_no: int, page_size: int, row_count: int) -> tuple[int | None, bool, bool]:
    if page_no < 1 or page_size < 1 or not 0 <= row_count <= page_size:
        raise ToolError('DS 分页大小或记录数异常。')
    offset = (page_no - 1) * page_size
    for key, expected in (('currentPage', page_no), ('pageSize', page_size), ('start', offset)):
        if key in page and (type(page[key]) is not int or page[key] != expected):
            raise ToolError('DS 分页位置与请求不符。')
    total = page.get('total', page.get('totalCount'))
    if total is None:
        return None, False, row_count == page_size
    if type(total) is not int or total < 0 or ('totalCount' in page and page['totalCount'] != total):
        raise ToolError('DS 分页 total 无效。')
    if row_count and offset + row_count > total:
        raise ToolError('DS 分页响应记录数超过服务端 total，已拒绝返回。')
    if offset > total or (offset == total and page_no != 1) or row_count != min(page_size, total - offset):
        # Neither advance over missing rows nor present the short page as complete.
        return total, False, False
    more = offset + row_count < total
    if ('hasMore' in page and page['hasMore'] is not more) or (not more and page.get('complete') is False):
        return total, False, False
    return total, not more, more


async def collect(fetch: Callable[[int], Awaitable[dict]], *, key: str, page_size: int = 50,
                  max_pages: int = 10, keys: tuple[str, ...] = ('totalList', 'list')) -> list[dict[str, Any]]:
    """Accept only a contiguous, non-overlapping scan. Never retry or return a partial set."""
    rows = []
    seen = set()
    expected = None
    for number in range(1, max_pages + 1):
        payload = await fetch(number)
        if not isinstance(payload, dict) or str(payload.get('code', 0)) != '0' or payload.get('success') is False:
            raise ToolError('DS 分页响应失败。')
        data = payload.get('data', payload)
        candidates = [data[k] for k in keys if k in data] if isinstance(data, dict) else []
        if len(candidates) != 1 or not isinstance(candidates[0], list):
            raise ToolError('DS 分页列表缺失或不唯一。')
        batch = candidates[0]
        total, complete, more = metadata(data, number, page_size, len(batch))
        if total is None or (expected is not None and total != expected) or not (more or complete):
            raise ToolError('DS 分页不完整或总数变化')
        expected = total
        for row in batch:
            value = str(row.get(key)) if isinstance(row, dict) else ''
            if not re.fullmatch('[1-9][0-9]{0,18}', value) or int(value) >= 2**63 or value in seen:
                raise ToolError('DS 分页标识缺失或重复')
            seen.add(value)
        rows.extend(batch)
        if complete and len(rows) == total:
            return rows
    raise ToolError('DS 分页不完整或超过扫描页数限制')
