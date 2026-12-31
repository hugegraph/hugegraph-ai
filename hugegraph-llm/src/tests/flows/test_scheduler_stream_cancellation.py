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

"""Cancellation must not return a running pipeline to the pool."""

import asyncio
import threading

import pytest

from hugegraph_llm.flows.scheduler import Scheduler


class _FakeStatus:
    def isErr(self):
        return False

    def getInfo(self):
        return ""


class _FakePipeline:
    def __init__(self):
        self.started = threading.Event()
        self.finish = threading.Event()
        self.completed = threading.Event()

    def init(self):
        return _FakeStatus()

    def run(self):
        self.started.set()
        try:
            if not self.finish.wait(timeout=3):
                raise TimeoutError("test did not release the pipeline")
            return _FakeStatus()
        finally:
            self.completed.set()

    def getGParamWithNoEmpty(self, _name):
        class _Stub:
            stream = False

        return _Stub()


class _FakeFlow:
    def __init__(self, pipeline):
        self.pipeline = pipeline

    def build_flow(self, **_kwargs):
        return self.pipeline


class _CountingManager:
    def __init__(self):
        self.added_pipelines = []
        self.release_count = 0

    def fetch(self):
        return None

    def add(self, pipeline):
        # A cancelled await does not stop the thread running pipeline.run().
        assert pipeline.completed.is_set()
        self.added_pipelines.append(pipeline)

    def release(self, _pipeline):
        self.release_count += 1


@pytest.mark.asyncio
async def test_cold_path_cancellation_returns_pipeline_after_worker_finishes():
    pipeline = _FakePipeline()
    manager = _CountingManager()
    scheduler = Scheduler.__new__(Scheduler)
    scheduler.pipeline_pool = {"test_flow": {"manager": manager, "flow": _FakeFlow(pipeline)}}
    stream = scheduler.schedule_stream_flow("test_flow")
    task = asyncio.create_task(anext(stream))

    try:
        assert await asyncio.to_thread(pipeline.started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not pipeline.completed.is_set()
        assert not task.done()
        assert manager.added_pipelines == []

        pipeline.finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)

        assert pipeline.completed.is_set()
        assert manager.added_pipelines == [pipeline]
        assert manager.release_count == 0
    finally:
        pipeline.finish.set()
        await stream.aclose()
