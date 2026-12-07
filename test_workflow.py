"""TEST_DATABASE_URL이 가리키는 별도 PostgreSQL DB에서 API 통합 테스트를 실행한다."""
import os
import sys
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from main import ROOT, create_app
from models import Draft, Memo, Review
from workflow import read_audio


class AudioTests(unittest.TestCase):
    def test_example_and_path_boundary(self):
        data, mime = read_audio(ROOT / "audio", "sample.wav")
        self.assertEqual((data[:4], mime), (b"RIFF", "audio/wav"))
        for path in ("../README.md", "absent.wav"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                read_audio(ROOT / "audio", path)


def grade(score):
    return Review(formality=5, clarity=score, deadline_accuracy=5, feedback="송장 요청을 분명히 쓰세요.")


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "TEST_DATABASE_URL 필요")
class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.thread = uuid4().hex
        self.name = "테스트-" + self.thread
        self.model = AsyncMock()
        self.model.extract.return_value = Memo(
            transcript="금요일까지 수정 송장을 요청해 주세요.", recipient_name=self.name,
            mentioned_email="alex@example.com", purpose="수정 송장 요청", deadline="금요일",
            subject="송장 요청", body="금요일까지 수정 송장을 부탁드립니다.")
        self.model.critique.return_value = grade(5)
        self.model.refine.return_value = Draft(subject="수정 송장 요청", body="금요일까지 수정 송장을 부탁드립니다.")
        self.app = create_app(self.model, os.environ["TEST_DATABASE_URL"])
        self.client = self.enterContext(TestClient(self.app))

    def post(self, thread=None, audio="sample.wav"):
        return self.client.post("/v1/voice-mail/process",
                                json={"thread_id": thread or self.thread, "audio_path": audio})

    def history(self):
        return self.client.get(f"/v1/voice-mail/{self.thread}/history")

    def test_first_pass_replay_and_restart(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        first = response.json()
        self.assertEqual((first["status"], first["completion_reason"], first["iteration_count"]),
                         ("console_sent", "quality_passed", 0))
        self.assertEqual(first["contacts_db"], {self.name: "alex@example.com"})
        self.assertEqual(self.post().json(), first)
        self.model.extract.assert_awaited_once()
        # 새 FastAPI 인스턴스와 새 체크포인터로 기존 thread를 조회한다.
        with TestClient(create_app(self.model, os.environ["TEST_DATABASE_URL"])) as second:
            saved = second.get(f"/v1/voice-mail/{self.thread}/history").json()
        self.assertEqual(saved["final_state"], first)
        self.assertGreaterEqual(len(saved["history"]), 5)

    def test_revision_then_pass(self):
        self.model.critique.side_effect = [grade(2), grade(4)]
        state = self.post().json()
        self.assertEqual((state["quality_score"], state["iteration_count"], state["completion_reason"]),
                         (4, 1, "quality_passed"))
        self.model.refine.assert_awaited_once()
        self.assertEqual(state["subject"], "수정 송장 요청")

    def test_two_revision_limit(self):
        self.model.critique.return_value = grade(3)
        state = self.post().json()
        self.assertEqual((state["completion_reason"], state["status"]), ("revision_limit", "console_sent"))
        self.assertEqual((self.model.refine.await_count, self.model.critique.await_count), (2, 3))
        self.assertEqual(self.history().json()["final_state"]["iteration_count"], 2)

    def test_contacts_across_threads(self):
        memo = self.model.extract.return_value
        memo.mentioned_email = None
        initial = self.post().json()["recipient_email"]
        self.assertTrue(initial.startswith("contact-") and initial.endswith("@example.com"))
        memo.mentioned_email = "new@example.com"
        self.assertEqual(self.post(uuid4().hex).json()["recipient_email"], "new@example.com")
        memo.mentioned_email = None
        self.assertEqual(self.post(uuid4().hex).json()["recipient_email"], "new@example.com")

    def test_retry_after_model_failure(self):
        self.model.critique.side_effect = [RuntimeError("temporary failure"), grade(5)]
        self.assertEqual(self.post().status_code, 502)
        self.assertEqual(self.post().json()["status"], "console_sent")
        self.model.extract.assert_awaited_once()

    def test_invalid_paths_unknown_thread_and_home(self):
        self.assertEqual(self.history().status_code, 404)
        self.assertEqual(self.post(audio="../README.md").status_code, 422)
        self.assertEqual(self.post(audio="missing.wav").status_code, 422)
        self.assertIn("실행 이력 조회", self.client.get("/").text)
        self.model.extract.assert_not_awaited()


if __name__ == "__main__":
    if sys.platform == "win32":
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    unittest.main(verbosity=2)
