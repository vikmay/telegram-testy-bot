import datetime
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot
from services.stats_service import StatsService


class FakeApi:
    def __init__(self):
        self.sent_messages = []
        self.callback_answers = []
        self.edited_messages = []
        self.sent_photos = []

    def send_message(self, chat_id, text, reply_markup=None):
        msg_id = len(self.sent_messages) + 1
        self.sent_messages.append((chat_id, text, reply_markup))
        return {"message_id": msg_id}

    def answer_callback_query(self, callback_query_id, text=""):
        self.callback_answers.append((callback_query_id, text))
        return True

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited_messages.append((chat_id, message_id, text, reply_markup))
        return True

    def send_photo(self, chat_id, photo_path, caption=None, reply_markup=None):
        self.sent_photos.append((chat_id, photo_path, caption, reply_markup))
        return {"message_id": len(self.sent_photos) + 100}


def make_isolated_bot(tmp_path: Path) -> bot.QuizBot:
    qb = object.__new__(bot.QuizBot)
    qb.token = "TEST_TOKEN"
    qb.admin_user_ids = {1}
    qb.admin_chat_ids = {"1": 100}
    qb.students_store = bot.JsonStore(tmp_path / "students.json", {})
    qb.questions_store = bot.JsonStore(tmp_path / "questions.json", [])
    qb.state_store = bot.JsonStore(tmp_path / "state.json", {})
    qb.topics_store = bot.JsonStore(tmp_path / "topics.json", [])
    qb.results_store = bot.ResultsStore(tmp_path / "results.db")
    qb.sessions_store = bot.SessionStore(tmp_path / "sessions.db")
    qb.stats_service = StatsService(
        results_store=qb.results_store,
        sessions_store=qb.sessions_store,
        topic_name_fn=lambda tid: qb._topic_name(tid),
        default_test_length=bot.DEFAULT_TEST_LENGTH,
    )
    qb.api = FakeApi()
    qb.students = {}
    qb.questions = []
    qb.topics = []
    qb.deleted_student_keys = set()
    qb.reminders_enabled = False
    qb.reminder_times = []
    qb.reminder_last_sent_by_time = {}
    qb.reminder_disabled_student_keys = set()
    qb.awaiting_remindertimes_admin_user_ids = set()
    qb.test_duration_seconds = 600
    return qb


class TestBotCore(unittest.TestCase):
    def test_session_store_preserves_shuffled_fields(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = bot.SessionStore(Path(tmp) / "sessions.db")
            state = bot.StudentState(
                user_id=42,
                chat_id=420,
                shuffled_options=[2, 0, 3, 1],
                shuffled_matching_left=[1, 0, 2],
                shuffled_matching_right=[2, 1, 0],
            )
            store.save_student(state)
            loaded = store.load_all()["42"]
            self.assertEqual(loaded["shuffled_options"], [2, 0, 3, 1])
            self.assertEqual(loaded["shuffled_matching_left"], [1, 0, 2])
            self.assertEqual(loaded["shuffled_matching_right"], [2, 1, 0])

            # Update conflict path must also preserve new shuffled values
            state.shuffled_options = [3, 2, 1, 0]
            state.shuffled_matching_left = [2, 0, 1]
            state.shuffled_matching_right = [0, 2, 1]
            store.save_student(state)
            loaded2 = store.load_all()["42"]
            self.assertEqual(loaded2["shuffled_options"], [3, 2, 1, 0])
            self.assertEqual(loaded2["shuffled_matching_left"], [2, 0, 1])
            self.assertEqual(loaded2["shuffled_matching_right"], [0, 2, 1])

    def test_json_store_atomic_save(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "sample.json"
            store = bot.JsonStore(path, {})
            payload = {"name": "Тест", "values": [1, 2, 3]}
            store.save(payload)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)
            leftovers = list(Path(tmp).glob("*.tmp"))
            self.assertEqual(leftovers, [])

    def test_bot_api_answer_callback_includes_text_and_edit_ignores_not_modified(self):
        api = bot.BotApi("TOKEN")
        with mock.patch.object(api, "request", return_value=True) as req:
            api.answer_callback_query("cb1", "Привіт")
            req.assert_called_once_with(
                "answerCallbackQuery",
                {"callback_query_id": "cb1", "text": "Привіт"},
            )
            req.reset_mock()
            api.answer_callback_query("cb2", "")
            req.assert_called_once_with(
                "answerCallbackQuery",
                {"callback_query_id": "cb2"},
            )

        err = urllib.error.HTTPError(
            url="https://api.telegram.org/botTOKEN/editMessageText",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=io.BytesIO(b'{"ok":false,"description":"Bad Request: message is not modified"}'),
        )
        with mock.patch.object(api, "request", side_effect=err):
            result = api.edit_message_text(1, 2, "same text")
            self.assertIsNone(result)

    def test_admin_edit_student_name_preserves_chat_id_and_blocked_status(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            admin = bot.StudentState(user_id=1, chat_id=100, status="approved")
            blocked_student = bot.StudentState(user_id=2, chat_id=222, status="blocked")
            onboarding_student = bot.StudentState(user_id=3, chat_id=333, status="awaiting_name", awaiting_name=True)
            qb.students = {"1": admin, "2": blocked_student, "3": onboarding_student}

            # Edit blocked student
            qb._handle_callback({
                "id": "cb-edit-blocked",
                "from": {"id": 1},
                "message": {"chat": {"id": 100}},
                "data": "admin:edit_student_name:2",
            })
            self.assertEqual(blocked_student.chat_id, 222)
            qb._handle_text({"chat": {"id": 100}, "from": {"id": 1}, "text": "Іваненко"})
            qb._handle_text({"chat": {"id": 100}, "from": {"id": 1}, "text": "Олег"})
            self.assertEqual(blocked_student.full_name, "Іваненко Олег")
            self.assertEqual(blocked_student.chat_id, 222)
            self.assertEqual(blocked_student.status, "blocked")

            # Edit onboarding student -> should auto-approve
            qb._handle_callback({
                "id": "cb-edit-onboard",
                "from": {"id": 1},
                "message": {"chat": {"id": 100}},
                "data": "admin:edit_student_name:3",
            })
            qb._handle_text({"chat": {"id": 100}, "from": {"id": 1}, "text": "Петренко"})
            qb._handle_text({"chat": {"id": 100}, "from": {"id": 1}, "text": "Анна"})
            self.assertEqual(onboarding_student.full_name, "Петренко Анна")
            self.assertEqual(onboarding_student.chat_id, 333)
            self.assertEqual(onboarding_student.status, "approved")
            self.assertFalse(onboarding_student.awaiting_name)

    def test_confirm_delete_answers_callback_once_and_resets_state(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            admin = bot.StudentState(user_id=1, chat_id=100, status="approved")
            student = bot.StudentState(user_id=5, chat_id=500, status="approved", full_name="Учень 5")
            topic = bot.Topic(id="t1", name="Тема 1", order=0, active=True)
            t2 = bot.Topic(id="t2", name="Тема 2", order=1, active=True)
            q1 = bot.Question(id="q1", topic_id="t1", type="single", question="Q1", options=["A", "B"], answer=[0], explanation="")
            q2 = bot.Question(id="q2", topic_id="t1", type="single", question="Q2", options=["A", "B"], answer=[0], explanation="")
            q3 = bot.Question(id="q3", topic_id="t2", type="single", question="Q3", options=["A", "B"], answer=[0], explanation="")
            qb.students = {"1": admin, "5": student}
            qb.topics = [topic, t2]
            qb.questions = [q1, q2, q3]

            # 1) question
            qb.api.callback_answers.clear()
            qb._handle_callback({"id": "c1", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": "admin:confirm_delete:question:q1"})
            self.assertEqual(len(qb.api.callback_answers), 1)
            self.assertIsNone(qb._find_question("q1"))

            # 2) topic_questions
            ref_t1 = qb._topic_ref("t1")
            admin.awaiting_delete_action = True
            admin.delete_action_mode = "topic_questions"
            admin.delete_action_source = ref_t1
            qb.api.callback_answers.clear()
            qb._handle_callback({"id": "c2", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": f"admin:confirm_delete:topic_questions:{ref_t1}"})
            self.assertEqual(len(qb.api.callback_answers), 1)
            self.assertFalse(admin.awaiting_delete_action)
            self.assertEqual(qb._topic_question_count("t1"), 0)

            # 3) topic
            admin.awaiting_delete_action = True
            admin.delete_action_mode = "topic"
            admin.delete_action_source = ref_t1
            qb.api.callback_answers.clear()
            qb._handle_callback({"id": "c3", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": f"admin:confirm_delete:topic:{ref_t1}"})
            self.assertEqual(len(qb.api.callback_answers), 1)
            self.assertIsNone(qb._topic_by_id("t1"))

            # 4) purge_topic
            ref_t2 = qb._topic_ref("t2")
            admin.awaiting_delete_action = True
            admin.delete_action_mode = "purge_topic"
            admin.delete_action_source = ref_t2
            qb.api.callback_answers.clear()
            qb._handle_callback({"id": "c4", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": f"admin:confirm_delete:purge_topic:{ref_t2}"})
            self.assertEqual(len(qb.api.callback_answers), 1)
            self.assertIsNone(qb._topic_by_id("t2"))

            # 5) student
            qb.api.callback_answers.clear()
            qb._handle_callback({"id": "c5", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": "admin:confirm_delete:student:5"})
            self.assertEqual(len(qb.api.callback_answers), 1)
            self.assertEqual(student.status, "deleted")

    def test_reminders_command_routing(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            qb.students["1"] = bot.StudentState(user_id=1, chat_id=100, status="approved")

            qb.process_update({"message": {"chat": {"id": 100}, "from": {"id": 1}, "text": "/reminders on"}})
            self.assertTrue(qb.reminders_enabled)

            qb.process_update({"message": {"chat": {"id": 100}, "from": {"id": 1}, "text": "/remindertimes 09:00,21:30"}})
            self.assertEqual(qb.reminder_times, ["09:00", "21:30"])

            qb.api.sent_messages.clear()
            qb.process_update({"message": {"chat": {"id": 100}, "from": {"id": 1}, "text": "/reminders show"}})
            self.assertTrue(any("09:00, 21:30" in m[1] for m in qb.api.sent_messages))

            qb.process_update({"message": {"chat": {"id": 100}, "from": {"id": 1}, "text": "/reminders off"}})
            self.assertFalse(qb.reminders_enabled)

    def test_permissions_block_admin_delete_and_unapproved_menus(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            qb.students["1"] = bot.StudentState(user_id=1, chat_id=100, status="approved")
            qb.students["9"] = bot.StudentState(user_id=9, chat_id=900, status="pending_approval")

            qb._handle_callback({"id": "del-admin", "from": {"id": 1}, "message": {"chat": {"id": 100}}, "data": "student:delete:1"})
            self.assertIn("Не можна видалити адміністратора", qb.api.callback_answers[-1][1])

            for cb in ("main_menu", "back_to_topics"):
                qb.api.callback_answers.clear()
                qb._handle_callback({"id": cb, "from": {"id": 9}, "message": {"chat": {"id": 900}}, "data": cb})
                self.assertEqual(qb.api.callback_answers[-1][1], "Доступ не відкрито")

    def test_matching_ukrainian_alphabet_and_shuffled_text_input(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            # _parse_matching_answer -> 1-based pairs
            pairs = qb._parse_matching_answer("1А, 2Б, 3В, 4Г, 5Д")
            self.assertEqual(pairs, [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5)])

            # _parse_docx_questions -> 0-based answer indices
            docx_text = "\n".join([
                "Завдання 1: Співстав",
                "Тип: matching",
                "1. L1", "2. L2", "3. L3", "4. L4", "5. L5",
                "А. R1", "Б. R2", "В. R3", "Г. R4", "Д. R5",
                "Відповідь: 1А, 2Б, 3В, 4Г, 5Д",
            ])
            parsed_qs = qb._parse_docx_questions(docx_text, topic_id="t1")
            self.assertEqual(len(parsed_qs), 1)
            self.assertEqual(parsed_qs[0].answer, [0, 1, 2, 3, 4])

            # Text fallback with shuffled matching columns
            q = bot.Question(
                id="m1",
                topic_id="t1",
                type="matching",
                question="Match",
                options=["L1", "L2", "R1", "R2"],
                answer=[0, 1],  # L1->R1, L2->R2
                explanation="ok",
            )
            qb.questions = [q]
            st = bot.StudentState(
                user_id=7,
                chat_id=700,
                status="approved",
                current_test=["m1"],
                current_index=0,
                current_question_id="m1",
                shuffled_matching_left=[1, 0],   # displayed 1=L2, 2=L1
                shuffled_matching_right=[1, 0],  # displayed а=R2, б=R1
            )
            qb.students["7"] = st
            qb._grade_matching_text_input(st, "1А, 2Б")
            self.assertEqual(st.score, 1)

    def test_start_test_no_duplicates_when_fewer_than_10_questions(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            qb.topics = [bot.Topic(id="t1", name="Математика", order=0, active=True)]
            qb.questions = [
                bot.Question(id=f"q{i}", topic_id="t1", type="single", question=f"Q{i}", options=["1", "2"], answer=[0], explanation="")
                for i in range(4)
            ]
            st = bot.StudentState(user_id=8, chat_id=800, status="approved")
            qb.students["8"] = st
            qb._start_test(st, "t1")
            self.assertEqual(len(st.current_test), 4)
            self.assertEqual(len(set(st.current_test)), 4)

    def test_stats_service_uses_questions_count_and_single_analytics_call(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            qb.topics = [bot.Topic(id="t1", name="Геометрія", order=0, active=True)]
            qb.results_store.add_result(10, "Учень A", score=4, attempts=1, topic_id="t1", topic_name="Геометрія", questions_count=4)
            qb.results_store.add_result(10, "Учень A", score=3, attempts=2, topic_id="t1", topic_name="Геометрія", questions_count=6)

            analytics = qb.stats_service.compute_student_analytics(10, full_name="Учень A", status="approved")
            self.assertEqual(analytics.best_score, 4)
            self.assertEqual(analytics.best_questions_count, 4)
            self.assertEqual(analytics.best_percent, 100)
            self.assertEqual(analytics.last_score, 3)
            self.assertEqual(analytics.last_questions_count, 6)
            self.assertEqual(analytics.last_percent, 50)
            self.assertEqual(analytics.avg_percent, 70)

            profile = qb.stats_service.format_student_profile(analytics)
            self.assertIn("4/4 (100%)", profile)
            self.assertIn("3/6 (50%)", profile)

            s1 = bot.StudentState(user_id=10, chat_id=100, status="approved", full_name="A")
            s2 = bot.StudentState(user_id=11, chat_id=101, status="approved", full_name="B")
            with mock.patch.object(qb.stats_service, "compute_student_analytics", wraps=qb.stats_service.compute_student_analytics) as spy:
                qb.stats_service.build_students_ranking_buttons([s1, s2])
                self.assertEqual(spy.call_count, 2)

    def test_reminders_catchup_window_and_disabled_recovery(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            qb = make_isolated_bot(Path(tmp))
            qb.reminders_enabled = True
            qb.reminder_times = ["09:00"]
            qb.students_store.save({
                "10": {"user_id": 10, "chat_id": 1000, "status": "approved"},
                "11": {"user_id": 11, "chat_id": 1100, "status": "approved"},
            })
            qb.reminder_disabled_student_keys = {"11"}

            with mock.patch.object(qb, "_now_kyiv", return_value=datetime.datetime(2026, 12, 22, 9, 3)):
                self.assertTrue(qb._should_send_reminder("09:00"))
                qb._check_and_send_reminders()
                self.assertEqual([m[0] for m in qb.api.sent_messages], [1000])
                self.assertFalse(qb._should_send_reminder("09:00"))

            with mock.patch.object(qb, "_now_kyiv", return_value=datetime.datetime(2026, 12, 22, 9, 6)):
                self.assertFalse(qb._should_send_reminder("09:00"))

            # /start clears reminder_disabled_student_keys
            qb._handle_start({"chat": {"id": 1100}, "from": {"id": 11}, "text": "/start"})
            self.assertNotIn("11", qb.reminder_disabled_student_keys)

    def test_windows_backslash_image_path_normalization(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp_path = Path(tmp)
            img_file = tmp_path / "docx_images" / "abc" / "img_0.png"
            img_file.parent.mkdir(parents=True, exist_ok=True)
            img_file.write_bytes(b"PNGDATA")

            qb = make_isolated_bot(tmp_path)
            q = bot.Question(
                id="imgq",
                topic_id="t1",
                type="single",
                question="With img",
                options=["A", "B"],
                answer=[0],
                explanation="",
                image={"path": "docx_images\\abc\\img_0.png", "position": "top", "caption": None},
            )
            qb.questions = [q]
            st = bot.StudentState(
                user_id=20,
                chat_id=2000,
                status="approved",
                current_test=["imgq"],
                current_index=0,
                current_question_id="imgq",
            )
            qb.students["20"] = st

            with mock.patch.object(bot, "DATA_DIR", tmp_path):
                qb._send_current_question(st)
            self.assertEqual(len(qb.api.sent_photos), 1)
            self.assertTrue(Path(qb.api.sent_photos[0][1]).exists())


if __name__ == "__main__":
    unittest.main()
