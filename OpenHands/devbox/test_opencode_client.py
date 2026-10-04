"""SSE inactivity measures stream reads, not the consumer's own work."""

import asyncio
import unittest

from fleet.opencode_client import OpenCodeClient


class _PausedResponse:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def raise_for_status(self):
        return None

    async def aiter_text(self):
        yield 'data: {"type":"server.connected"}\n\n'
        await asyncio.Event().wait()


class _PausedHttp:
    def stream(self, *_args, **_kwargs):
        return _PausedResponse()


class _NoHeadersResponse(_PausedResponse):
    async def __aenter__(self):
        await asyncio.Event().wait()


class _NoHeadersHttp:
    def stream(self, *_args, **_kwargs):
        return _NoHeadersResponse()


class OpenCodeClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_headers_have_inactivity_bound(self):
        client = OpenCodeClient("http://127.0.0.1:4096", username="u", password="p")
        await client.aclose()
        client.http = _NoHeadersHttp()
        with self.assertRaises(TimeoutError):
            await anext(client.events(inactivity_timeout=0.05))

    async def test_consumer_work_is_not_cancelled_by_sse_inactivity(self):
        client = OpenCodeClient("http://127.0.0.1:4096", username="u", password="p")
        await client.aclose()
        client.http = _PausedHttp()
        stream = client.events(inactivity_timeout=0.05)
        self.assertEqual((await anext(stream))["type"], "server.connected")
        await asyncio.sleep(0.08)
        with self.assertRaises(TimeoutError):
            await anext(stream)
        await stream.aclose()


if __name__ == "__main__":
    unittest.main()
