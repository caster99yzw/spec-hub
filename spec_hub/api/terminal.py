import asyncio
import json
from typing import TYPE_CHECKING

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

if TYPE_CHECKING:
    from spec_hub.app import Services


def register(app: FastAPI, services: "Services") -> None:
    sessions = services.sessions

    @app.websocket("/ws/terminal/{session_id}")
    async def ws_terminal(websocket: WebSocket, session_id: str, since: int = 0):
        origin = websocket.headers.get("origin")
        if origin and origin not in {f"{scheme}://{websocket.headers.get('host')}" for scheme in ("http", "https")}:
            await websocket.close(code=4403, reason="Unexpected origin")
            return
        session = sessions.get_session(session_id)
        if not session:
            await websocket.close(code=4404, reason="Session not found")
            return

        await websocket.accept()
        queue = session.terminal.stream.subscribe(asyncio.get_running_loop())
        try:
            snapshot, latest_seq, truncated = session.terminal.stream.snapshot_since(max(0, int(since or 0)))
            if snapshot:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "output",
                            "data": snapshot,
                            "seq": latest_seq,
                            "reset": truncated,
                        }
                    )
                )

        except BaseException:
            session.terminal.stream.unsubscribe(queue)
            raise

        async def _sender() -> None:
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        await websocket.send_text(
                            json.dumps({"type": "exit", "status": "exited"})
                        )
                        break
                    if event.get("type") == "output" and int(event.get("seq") or 0) <= latest_seq:
                        continue
                    await websocket.send_text(json.dumps(event))
            except Exception:
                pass

        sender_task = asyncio.create_task(_sender())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    sessions.write_input(session_id, raw)
                    continue
                mtype = msg.get("type")
                if mtype == "input" and msg.get("data"):
                    sessions.write_input(session_id, str(msg["data"]))
                elif mtype == "resize":
                    sessions.resize(
                        session_id, int(msg.get("cols") or 120), int(msg.get("rows") or 32)
                    )
                elif mtype == "ping":
                    await websocket.send_text(
                        json.dumps({"type": "pong", "status": session.compute_live_status()})
                    )
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            session.terminal.stream.unsubscribe(queue)
            sender_task.cancel()
