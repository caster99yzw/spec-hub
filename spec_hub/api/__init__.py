from fastapi import Request


def _request_hook_base(request: Request) -> str | None:
    sessions = request.app.state.sessions
    if sessions.server_base_url:
        return sessions.server_base_url
    host = request.url.hostname or ""
    if host in ("127.0.0.1", "localhost") and request.url.port:
        base = f"{request.url.scheme}://{host}:{request.url.port}"
        sessions.server_base_url = base
        return base
    return None
