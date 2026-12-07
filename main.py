import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.templating import Jinja2Templates
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from models import GeminiMailModel
from workflow import build_graph, read_audio

ROOT = Path(__file__).resolve().parent
ThreadID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class ProcessRequest(BaseModel):
    audio_path: str = Field(min_length=1, max_length=250)
    thread_id: ThreadID


def config_for(thread_id):
    return {"configurable": {"thread_id": thread_id}}


def create_app(model=None, db_url=None, audio_dir=None):
    load_dotenv(ROOT / ".env")
    audio_root = Path(audio_dir or ROOT / "audio").resolve()
    templates = Jinja2Templates(directory=ROOT / "templates")

    @asynccontextmanager
    async def lifespan(app):
        dsn = db_url or os.environ.get("DATABASE_URL")
        if not dsn:
            raise RuntimeError("DATABASE_URL을 .env에 설정하세요.")
        client = model
        if client is None:
            key = os.getenv("GOOGLE_API_KEY")
            if not key:
                raise RuntimeError("GOOGLE_API_KEY를 .env에 설정하세요.")
            client = GeminiMailModel(os.getenv("GEMINI_MODEL", "gemini-3.6-flash"), key)
        async with AsyncConnectionPool(dsn, min_size=1, max_size=6, open=False,
                                       kwargs={"autocommit": True}) as pool:
            async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
                await saver.setup()
                async with pool.connection() as conn:
                    await conn.execute("""CREATE TABLE IF NOT EXISTS contacts (
                        name_key text PRIMARY KEY, display_name text NOT NULL, email text NOT NULL
                    )""")
                app.state.dsn = dsn
                app.state.graph = build_graph(client, pool, saver, audio_root)
                yield

    app = FastAPI(title="음성 비즈니스 메일 에이전트", lifespan=lifespan)

    @app.get("/")
    async def home(request: Request):
        return templates.TemplateResponse(request=request, name="index.html", context={})

    @app.post("/v1/voice-mail/process")
    async def process(payload: ProcessRequest):
        try:
            data, _ = await asyncio.to_thread(read_audio, audio_root, payload.audio_path)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, "음성 폴더의 파일 경로, 형식, 크기를 확인하세요.") from exc
        digest = hashlib.sha256(data).hexdigest()
        graph = app.state.graph
        config = config_for(payload.thread_id)
        # 같은 thread의 동시 재실행을 여러 서버 프로세스 사이에서도 방지한다.
        async with await psycopg.AsyncConnection.connect(app.state.dsn) as conn:
            cur = await conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                                     (payload.thread_id,))
            if not (await cur.fetchone())[0]:
                raise HTTPException(409, "같은 thread_id의 요청이 진행 중입니다.")
            snapshot = await graph.aget_state(config)
            initial = {"audio_path": payload.audio_path, "audio_hash": digest, "iteration_count": 0}
            if snapshot.values:
                if any(snapshot.values.get(k) != initial[k] for k in ("audio_path", "audio_hash")):
                    raise HTTPException(409, "다른 음성에는 새 thread_id를 사용하세요.")
                if snapshot.values.get("status") == "console_sent":
                    return snapshot.values
                initial = None  # 마지막 체크포인트에서 실패한 노드를 재시도한다.
            try:
                return await graph.ainvoke(initial, config, durability="sync")
            except (ValueError, FileNotFoundError) as exc:
                raise HTTPException(422, "음성 추출 결과나 수신자 정보를 확인하세요.") from exc
            except psycopg.Error:
                raise
            except Exception as exc:
                raise HTTPException(502, "모델 또는 워크플로우 실행 실패. 서버 설정과 모델 응답을 확인하세요.") from exc

    @app.get("/v1/voice-mail/{thread_id}/history")
    async def history(thread_id: ThreadID):
        graph = app.state.graph
        snapshots = [s async for s in graph.aget_state_history(config_for(thread_id))]
        if not snapshots:
            raise HTTPException(404, "실행 이력이 없습니다.")
        return {
            "thread_id": thread_id,
            "final_state": snapshots[0].values,
            "history": [{"step": s.metadata.get("step"), "created_at": s.created_at,
                         "next": s.next, "state": s.values} for s in reversed(snapshots)],
        }

    return app


app = create_app()


if __name__ == "__main__":
    import sys
    import uvicorn

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(app, host="127.0.0.1", port=8000, loop="none")
