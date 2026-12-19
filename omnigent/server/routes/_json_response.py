"""
Serialize a Pydantic model straight to a JSON response body.

FastAPI routes with ``response_model=None`` pass their return value through
``jsonable_encoder``, which walks every nested dict and list in Python. For
large read payloads (session snapshots, item pages) that walk dominated the
event loop. Pydantic's serializer produces the same compact JSON in Rust.
"""

from __future__ import annotations

from pydantic import BaseModel
from starlette.responses import Response


def json_model_response(model: BaseModel, *, sub_response: Response | None = None) -> Response:
    """
    Build a 200 JSON response from a Pydantic model.

    Equivalent to returning ``model`` from a ``response_model=None`` route,
    which FastAPI serializes with ``jsonable_encoder`` and ``JSONResponse``:
    the body is compact ``by_alias`` JSON and the media type is
    ``application/json``.

    :param model: Model to serialize, e.g. a ``PaginatedList`` or ``SessionResponse``.
    :param sub_response: The route's injected ``Response`` parameter. FastAPI
        only merges its headers and status code into a returned plain value,
        not into a returned ``Response``, so they are copied here, e.g. the
        ``Cache-Control`` header set on the injected response.
    :returns: A :class:`Response` carrying the model's JSON body.
    """
    # ``model_dump_json`` is this call plus ``.decode()``; Starlette would then
    # encode the str back to UTF-8. Passing the bytes skips both copies, which
    # for a multi-MB body cost more than the serialization itself.
    response = Response(
        content=model.__pydantic_serializer__.to_json(model, by_alias=True),
        media_type="application/json",
        status_code=(sub_response.status_code if sub_response is not None else None) or 200,
    )
    if sub_response is not None:
        response.headers.raw.extend(sub_response.headers.raw)
    return response
