"""Reading a request body with a size cap, for the unauthenticated webhook routes."""

from fastapi import HTTPException, Request

MAX_WEBHOOK_BYTES = 1_000_000


async def read_capped_body(request: Request, limit: int = MAX_WEBHOOK_BYTES) -> bytes:
    """The body, or a 413 before more than `limit` bytes are held (Content-Length first, then what arrives)."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad Content-Length") from None
    if declared > limit:
        raise HTTPException(status_code=413, detail="payload too large")
    buffer = bytearray()
    async for chunk in request.stream():  # a chunked body has no Content-Length, so cap what arrives too
        buffer += chunk
        if len(buffer) > limit:
            raise HTTPException(status_code=413, detail="payload too large")
    return bytes(buffer)
