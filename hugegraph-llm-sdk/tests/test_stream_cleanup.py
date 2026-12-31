# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Provider stream cleanup must finish before cancellation is propagated."""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


class _ControlledStream:
    def __init__(self):
        self.count = 0
        self.close_count = 0
        self.waiting = asyncio.Event()
        self.closing = asyncio.Event()
        self.close_gate = asyncio.Event()
        self.closed = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.count == 0:
            self.count += 1
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content="first"))]
            )
        self.waiting.set()
        await asyncio.Event().wait()

    async def _finish(self):
        self.close_count += 1
        self.closing.set()
        await self.close_gate.wait()
        self.closed.set()


class _OpenAIStream(_ControlledStream):
    async def close(self):
        await self._finish()


class _LiteLLMStream(_ControlledStream):
    async def aclose(self):
        await self._finish()


@pytest.mark.parametrize("provider", ["openai", "litellm"])
@pytest.mark.parametrize("cancel_pending", [False, True])
def test_provider_stream_closes_before_cancellation_is_propagated(provider, cancel_pending):
    if provider == "openai":
        pytest.importorskip("openai")
        pytest.importorskip("tiktoken")
        from hugegraph_llm_sdk.providers.openai import OpenAIClient
    else:
        pytest.importorskip("litellm")
        pytest.importorskip("tiktoken")
        from hugegraph_llm_sdk.providers.litellm import LiteLLMClient

    async def run():
        stream = _OpenAIStream() if provider == "openai" else _LiteLLMStream()
        shared_client = MagicMock()
        if provider == "openai":
            shared_client.chat.completions.create = AsyncMock(return_value=stream)
            client = OpenAIClient(client=MagicMock(), async_client=shared_client)
        else:
            client = LiteLLMClient()
            client._acompletion = AsyncMock(return_value=stream)
        tokens = client.agenerate_streaming(prompt="test")
        assert await anext(tokens) == "first"
        if cancel_pending:
            task = asyncio.create_task(anext(tokens))
            await asyncio.wait_for(stream.waiting.wait(), timeout=2)
            task.cancel()
        else:
            task = asyncio.create_task(tokens.aclose())
        try:
            await asyncio.wait_for(stream.closing.wait(), timeout=2)
            task.cancel()  # A later cancellation must not interrupt close().
            await asyncio.sleep(0)
            assert not stream.closed.is_set()
            assert not task.done()
            stream.close_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            assert stream.closed.is_set()
            assert stream.close_count == 1
            if provider == "openai":
                shared_client.close.assert_not_called()
        finally:
            stream.close_gate.set()
            if not task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2)

    asyncio.run(run())


def test_openai_real_asyncstream_closes_response_on_early_exit():
    httpx = pytest.importorskip("httpx")
    openai = pytest.importorskip("openai")
    pytest.importorskip("tiktoken")
    from hugegraph_llm_sdk.providers.openai import OpenAIClient

    class ResponseBytes(httpx.AsyncByteStream):
        def __init__(self):
            self.closed = False

        async def __aiter__(self):
            yield (
                b'data: {"id":"test","object":"chat.completion.chunk",'
                b'"created":1,"model":"test","choices":[{"index":0,'
                b'"delta":{"content":"first"},"finish_reason":null}]}\n\n'
            )
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed = True

    async def run():
        response_stream = ResponseBytes()
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=response_stream)
        )
        http_client = httpx.AsyncClient(transport=transport)
        shared = openai.AsyncOpenAI(api_key="test", http_client=http_client, max_retries=0)
        client = OpenAIClient(client=MagicMock(), async_client=shared)
        try:
            stream = client.agenerate_streaming(prompt="test")
            assert await anext(stream) == "first"
            assert not response_stream.closed
            await stream.aclose()
            assert response_stream.closed
            assert not http_client.is_closed
        finally:
            await shared.close()

    asyncio.run(run())
