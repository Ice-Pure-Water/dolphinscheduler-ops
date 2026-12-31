import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from app.ds.pagination import collect, metadata


def page(total, *values, **meta):
    return {'data': dict(total=total, totalList=[{'id': value} for value in values], **meta)}


def test_hole_cannot_be_followed_by_an_apparently_valid_last_page():
    fetch = AsyncMock(side_effect=[page(25, 1), page(25, *range(21, 26))])
    with pytest.raises(ToolError):
        asyncio.run(collect(fetch, key='id', page_size=20))
    fetch.assert_awaited_once_with(1)
    assert metadata({'total': 25}, 1, 20, 1) == (25, False, False)
    assert metadata({'total': 25}, 1, 20, 20) == (25, False, True)


@pytest.mark.parametrize('last', [page(3, 2), page(3, '2'), page(4, 3, 4), page(3),
                                  page(3, 3, currentPage=1), page(3, 3, start=0),
                                  page(3, 3, hasMore=True), page(3, 3, complete=False)])
def test_scan_rejects_overlap_or_drift(last):
    with pytest.raises(ToolError):
        asyncio.run(collect(AsyncMock(side_effect=[page(3, 1, 2), last]), key='id', page_size=2))


def test_scan_success_empty_and_limits():
    assert asyncio.run(collect(AsyncMock(return_value=page(0)), key='id')) == []
    first = page(3, 1, 2, currentPage=1, start=0)
    second = page(3, 3, currentPage=2, start=2)
    assert len(asyncio.run(collect(AsyncMock(side_effect=[first, second]), key='id', page_size=2))) == 3
    with pytest.raises(ToolError):
        asyncio.run(collect(AsyncMock(return_value=first), key='id', page_size=2, max_pages=1))


@pytest.mark.parametrize('declared', [True, False])
def test_time_query_uses_only_declared_parameters(declared):
    import httpx
    from app.ds.client import DSSettings, DolphinSchedulerClient
    calls = []
    def handle(request):
        if request.url.path == '/v3/api-docs':
            names = ['processDefineCode', 'pageNo', 'pageSize']
            if declared:
                names.extend(['startDate', 'endDate'])
            operation = dict(operationId='queryProcessInstanceList',
                             parameters=[{'name': name, 'in': 'query'} for name in names])
            return httpx.Response(200, json={'info': {'version': '3.2.0'}, 'paths': {
                '/projects/{projectCode}/process-instances': {'get': operation}}})
        assert request.method == 'GET' and request.url.path == '/projects/12/process-instances'
        calls.append(dict(request.url.params))
        return httpx.Response(200, json=page(0))
    client = DolphinSchedulerClient(DSSettings('https://example.invalid', 'test'), httpx.MockTransport(handle))
    start, end = '2026-01-01 00:00:00', '2026-01-02 00:00:00'
    asyncio.run(client.list_workflow_instances_in_range('12', '42', 1, 50, start, end))
    expected = dict(processDefineCode='42', pageNo='1', pageSize='50')
    if declared:
        expected.update(startDate=start, endDate=end)
    assert calls == [expected]
