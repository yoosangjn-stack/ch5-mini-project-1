import asyncio
import hashlib
import logging
import unicodedata
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

logger = logging.getLogger("uvicorn.error")
AUDIO_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
               ".ogg": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac"}
MAX_BYTES = 15 * 1024 * 1024


class VoiceMailState(TypedDict, total=False):
    audio_path: str
    audio_hash: str
    transcript: str
    recipient_name: str
    mentioned_email: str | None
    purpose: str
    deadline: str | None
    subject: str
    body: str
    recipient_email: str
    contacts_db: dict[str, str]
    quality_score: int
    review: dict
    iteration_count: int
    status: str
    completion_reason: str


def read_audio(root: Path, name: str) -> tuple[bytes, str]:
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("음성 폴더 안의 파일을 지정하세요.")
    mime = AUDIO_TYPES.get(path.suffix.lower())
    if not mime or not path.is_file():
        raise ValueError("음성 파일 경로 또는 확장자를 확인하세요.")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("음성 파일은 0바이트 초과, 15 MiB 이하여야 합니다.")
    return data, mime


def draft_context(state):
    fields = ("transcript", "recipient_name", "purpose", "deadline", "subject", "body")
    return {key: state[key] for key in fields}


def build_graph(model, pool, saver, audio_root):
    async def process_audio(state):
        data, mime = await asyncio.to_thread(read_audio, audio_root, state["audio_path"])
        if hashlib.sha256(data).hexdigest() != state["audio_hash"]:
            raise ValueError("실행 중 음성 파일이 변경되었습니다.")
        memo = await model.extract(data, mime)
        if memo.recipient_name == "미확인":
            raise ValueError("음성에서 수신자 이름을 확인할 수 없습니다.")
        return memo.model_dump(mode="json")

    async def sync_contacts(state):
        name = unicodedata.normalize("NFKC", " ".join(state["recipient_name"].split()))
        key = name.casefold()
        suffix = hashlib.sha256(key.encode()).hexdigest()[:16]
        explicit = state.get("mentioned_email")
        async with pool.connection() as conn:
            # 명시된 새 주소만 기존 주소를 덮어쓸 수 있다.
            row = await conn.execute("""
                INSERT INTO contacts (name_key, display_name, email) VALUES (%s, %s, %s)
                ON CONFLICT (name_key) DO UPDATE SET
                    email = COALESCE(%s::text, contacts.email)
                RETURNING display_name, email
            """, (key, name, explicit or f"contact-{suffix}@example.com", explicit))
            _, email = await row.fetchone()
            # 갱신된 전체 주소록을 상태에 남겨 이력 조회에서 확인할 수 있게 한다.
            rows = await conn.execute("SELECT display_name, email FROM contacts ORDER BY display_name")
            contacts = {display: addr for display, addr in await rows.fetchall()}
        return {"recipient_email": email, "contacts_db": contacts}

    async def critique_draft(state):
        review = await model.critique(draft_context(state))
        score = min(review.formality, review.clarity, review.deadline_accuracy)
        return {"quality_score": score, "review": review.model_dump()}

    async def refine_draft(state):
        draft = await model.refine(draft_context(state), state["review"]["feedback"])
        return {**draft.model_dump(), "iteration_count": state["iteration_count"] + 1}

    def after_review(state):
        if state["quality_score"] >= 4 or state["iteration_count"] >= 2:
            return "send_email"
        return "refine_draft"

    def send_email(state):
        reason = "quality_passed" if state["quality_score"] >= 4 else "revision_limit"
        logger.info("콘솔 발송 | 받는 사람=%s | 제목=%s | 사유=%s\n%s",
                    state["recipient_email"], state["subject"], reason, state["body"])
        return {"status": "console_sent", "completion_reason": reason}

    graph = StateGraph(VoiceMailState)
    for node in (process_audio, sync_contacts, critique_draft, refine_draft, send_email):
        graph.add_node(node.__name__, node)
    graph.add_edge(START, "process_audio")
    graph.add_edge("process_audio", "sync_contacts")
    graph.add_edge("sync_contacts", "critique_draft")
    graph.add_conditional_edges("critique_draft", after_review, ["send_email", "refine_draft"])
    graph.add_edge("refine_draft", "critique_draft")
    graph.add_edge("send_email", END)
    return graph.compile(checkpointer=saver)
