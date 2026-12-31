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

import asyncio
import json
import os
import uuid
from contextlib import aclosing
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from hugegraph_llm.api.chat_completion_adapter import rag_stream_generator
from hugegraph_llm.api.exceptions.rag_exceptions import generate_response
from hugegraph_llm.api.models.rag_requests import (
    GraphConfigRequest,
    GraphRAGRequest,
    GremlinGenerateRequest,
    LLMConfigRequest,
    RAGRequest,
    RerankerConfigRequest,
)
from hugegraph_llm.api.models.rag_response import RAGResponse
from hugegraph_llm.config import huge_settings, prompt
from hugegraph_llm.flows import FlowName
from hugegraph_llm.flows.scheduler import SchedulerSingleton
from hugegraph_llm.middleware.middleware import get_trace_id
from hugegraph_llm.utils.graph_index_utils import get_vertex_details
from hugegraph_llm.utils.log import log

_GRAPH_CONFIG_FIELD_MAP = {
    "url": "graph_url",
    "graph": "graph_name",
    "user": "graph_user",
    "pwd": "graph_pwd",
    "gs": "graph_space",
}


def _request_graph_connection(req):
    client_config = getattr(req, "client_config", None)
    values = {
        "url": huge_settings.graph_url,
        "graph": huge_settings.graph_name,
        "user": huge_settings.graph_user,
        "pwd": huge_settings.graph_pwd,
        "graphspace": huge_settings.graph_space,
    }
    if client_config is None:
        return values
    if "url" in client_config.model_fields_set:
        if _normalize_graph_url(client_config.url) != _normalize_graph_url(values["url"]):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request graph URL must match the configured HugeGraph URL.",
            )
    configured_targets = {
        "graph": values["graph"],
        "gs": values["graphspace"],
    }
    for request_field, configured_value in configured_targets.items():
        if (
            request_field in client_config.model_fields_set
            and getattr(client_config, request_field) != configured_value
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Request {request_field} must match the configured HugeGraph target.",
            )
    configured_credentials = {
        "user": values["user"],
        "pwd": values["pwd"],
    }
    for request_field, configured_value in configured_credentials.items():
        if (
            request_field in client_config.model_fields_set
            and getattr(client_config, request_field) != configured_value
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Request {request_field} must match the configured HugeGraph credentials.",
            )
    for request_field in _GRAPH_CONFIG_FIELD_MAP:
        if request_field == "url":
            continue
        if request_field in client_config.model_fields_set:
            connection_field = "graphspace" if request_field == "gs" else request_field
            values[connection_field] = getattr(client_config, request_field)
    return values


def _normalize_graph_url(url: str) -> str:
    raw_url = str(url).strip()
    if "://" not in raw_url:
        raw_url = f"http://{raw_url}"
    try:
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("not an absolute HTTP(S) URL")
        port = parsed.port
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            raise ValueError("missing hostname")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Graph URL must be a valid absolute HTTP(S) URL.",
        ) from exc
    authority = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if port is not None and port != default_port:
        authority += f":{port}"
    return f"{parsed.scheme.lower()}://{authority}{parsed.path.rstrip('/')}"


def _async_routes_enabled() -> bool:
    """Phase 3 P3-T5: feature flag.

    Defaults to enabled. Set ``HUGEGRAPH_LLM_ASYNC_ROUTES_ENABLED=0/false/no``
    to fall back to the legacy synchronous route handlers (pre-Phase-3 behavior)
    as a one-shot rollback switch. The streaming ``/rag/stream`` route is always
    async — only ``/rag``, ``/rag/graph``, ``/text2gremlin`` honor this flag.
    """
    raw = os.getenv("HUGEGRAPH_LLM_ASYNC_ROUTES_ENABLED")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


# pylint: disable=too-many-statements
def rag_http_api(
    router: APIRouter,
    rag_answer_func,
    graph_rag_recall_func,
    apply_graph_conf,
    apply_llm_conf,
    apply_embedding_conf,
    apply_reranker_conf,
    gremlin_generate_selective_func,
):
    def _select_flow_key(req: RAGRequest):
        """根据请求标志位选 flow_key；若一个都没勾返回 None（路由层据此返回 400）。"""
        if req.graph_vector_answer or (req.graph_only and req.vector_only):
            return FlowName.RAG_GRAPH_VECTOR
        if req.vector_only:
            return FlowName.RAG_VECTOR_ONLY
        if req.graph_only:
            return FlowName.RAG_GRAPH_ONLY
        if req.raw_answer:
            return FlowName.RAG_RAW
        return None

    async def _rag_delta_stream(req: RAGRequest, flow_key):
        """直接 yield ``(answer_type, token_delta)`` 元组；调用方需先在路由函数里
        校验 query 与 flow_key（错误必须在 StreamingResponse 启动前抛 HTTPException，
        否则首字节后只能下发 ``event: error`` SSE 事件，HTTP status 已锁死 200）。

        注意：必须把 RAGRequest 中的检索调参（``max_graph_items`` /
        ``topk_return_results`` / ``vector_dis_threshold`` / ``topk_per_keyword``）
        透传给 scheduler，否则 ``/rag`` 与 ``/rag/stream`` 在同一请求体上会出现
        召回 / 排序语义不一致（详见 review）。
        """
        graph_search = req.graph_only or req.graph_vector_answer
        vector_search = req.vector_only or req.graph_vector_answer
        scheduler = SchedulerSingleton.get_instance()
        stream = scheduler.schedule_stream_flow(
            flow_key,
            query=req.query,
            vector_search=vector_search,
            graph_search=graph_search,
            raw_answer=req.raw_answer,
            vector_only_answer=req.vector_only,
            graph_only_answer=req.graph_only,
            graph_vector_answer=req.graph_vector_answer,
            graph_ratio=req.graph_ratio,
            rerank_method=req.rerank_method,
            near_neighbor_first=req.near_neighbor_first,
            custom_related_information=req.custom_priority_info,
            answer_prompt=req.answer_prompt or prompt.answer_prompt,
            keywords_extract_prompt=req.keywords_extract_prompt or prompt.keywords_extract_prompt,
            gremlin_tmpl_num=req.gremlin_tmpl_num,
            gremlin_prompt=req.gremlin_prompt or prompt.gremlin_generate_prompt,
            # 检索调参，必须与同步 /rag 路径保持一致。
            max_graph_items=req.max_graph_items,
            topk_return_results=req.topk_return_results,
            vector_dis_threshold=req.vector_dis_threshold,
            topk_per_keyword=req.topk_per_keyword,
        )
        async with aclosing(stream):
            async for item in stream:
                # operator 源头 yield (answer_type, token_delta)；post_deal_stream 透传，
                # 这里直接转发给 SSE adapter。
                if isinstance(item, tuple) and len(item) == 2:
                    yield item
                elif isinstance(item, dict):
                    # 控制 / 元数据通道：error / warning / metadata 等非 token 状态
                    # 直接透传给 adapter（``rag_stream_generator``）解释。post_deal_stream
                    # 在 stream_generator 缺失时 yield {"error": ...} 也走这条路径。
                    yield item
                else:
                    # 兼容兜底：忽略其他形态
                    log.warning("ignored unexpected stream item type=%s", type(item).__name__)

    @router.post("/rag/stream", status_code=status.HTTP_200_OK)
    async def rag_answer_stream_api(req: RAGRequest, request: Request):
        """SSE 流式 RAG 接口（OpenAI ChatCompletionChunk 协议，详见 design.md §1.1）。

        - 响应类型 ``text/event-stream``
        - 客户端断开后通过 ``request.is_disconnected()`` best-effort 取消
        - 错误以 ``event: error`` 行下发，附 trace_id；不返回 5xx
        - 流尾发 ``data: [DONE]\\n\\n``
        """
        if not req.query or not str(req.query).strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Query must not be empty.",
            )
        flow_key = _select_flow_key(req)
        if flow_key is None:
            # 必须在 StreamingResponse 启动前返回 400，否则首字节后只能发 SSE error。
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one of raw_answer / vector_only / graph_only / graph_vector_answer must be true.",
            )

        # Phase 3 P3-T3: prefer trace_id from middleware ContextVar so it matches
        # the X-Trace-Id stamped by UseTimeMiddleware on this same request; fall
        # back to a fresh uuid when the middleware isn't installed (e.g. tests
        # mounting only the router).
        trace_id = get_trace_id() or uuid.uuid4().hex
        delta_stream = _rag_delta_stream(req, flow_key)

        async def event_generator():
            try:
                async with aclosing(
                    rag_stream_generator(
                        delta_stream,
                        trace_id=trace_id,
                        is_disconnected=request.is_disconnected,
                    )
                ) as stream:
                    async for line in stream:
                        yield line
            except asyncio.CancelledError:
                log.info("client cancelled streaming, trace_id=%s", trace_id)
                raise

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "X-Trace-Id": trace_id,
            },
        )

    def _build_rag_answer_response(req: RAGRequest, result):
        # TODO: we need more info in the response for users to understand the query logic
        return {
            "query": req.query,
            **{
                key: value
                for key, value in zip(
                    ["raw_answer", "vector_only", "graph_only", "graph_vector_answer"],
                    result,
                )
                if getattr(req, key)
            },
        }

    def _validate_rag_request(req: RAGRequest):
        # Basic parameter validation: empty query => 400
        if not req.query or not str(req.query).strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Query must not be empty.",
            )

    def _invoke_rag_answer(req: RAGRequest):
        return rag_answer_func(
            text=req.query,
            raw_answer=req.raw_answer,
            vector_only_answer=req.vector_only,
            graph_only_answer=req.graph_only,
            graph_vector_answer=req.graph_vector_answer,
            graph_ratio=req.graph_ratio,
            rerank_method=req.rerank_method,
            near_neighbor_first=req.near_neighbor_first,
            gremlin_tmpl_num=req.gremlin_tmpl_num,
            max_graph_items=req.max_graph_items,
            topk_return_results=req.topk_return_results,
            vector_dis_threshold=req.vector_dis_threshold,
            topk_per_keyword=req.topk_per_keyword,
            # Keep prompt params in the end
            custom_related_information=req.custom_priority_info,
            answer_prompt=req.answer_prompt or prompt.answer_prompt,
            keywords_extract_prompt=req.keywords_extract_prompt or prompt.keywords_extract_prompt,
            gremlin_prompt=req.gremlin_prompt or prompt.gremlin_generate_prompt,
        )

    if _async_routes_enabled():

        @router.post("/rag", status_code=status.HTTP_200_OK)
        async def rag_answer_api(req: RAGRequest):
            """Phase 3 P3-T1: async route. ``rag_answer_func`` is the legacy
            sync entrypoint (``demo.rag_demo.rag_block.rag_answer``) which calls
            ``Scheduler.schedule_flow`` → ``pipeline.run()``; we boundary it with
            ``asyncio.to_thread`` so the event loop is not held by a single request
            (consistent with P1-T0 spike's option-b for streaming).
            """
            _validate_rag_request(req)
            result = await asyncio.to_thread(_invoke_rag_answer, req)
            return _build_rag_answer_response(req, result)

    else:

        @router.post("/rag", status_code=status.HTTP_200_OK)
        def rag_answer_api(req: RAGRequest):
            _validate_rag_request(req)
            result = _invoke_rag_answer(req)
            return _build_rag_answer_response(req, result)

    def _validate_graph_rag_request(req: GraphRAGRequest):
        if not req.query or not str(req.query).strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Query must not be empty.",
            )

    def _invoke_graph_rag_recall(req: GraphRAGRequest):
        return graph_rag_recall_func(
            query=req.query,
            max_graph_items=req.max_graph_items,
            topk_return_results=req.topk_return_results,
            vector_dis_threshold=req.vector_dis_threshold,
            topk_per_keyword=req.topk_per_keyword,
            gremlin_tmpl_num=req.gremlin_tmpl_num,
            rerank_method=req.rerank_method,
            near_neighbor_first=req.near_neighbor_first,
            custom_related_information=req.custom_priority_info,
            gremlin_prompt=req.gremlin_prompt or prompt.gremlin_generate_prompt,
            get_vertex_only=req.get_vertex_only,
        )

    def _build_graph_rag_response(req: GraphRAGRequest, result):
        if req.get_vertex_only:
            vertex_details = get_vertex_details(result["match_vids"], result)
            if vertex_details:
                result["match_vids"] = vertex_details

        if isinstance(result, dict):
            params = [
                "query",
                "keywords",
                "match_vids",
                "graph_result_flag",
                "gremlin",
                "graph_result",
                "vertex_degree_list",
            ]
            user_result = {key: result[key] for key in params if key in result}
            return {"graph_recall": user_result}
        return {"graph_recall": json.dumps(result)}

    if _async_routes_enabled():

        @router.post("/rag/graph", status_code=status.HTTP_200_OK)
        async def graph_rag_recall_api(req: GraphRAGRequest):
            """Phase 3 P3-T1: async route. Underlying ``graph_rag_recall_func`` is
            the sync Gradio entrypoint that drives ``Scheduler.schedule_flow``;
            we boundary it with ``asyncio.to_thread`` to keep the event loop free.
            """
            try:
                _validate_graph_rag_request(req)
                result = await asyncio.to_thread(_invoke_graph_rag_recall, req)
                return _build_graph_rag_response(req, result)
            except HTTPException:
                raise
            except TypeError as e:
                log.error("TypeError in graph_rag_recall_api: %s", e)
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
            except Exception as e:
                log.error("Unexpected error occurred: %s", e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="An unexpected error occurred.",
                ) from e

    else:

        @router.post("/rag/graph", status_code=status.HTTP_200_OK)
        def graph_rag_recall_api(req: GraphRAGRequest):
            try:
                _validate_graph_rag_request(req)
                result = _invoke_graph_rag_recall(req)
                return _build_graph_rag_response(req, result)
            except HTTPException:
                raise
            except TypeError as e:
                log.error("TypeError in graph_rag_recall_api: %s", e)
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
            except Exception as e:
                log.error("Unexpected error occurred: %s", e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="An unexpected error occurred.",
                ) from e

    # Config routes are pure metadata writes (no pipeline, no IO besides a single
    # PyHugeClient health-check). They stay ``def`` regardless of the feature flag
    # — FastAPI executes them on its threadpool, no event-loop blocking risk.
    @router.post("/config/graph", status_code=status.HTTP_201_CREATED)
    def graph_config_api(req: GraphConfigRequest):
        # Accept status code
        res = apply_graph_conf(req.url, req.graph, req.user, req.pwd, req.gs, origin_call="http")
        return generate_response(RAGResponse(status_code=res, message="Missing Value"))

    def save_model(callback, *args, **kwargs):
        try:
            res = callback(*args, origin_call="http", **kwargs)
        except (ValueError, TypeError):
            raise HTTPException(
                400, detail="Invalid configuration. Check the fields and destination/key pairing."
            ) from None
        except OSError:
            raise HTTPException(503, detail="Configuration could not be saved. Check storage permissions.") from None
        if not 200 <= res < 300:
            raise HTTPException(400, detail="Configuration was not saved.")
        return {"message": "Configuration saved."}

    @router.post("/config/llm", status_code=status.HTTP_201_CREATED)
    def llm_config_api(req: LLMConfigRequest):
        key, base = (req.host, req.port) if req.llm_type == "ollama/local" else (req.api_key, req.api_base)
        return save_model(
            apply_llm_conf,
            req.role,
            key,
            base,
            req.language_model,
            req.max_tokens,
            clear_api_key=req.clear_api_key,
            provider=req.llm_type,
        )

    @router.post("/config/embedding", status_code=status.HTTP_201_CREATED)
    def embedding_config_api(req: LLMConfigRequest):
        key, base = (req.host, req.port) if req.llm_type == "ollama/local" else (req.api_key, req.api_base)
        return save_model(
            apply_embedding_conf, key, base, req.language_model, clear_api_key=req.clear_api_key, provider=req.llm_type
        )

    @router.post("/config/rerank", status_code=status.HTTP_201_CREATED)
    def rerank_config_api(req: RerankerConfigRequest):
        return save_model(
            apply_reranker_conf,
            req.api_key,
            req.reranker_model,
            req.cohere_base_url,
            clear_api_key=req.clear_api_key,
            provider=req.reranker_type,
        )

    @router.post("/config/model/{role}/test")
    def test_model_config_api(role: Literal["chat", "extract", "text2gql", "embedding", "reranker"]):
        from hugegraph_llm.demo.rag_demo.configs_block import test_saved_model

        try:
            test_saved_model(role)
        except Exception as exc:
            raise HTTPException(
                502, detail=f"Connection test failed ({type(exc).__name__}). Saved configuration is unchanged."
            ) from None
        return {"message": "Connection test successful."}

    @router.post("/config/llm/{role}/use-chat")
    def inherit_chat_api(role: Literal["extract", "text2gql"]):
        from hugegraph_llm.demo.rag_demo.configs_block import use_chat_connection

        return save_model(use_chat_connection, role, True)

    def _invoke_text2gremlin(req: GremlinGenerateRequest):
        output_types_str_list = None
        if req.output_types:
            output_types_str_list = [ot.value for ot in req.output_types]
        graph_connection = _request_graph_connection(req)
        return gremlin_generate_selective_func(
            inp=req.query,
            example_num=req.example_num,
            schema_input=graph_connection["graph"],
            gremlin_prompt_input=req.gremlin_prompt or prompt.gremlin_generate_prompt,
            requested_outputs=output_types_str_list,
            graph_client_config=graph_connection,
        )

    if _async_routes_enabled():

        @router.post("/text2gremlin", status_code=status.HTTP_200_OK)
        async def text2gremlin_api(req: GremlinGenerateRequest):
            """Phase 3 P3-T1: async route. ``gremlin_generate_selective_func``
            drives a sync ``schedule_flow`` → ``pipeline.run()``; boundary it via
            ``asyncio.to_thread`` so the event loop is never held by a single
            text2gremlin request.
            """
            try:
                if not req.query or not str(req.query).strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Query must not be empty.",
                    )
                return await asyncio.to_thread(_invoke_text2gremlin, req)
            except HTTPException as e:
                raise e
            except Exception as e:
                log.error("Error in text2gremlin_api: %s", e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="An unexpected error occurred during Gremlin generation.",
                ) from e

    else:

        @router.post("/text2gremlin", status_code=status.HTTP_200_OK)
        def text2gremlin_api(req: GremlinGenerateRequest):
            try:
                if not req.query or not str(req.query).strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Query must not be empty.",
                    )
                return _invoke_text2gremlin(req)
            except HTTPException as e:
                raise e
            except Exception as e:
                log.error("Error in text2gremlin_api: %s", e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="An unexpected error occurred during Gremlin generation.",
                ) from e
