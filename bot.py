import csv
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import tempfile
import time
import datetime
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from services.stats_service import StatsService

logger = logging.getLogger(__name__)


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
QUESTIONS_FILE = DATA_DIR / "questions.json"
DOCX_FILE = BASE_DIR / "Кути на площині.docx"
STUDENTS_FILE = DATA_DIR / "students.json"
ADMINS_FILE = DATA_DIR / "admins.json"
STATE_FILE = DATA_DIR / "state.json"
TOPICS_FILE = DATA_DIR / "topics.json"
RESULTS_DB_FILE = BASE_DIR / "results.db"
SESSIONS_DB_FILE = BASE_DIR / "sessions.db"

DEFAULT_TEST_LENGTH = 10
DEFAULT_TEST_DURATION_SECONDS = 600
POLL_INTERVAL_SECONDS = 2

DEFAULT_TEST_TOPIC_NAME = "Планіметрія"


@dataclass
class Topic:
    id: str
    name: str
    order: int = 0
    active: bool = True


@dataclass
class Question:
    id: str
    topic_id: str
    type: str
    question: str
    options: List[str]
    answer: List[int]
    explanation: str
    image: Optional[dict] = None


@dataclass
class StudentState:
    user_id: int
    chat_id: int
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    status: str = "new"
    score: int = 0
    total_attempts: int = 0
    current_test: List[str] = field(default_factory=list)
    current_index: int = 0
    current_question_id: Optional[str] = None
    current_question_message_id: Optional[int] = None
    awaiting_name: bool = False
    awaiting_question: bool = False
    awaiting_docx_import: bool = False
    awaiting_docx_topic_id: Optional[str] = None
    selected_topic_ids: List[str] = field(default_factory=list)
    topic_stats: Dict[str, Dict[str, int]] = field(default_factory=dict)
    pending_multi_answers: List[int] = field(default_factory=list)
    matching_pairs: Dict[int, int] = field(default_factory=dict)
    matching_selected_left: Optional[int] = None
    shuffled_options: List[int] = field(default_factory=list)
    shuffled_matching_left: List[int] = field(default_factory=list)
    shuffled_matching_right: List[int] = field(default_factory=list)
    current_test_topic_id: Optional[str] = None
    current_test_score: int = 0
    current_test_started_at: Optional[float] = None
    current_test_duration_seconds: Optional[int] = None
    awaiting_topic_action: bool = False
    topic_action_mode: Optional[str] = None
    topic_action_source: Optional[str] = None
    awaiting_delete_action: bool = False
    delete_action_mode: Optional[str] = None
    delete_action_source: Optional[str] = None

    # Admin: edit student first/last name (two-step text input)
    admin_edit_target_user_id: Optional[int] = None
    awaiting_admin_edit_last_name: bool = False
    awaiting_admin_edit_first_name: bool = False


class JsonStore:
    def __init__(self, path: Path, default):
        self.path = path
        self.default = default

    def load(self):
        if not self.path.exists():
            return self.default
        with self.path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                delete=False,
                suffix=".tmp",
            ) as handle:
                tmp_path = Path(handle.name)
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
            os.replace(tmp_path, self.path)
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise


class ResultsStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS test_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    full_name TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    topic_id TEXT,
                    topic_name TEXT,
                    questions_count INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()
            cols = {row[1] for row in conn.execute("PRAGMA table_info(test_results)").fetchall()}
            if "topic_id" not in cols:
                conn.execute("ALTER TABLE test_results ADD COLUMN topic_id TEXT")
            if "topic_name" not in cols:
                conn.execute("ALTER TABLE test_results ADD COLUMN topic_name TEXT")
            if "questions_count" not in cols:
                conn.execute("ALTER TABLE test_results ADD COLUMN questions_count INTEGER")
            conn.commit()

            # Per-question difficulty stats used for admin "hardest questions" ranking.
            # Stored as aggregated counters:
            # - total_attempts: how many times a question was graded
            # - correct_attempts: how many of those attempts were correct
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS question_stats (
                    question_id TEXT PRIMARY KEY,
                    topic_id TEXT,
                    total_attempts INTEGER NOT NULL DEFAULT 0,
                    correct_attempts INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

            # Canonical question difficulty stats:
            # We aggregate stats by a stable key derived from question content (not UUID),
            # so re-imports / UUID changes still map to the same "logical" question.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS canonical_question_stats (
                    canonical_key TEXT PRIMARY KEY,
                    topic_id TEXT,
                    question_text TEXT NOT NULL DEFAULT '',
                    total_attempts INTEGER NOT NULL DEFAULT 0,
                    correct_attempts INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    def topic_accuracy(self, user_id: int) -> Dict[str, float]:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                SELECT COALESCE(topic_id, ''),
                       SUM(COALESCE(score, 0)) AS correct_score,
                       SUM(COALESCE(questions_count, ?)) AS total_questions
                FROM test_results
                WHERE user_id = ?
                GROUP BY COALESCE(topic_id, '')
                """,
                (DEFAULT_TEST_LENGTH, user_id),
            )
            return {
                topic_id: float(correct_score or 0) / float(total_questions or DEFAULT_TEST_LENGTH)
                for topic_id, correct_score, total_questions in cursor.fetchall()
            }

    def user_results(self, user_id: int) -> List[Tuple[int, int, str, int, int, str, str, str, int]]:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                SELECT id, user_id, full_name, score, attempts, topic_id, topic_name, created_at,
                       COALESCE(questions_count, ?)
                FROM test_results
                WHERE user_id = ?
                ORDER BY id DESC
                """,
                (DEFAULT_TEST_LENGTH, user_id),
            )
            return cursor.fetchall()

    def next_attempt_number(self, user_id: int, topic_id: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM test_results WHERE user_id = ? AND COALESCE(topic_id, '') = ?",
                (user_id, topic_id),
            )
            return int(cursor.fetchone()[0] or 0) + 1

    def add_result(
        self,
        user_id: int,
        full_name: str,
        score: int,
        attempts: int,
        topic_id: str = "",
        topic_name: str = "",
        questions_count: int = DEFAULT_TEST_LENGTH,
    ):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO test_results (user_id, full_name, score, attempts, topic_id, topic_name, questions_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, full_name, score, attempts, topic_id, topic_name, questions_count),
            )
            conn.commit()

    def list_results(self):
        with self._connect() as conn:
            cursor = conn.execute(
                """
                SELECT id, user_id, full_name, score, attempts, topic_id, topic_name, created_at,
                       COALESCE(questions_count, ?)
                FROM test_results
                ORDER BY id DESC
                """,
                (DEFAULT_TEST_LENGTH,),
            )
            return cursor.fetchall()

    def user_result_count(self, user_id: int) -> int:
        with self._connect() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM test_results WHERE user_id = ?", (user_id,))
            return int(cursor.fetchone()[0] or 0)

    def delete_student_history(self, user_id: int):
        with self._connect() as conn:
            conn.execute("DELETE FROM test_results WHERE user_id = ?", (user_id,))
            conn.commit()

    def record_question_attempt(
        self,
        question_id: str,
        topic_id: str,
        correct: bool,
        *,
        canonical_key: Optional[str] = None,
        question_text: str = "",
    ):
        """
        Updates difficulty counters.

        Backward compatible:
        - question_stats (by question_id) is still updated
        - canonical_question_stats (by canonical_key) is updated if canonical_key is provided
        """
        correct_int = 1 if correct else 0
        with self._connect() as conn:
            # Legacy stats (UUID based)
            if question_id:
                conn.execute(
                    """
                    INSERT INTO question_stats (question_id, topic_id, total_attempts, correct_attempts)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(question_id) DO UPDATE SET
                        topic_id=COALESCE(question_stats.topic_id, excluded.topic_id),
                        total_attempts=question_stats.total_attempts + 1,
                        correct_attempts=question_stats.correct_attempts + excluded.correct_attempts,
                        updated_at=CURRENT_TIMESTAMP
                    """,
                    (question_id, topic_id, correct_int),
                )

            # Canonical stats (content based)
            if canonical_key:
                conn.execute(
                    """
                    INSERT INTO canonical_question_stats (canonical_key, topic_id, question_text, total_attempts, correct_attempts)
                    VALUES (?, ?, ?, 1, ?)
                    ON CONFLICT(canonical_key) DO UPDATE SET
                        topic_id=COALESCE(canonical_question_stats.topic_id, excluded.topic_id),
                        question_text=CASE
                            WHEN canonical_question_stats.question_text IS NULL OR canonical_question_stats.question_text = '' THEN excluded.question_text
                            ELSE canonical_question_stats.question_text
                        END,
                        total_attempts=canonical_question_stats.total_attempts + 1,
                        correct_attempts=canonical_question_stats.correct_attempts + excluded.correct_attempts,
                        updated_at=CURRENT_TIMESTAMP
                    """,
                    (canonical_key, topic_id, question_text or "", correct_int),
                )

            conn.commit()

    def hardest_questions_global(
        self, limit: int = 20, min_attempts: int = 5
    ) -> List[Tuple[str, str, int, int, float, str]]:
        """
        Returns rows:
        (canonical_key, topic_id, total_attempts, correct_attempts, accuracy, question_text)

        Sorted by:
          - accuracy ASC
          - then total_attempts DESC

        Filtered by:
          - total_attempts >= min_attempts
        """
        with self._connect() as conn:
            # Prefer canonical stats (stable across UUID changes)
            cursor = conn.execute(
                """
                SELECT
                    canonical_key,
                    COALESCE(topic_id, '') AS topic_id,
                    total_attempts,
                    correct_attempts,
                    (1.0 * correct_attempts / NULLIF(total_attempts, 0)) AS accuracy,
                    COALESCE(question_text, '') AS question_text
                FROM canonical_question_stats
                WHERE total_attempts >= ?
                ORDER BY accuracy ASC, total_attempts DESC
                LIMIT ?
                """,
                (min_attempts, limit),
            )
            rows = cursor.fetchall()
            if rows:
                return [
                    (row[0], row[1], row[2], row[3], float(row[4]), str(row[5] or ""))
                    for row in rows
                ]

            # No fallback: canonical stats only.
            # This prevents showing legacy UUIDs in the "hardest questions" admin UI.
            return []


class SessionStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS student_sessions (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    current_test TEXT NOT NULL DEFAULT '[]',
                    current_index INTEGER NOT NULL DEFAULT 0,
                    current_question_id TEXT,
                    current_question_message_id INTEGER,
                    pending_multi_answers TEXT NOT NULL DEFAULT '[]',
                    matching_pairs TEXT NOT NULL DEFAULT '{}',
                    matching_selected_left INTEGER,
                    shuffled_options TEXT NOT NULL DEFAULT '[]',
                    shuffled_matching_left TEXT NOT NULL DEFAULT '[]',
                    shuffled_matching_right TEXT NOT NULL DEFAULT '[]',
                    current_test_topic_id TEXT,
                    current_test_score INTEGER NOT NULL DEFAULT 0,
                    current_test_started_at REAL,
                    current_test_duration_seconds INTEGER,
                    selected_topic_ids TEXT NOT NULL DEFAULT '[]',
                    topic_stats TEXT NOT NULL DEFAULT '{}',
                    awaiting_name INTEGER NOT NULL DEFAULT 0,
                    awaiting_question INTEGER NOT NULL DEFAULT 0,
                    awaiting_docx_import INTEGER NOT NULL DEFAULT 0,
                    awaiting_docx_topic_id TEXT,
                    awaiting_topic_action INTEGER NOT NULL DEFAULT 0,
                    topic_action_mode TEXT,
                    topic_action_source TEXT,
                    awaiting_delete_action INTEGER NOT NULL DEFAULT 0,
                    delete_action_mode TEXT,
                    delete_action_source TEXT,

                    admin_edit_target_user_id INTEGER,
                    awaiting_admin_edit_last_name INTEGER NOT NULL DEFAULT 0,
                    awaiting_admin_edit_first_name INTEGER NOT NULL DEFAULT 0,

                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()
            cols = {row[1] for row in conn.execute("PRAGMA table_info(student_sessions)").fetchall()}
            migrations = [
                ("matching_pairs", "ALTER TABLE student_sessions ADD COLUMN matching_pairs TEXT NOT NULL DEFAULT '{}'"),
                ("matching_selected_left", "ALTER TABLE student_sessions ADD COLUMN matching_selected_left INTEGER"),
                ("shuffled_options", "ALTER TABLE student_sessions ADD COLUMN shuffled_options TEXT NOT NULL DEFAULT '[]'"),
                ("shuffled_matching_left", "ALTER TABLE student_sessions ADD COLUMN shuffled_matching_left TEXT NOT NULL DEFAULT '[]'"),
                ("shuffled_matching_right", "ALTER TABLE student_sessions ADD COLUMN shuffled_matching_right TEXT NOT NULL DEFAULT '[]'"),
                ("awaiting_docx_import", "ALTER TABLE student_sessions ADD COLUMN awaiting_docx_import INTEGER NOT NULL DEFAULT 0"),
                ("awaiting_docx_topic_id", "ALTER TABLE student_sessions ADD COLUMN awaiting_docx_topic_id TEXT"),
                ("awaiting_topic_action", "ALTER TABLE student_sessions ADD COLUMN awaiting_topic_action INTEGER NOT NULL DEFAULT 0"),
                ("topic_action_mode", "ALTER TABLE student_sessions ADD COLUMN topic_action_mode TEXT"),
                ("topic_action_source", "ALTER TABLE student_sessions ADD COLUMN topic_action_source TEXT"),
                ("awaiting_delete_action", "ALTER TABLE student_sessions ADD COLUMN awaiting_delete_action INTEGER NOT NULL DEFAULT 0"),
                ("delete_action_mode", "ALTER TABLE student_sessions ADD COLUMN delete_action_mode TEXT"),
                ("delete_action_source", "ALTER TABLE student_sessions ADD COLUMN delete_action_source TEXT"),

                # Admin: edit student name (two-step input state)
                ("admin_edit_target_user_id", "ALTER TABLE student_sessions ADD COLUMN admin_edit_target_user_id INTEGER"),
                ("awaiting_admin_edit_last_name", "ALTER TABLE student_sessions ADD COLUMN awaiting_admin_edit_last_name INTEGER NOT NULL DEFAULT 0"),
                ("awaiting_admin_edit_first_name", "ALTER TABLE student_sessions ADD COLUMN awaiting_admin_edit_first_name INTEGER NOT NULL DEFAULT 0"),

                ("updated_at", "ALTER TABLE student_sessions ADD COLUMN updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"),
            ]
            for column, sql in migrations:
                if column not in cols:
                    conn.execute(sql)
            conn.commit()

    @staticmethod
    def _dumps(value) -> str:
        return json.dumps(value, ensure_ascii=False)

    @staticmethod
    def _loads(value, default):
        if value in (None, ""):
            return default
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default

    def load_all(self) -> Dict[str, dict]:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                SELECT user_id, chat_id, current_test, current_index, current_question_id, current_question_message_id,
                       pending_multi_answers, matching_pairs, matching_selected_left, shuffled_options, shuffled_matching_left, shuffled_matching_right, current_test_topic_id, current_test_score, current_test_started_at,
                       current_test_duration_seconds, selected_topic_ids, topic_stats, awaiting_name, awaiting_question,
                       awaiting_docx_import, awaiting_docx_topic_id, awaiting_topic_action, topic_action_mode,
                       topic_action_source, awaiting_delete_action, delete_action_mode, delete_action_source,
                       admin_edit_target_user_id, awaiting_admin_edit_last_name, awaiting_admin_edit_first_name
                FROM student_sessions
                """
            )
            rows = {}
            for row in cursor.fetchall():
                rows[str(row[0])] = {
                    "user_id": row[0],
                    "chat_id": row[1],
                    "current_test": self._loads(row[2], []),
                    "current_index": row[3],
                    "current_question_id": row[4],
                    "current_question_message_id": row[5],
                    "pending_multi_answers": self._loads(row[6], []),
                    "matching_pairs": {
                        int(left): int(right)
                        for left, right in (self._loads(row[7], {}) or {}).items()
                        if str(left).lstrip("-").isdigit() and str(right).lstrip("-").isdigit()
                    },
                    "matching_selected_left": row[8],
                    "shuffled_options": self._loads(row[9], []),
                    "shuffled_matching_left": self._loads(row[10], []),
                    "shuffled_matching_right": self._loads(row[11], []),
                    "current_test_topic_id": row[12],
                    "current_test_score": row[13],
                    "current_test_started_at": row[14],
                    "current_test_duration_seconds": row[15],
                    "selected_topic_ids": self._loads(row[16], []),
                    "topic_stats": self._loads(row[17], {}),
                    "awaiting_name": bool(row[18]),
                    "awaiting_question": bool(row[19]),
                    "awaiting_docx_import": bool(row[20]),
                    "awaiting_docx_topic_id": row[21],
                    "awaiting_topic_action": bool(row[22]),
                    "topic_action_mode": row[23],
                    "topic_action_source": row[24],
                    "awaiting_delete_action": bool(row[25]),
                    "delete_action_mode": row[26],
                    "delete_action_source": row[27],
                    "admin_edit_target_user_id": row[28],
                    "awaiting_admin_edit_last_name": bool(row[29]),
                    "awaiting_admin_edit_first_name": bool(row[30]),
                }
            return rows

    def save_student(self, state: StudentState):
        payload = {
            "user_id": state.user_id,
            "chat_id": state.chat_id,
            "current_test": self._dumps(state.current_test),
            "current_index": state.current_index,
            "current_question_id": state.current_question_id,
            "current_question_message_id": state.current_question_message_id,
            "pending_multi_answers": self._dumps(state.pending_multi_answers),
            "matching_pairs": self._dumps(state.matching_pairs),
            "matching_selected_left": state.matching_selected_left,
            "shuffled_options": self._dumps(state.shuffled_options),
            "shuffled_matching_left": self._dumps(state.shuffled_matching_left),
            "shuffled_matching_right": self._dumps(state.shuffled_matching_right),
            "current_test_topic_id": state.current_test_topic_id,
            "current_test_score": state.current_test_score,
            "current_test_started_at": state.current_test_started_at,
            "current_test_duration_seconds": state.current_test_duration_seconds,
            "selected_topic_ids": self._dumps(state.selected_topic_ids),
            "topic_stats": self._dumps(state.topic_stats),
            "awaiting_name": int(state.awaiting_name),
            "awaiting_question": int(state.awaiting_question),
            "awaiting_docx_import": int(state.awaiting_docx_import),
            "awaiting_docx_topic_id": state.awaiting_docx_topic_id,
            "awaiting_topic_action": int(state.awaiting_topic_action),
            "topic_action_mode": state.topic_action_mode,
            "topic_action_source": state.topic_action_source,
            "awaiting_delete_action": int(state.awaiting_delete_action),
            "delete_action_mode": state.delete_action_mode,
            "delete_action_source": state.delete_action_source,
            "admin_edit_target_user_id": state.admin_edit_target_user_id,
            "awaiting_admin_edit_last_name": int(state.awaiting_admin_edit_last_name),
            "awaiting_admin_edit_first_name": int(state.awaiting_admin_edit_first_name),
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO student_sessions (
                    user_id, chat_id, current_test, current_index, current_question_id, current_question_message_id,
                    pending_multi_answers, matching_pairs, matching_selected_left, shuffled_options, shuffled_matching_left, shuffled_matching_right, current_test_topic_id, current_test_score, current_test_started_at,
                    current_test_duration_seconds, selected_topic_ids, topic_stats, awaiting_name, awaiting_question,
                    awaiting_docx_import, awaiting_docx_topic_id, awaiting_topic_action, topic_action_mode,
                    topic_action_source, awaiting_delete_action, delete_action_mode, delete_action_source,
                    admin_edit_target_user_id, awaiting_admin_edit_last_name, awaiting_admin_edit_first_name, updated_at
                ) VALUES (
                    :user_id, :chat_id, :current_test, :current_index, :current_question_id, :current_question_message_id,
                    :pending_multi_answers, :matching_pairs, :matching_selected_left, :shuffled_options, :shuffled_matching_left, :shuffled_matching_right, :current_test_topic_id, :current_test_score, :current_test_started_at,
                    :current_test_duration_seconds, :selected_topic_ids, :topic_stats, :awaiting_name, :awaiting_question,
                    :awaiting_docx_import, :awaiting_docx_topic_id, :awaiting_topic_action, :topic_action_mode,
                    :topic_action_source, :awaiting_delete_action, :delete_action_mode, :delete_action_source,
                    :admin_edit_target_user_id, :awaiting_admin_edit_last_name, :awaiting_admin_edit_first_name, CURRENT_TIMESTAMP
                )
                ON CONFLICT(user_id) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    current_test=excluded.current_test,
                    current_index=excluded.current_index,
                    current_question_id=excluded.current_question_id,
                    current_question_message_id=excluded.current_question_message_id,
                    pending_multi_answers=excluded.pending_multi_answers,
                    matching_pairs=excluded.matching_pairs,
                    matching_selected_left=excluded.matching_selected_left,
                    shuffled_options=excluded.shuffled_options,
                    shuffled_matching_left=excluded.shuffled_matching_left,
                    shuffled_matching_right=excluded.shuffled_matching_right,
                    current_test_topic_id=excluded.current_test_topic_id,
                    current_test_score=excluded.current_test_score,
                    current_test_started_at=excluded.current_test_started_at,
                    current_test_duration_seconds=excluded.current_test_duration_seconds,
                    selected_topic_ids=excluded.selected_topic_ids,
                    topic_stats=excluded.topic_stats,
                    awaiting_name=excluded.awaiting_name,
                    awaiting_question=excluded.awaiting_question,
                    awaiting_docx_import=excluded.awaiting_docx_import,
                    awaiting_docx_topic_id=excluded.awaiting_docx_topic_id,
                    awaiting_topic_action=excluded.awaiting_topic_action,
                    topic_action_mode=excluded.topic_action_mode,
                    topic_action_source=excluded.topic_action_source,
                    awaiting_delete_action=excluded.awaiting_delete_action,
                    delete_action_mode=excluded.delete_action_mode,
                    delete_action_source=excluded.delete_action_source,
                    admin_edit_target_user_id=excluded.admin_edit_target_user_id,
                    awaiting_admin_edit_last_name=excluded.awaiting_admin_edit_last_name,
                    awaiting_admin_edit_first_name=excluded.awaiting_admin_edit_first_name,
                    updated_at=CURRENT_TIMESTAMP
                """,
                payload,
            )
            conn.commit()

    def get_last_activity_at(self, user_id: int) -> Optional[str]:
        """
        Returns student_sessions.updated_at as string or None.
        Safe fallback for missing column/rows.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "SELECT updated_at FROM student_sessions WHERE user_id = ?",
                    (user_id,),
                )
                row = cursor.fetchone()
                if not row:
                    return None
                value = row[0]
                if value in (None, ""):
                    return None
                return str(value)
        except sqlite3.Error:
            return None

    def get_updated_at_at(self, user_id: int) -> Optional[str]:
        # compatibility alias
        return self.get_last_activity_at(user_id)

    def delete_student(self, user_id: int):
        with self._connect() as conn:
            conn.execute("DELETE FROM student_sessions WHERE user_id = ?", (user_id,))
            conn.commit()


class BotApi:
    def __init__(self, token: str):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"

    def request(self, method: str, payload: Optional[dict] = None):
        url = f"{self.base_url}/{method}"
        data = None
        headers = {}
        if payload is not None:
            data = urllib.parse.urlencode(payload, doseq=True).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
            if not result.get("ok"):
                raise RuntimeError(f"Telegram API error: {result}")
            return result["result"]

    def get_updates(self, offset: Optional[int] = None):
        payload = {"timeout": 20}
        if offset is not None:
            payload["offset"] = offset
        return self.request("getUpdates", payload)

    def send_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None):
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        return self.request("sendMessage", payload)

    def answer_callback_query(self, callback_query_id: str, text: str = ""):
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return self.request("answerCallbackQuery", payload)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: Optional[dict] = None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            return self.request("editMessageText", payload)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore")
            except Exception:
                body = ""
            if exc.code == 400 and "message is not modified" in body.lower():
                return None
            raise RuntimeError(f"Telegram API HTTP {exc.code}: {body or exc}") from exc

    def send_photo(
        self,
        chat_id: int,
        photo_path: str,
        caption: Optional[str] = None,
        reply_markup: Optional[dict] = None,
    ):
        """
        Telegram sendPhoto via multipart/form-data (no dependency on requests).

        Contracts:
        - photo_path must exist on disk
        - caption/reply_markup are optional
        """
        path = Path(photo_path)
        if not path.exists():
            raise FileNotFoundError(f"Photo not found: {photo_path}")

        ext = path.suffix.lower().lstrip(".")
        mime = "application/octet-stream"
        if ext == "png":
            mime = "image/png"
        elif ext in {"jpg", "jpeg"}:
            mime = "image/jpeg"
        elif ext == "gif":
            mime = "image/gif"
        elif ext == "webp":
            mime = "image/webp"

        filename = path.name
        photo_bytes = path.read_bytes()

        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
        url = f"{self.base_url}/sendPhoto"

        def part_text(name: str, value: str) -> bytes:
            return (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")

        body = bytearray()
        body += part_text("chat_id", str(chat_id))

        body += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        body += photo_bytes
        body += b"\r\n"

        if caption is not None:
            body += part_text("caption", str(caption))

        if reply_markup is not None:
            body += part_text("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

        body += f"--{boundary}--\r\n".encode("utf-8")

        req = urllib.request.Request(
            url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
            if not result.get("ok"):
                raise RuntimeError(f"Telegram API error: {result}")
            return result["result"]


class QuizBot:
    def __init__(self):
        self.token = self._load_token()
        if not self.token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable or token.txt file is required")
        self.admin_user_ids = self._load_admin_ids()
        self.students_store = JsonStore(STUDENTS_FILE, {})
        self.questions_store = JsonStore(QUESTIONS_FILE, [])
        self.state_store = JsonStore(STATE_FILE, {"test_duration_seconds": DEFAULT_TEST_DURATION_SECONDS})
        self.topics_store = JsonStore(TOPICS_FILE, [])
        self.results_store = ResultsStore(RESULTS_DB_FILE)
        self.sessions_store = SessionStore(SESSIONS_DB_FILE)
        self.stats_service = StatsService(
            results_store=self.results_store,
            sessions_store=self.sessions_store,
            topic_name_fn=lambda topic_id: self._topic_name(topic_id),
            default_test_length=DEFAULT_TEST_LENGTH,
        )
        self.api = BotApi(self.token)
        self.students: Dict[str, StudentState] = {}
        self.questions: List[Question] = []
        self.topics: List[Topic] = []

        # Tombstones + reminders state: persisted in data/state.json.
        raw_state = self.state_store.load()

        admin_chat_ids_raw = raw_state.get("admin_chat_ids", {})
        self.admin_chat_ids: Dict[str, int] = {}
        if isinstance(admin_chat_ids_raw, dict):
            for k, v in admin_chat_ids_raw.items():
                try:
                    self.admin_chat_ids[str(int(k))] = int(v)
                except (TypeError, ValueError):
                    continue

        deleted_keys_raw = raw_state.get("deleted_student_keys", [])
        self.deleted_student_keys: Set[str] = (
            {str(k) for k in deleted_keys_raw} if isinstance(deleted_keys_raw, list) else set()
        )

        self.reminders_enabled: bool = bool(raw_state.get("reminders_enabled", False))

        reminder_times_raw = raw_state.get("reminder_times", [])
        if isinstance(reminder_times_raw, list):
            self.reminder_times: List[str] = [str(x).strip() for x in reminder_times_raw if str(x).strip()]
        else:
            self.reminder_times = []

        reminder_last_sent_raw = raw_state.get("reminder_last_sent_by_time", {})
        self.reminder_last_sent_by_time: Dict[str, str] = (
            {str(k): str(v) for k, v in reminder_last_sent_raw.items()}
            if isinstance(reminder_last_sent_raw, dict)
            else {}
        )

        reminder_disabled_raw = raw_state.get("reminder_disabled_student_keys", [])
        self.reminder_disabled_student_keys: Set[str] = (
            {str(k) for k in reminder_disabled_raw} if isinstance(reminder_disabled_raw, list) else set()
        )

        # Admin helper: when admin clicks “Налаштувати час(и)”, we accept next plain text message as
        # comma-separated times (e.g. 22:15,22:30) and persist them.
        self.awaiting_remindertimes_admin_user_ids: Set[int] = set()

        self.test_duration_seconds = self._load_test_duration_seconds()
        self._load_data()

    def _load_token(self) -> str:
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if token:
            return token
        token_file = BASE_DIR / "token.txt"
        return token_file.read_text(encoding="utf-8").strip() if token_file.exists() else ""

    def _load_admin_ids(self) -> Set[int]:
        if not ADMINS_FILE.exists():
            return set()
        raw = JsonStore(ADMINS_FILE, {"admin_user_ids": []}).load()
        return {int(user_id) for user_id in raw.get("admin_user_ids", [])}

    def _load_test_duration_seconds(self) -> int:
        raw = self.state_store.load()
        value = raw.get("test_duration_seconds")
        if value is None and "test_duration_minutes" in raw:
            value = int(raw.get("test_duration_minutes", 10)) * 60
        try:
            return max(10, int(value) if value is not None else DEFAULT_TEST_DURATION_SECONDS)
        except (TypeError, ValueError):
            return DEFAULT_TEST_DURATION_SECONDS


    def _persist_state(self):
        # Merge with what is already stored on disk to avoid losing tombstones.
        # This is important because different actions can call _persist_state()
        # at different times.
        try:
            existing = self.state_store.load() or {}
        except Exception:
            existing = {}

        existing_deleted = existing.get("deleted_student_keys", [])
        existing_set: Set[str] = (
            {str(k) for k in existing_deleted} if isinstance(existing_deleted, list) else set()
        )

        current_deleted = getattr(self, "deleted_student_keys", set())
        current_set: Set[str] = (
            {str(k) for k in current_deleted} if isinstance(current_deleted, (set, list)) else set()
        )

        # Don’t “resurrect” tombstones for students that are still approved.
        # This prevents reminders from polluting the admin list via deleted_student_keys.
        students_raw = self.students_store.load()
        approved_user_ids: Set[str] = set()
        if isinstance(students_raw, dict):
            for _key, row in students_raw.items():
                if not isinstance(row, dict):
                    continue
                if row.get("status") == "approved":
                    uid = row.get("user_id", _key)
                    try:
                        approved_user_ids.add(str(int(uid)))
                    except (TypeError, ValueError):
                        continue

        valid_existing = existing_set - approved_user_ids
        valid_current = current_set - approved_user_ids
        merged = sorted(valid_existing | valid_current)

        reminders_enabled = bool(getattr(self, "reminders_enabled", False))
        reminder_times = list(getattr(self, "reminder_times", []))
        reminder_last_sent_by_time = getattr(self, "reminder_last_sent_by_time", {})
        reminder_disabled_student_keys = sorted(
            {str(x) for x in getattr(self, "reminder_disabled_student_keys", set())}
        )

        self.state_store.save(
            {
                "test_duration_seconds": self.test_duration_seconds,
                "deleted_student_keys": merged,
                "reminders_enabled": reminders_enabled,
                "reminder_times": reminder_times,
                "reminder_last_sent_by_time": dict(reminder_last_sent_by_time),
                "reminder_disabled_student_keys": reminder_disabled_student_keys,
                "admin_chat_ids": {str(k): int(v) for k, v in getattr(self, "admin_chat_ids", {}).items()},
            }
        )

    # --- Reminders (admin-controlled) ---

    def _now_kyiv(self) -> datetime.datetime:
        if ZoneInfo is not None:
            try:
                return datetime.datetime.now(ZoneInfo("Europe/Kyiv"))
            except Exception:
                pass
        return datetime.datetime.now()

    def _local_date_key(self) -> str:
        return self._now_kyiv().date().isoformat()

    def _normalize_hhmm(self, value: str) -> Optional[str]:
        cleaned = str(value).strip()
        m = re.match(r"^(\d{1,2}):(\d{2})$", cleaned)
        if not m:
            return None
        hh = int(m.group(1))
        mm = int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        return f"{hh:02d}:{mm:02d}"

    def _should_send_reminder(self, reminder_time_hhmm: str) -> bool:
        if not self.reminders_enabled:
            return False

        norm = self._normalize_hhmm(reminder_time_hhmm)
        if not norm:
            return False

        now = self._now_kyiv()
        hh, mm = map(int, norm.split(":"))
        now_minutes = now.hour * 60 + now.minute
        target_minutes = hh * 60 + mm
        if not (0 <= (now_minutes - target_minutes) <= 5):
            return False

        last_sent_date = self.reminder_last_sent_by_time.get(norm)
        return last_sent_date != self._local_date_key()

    def _check_and_send_reminders(self):
        if not self.reminders_enabled:
            return

        for reminder_time_raw in list(self.reminder_times):
            norm = self._normalize_hhmm(reminder_time_raw)
            if not norm:
                continue
            if not self._should_send_reminder(norm):
                continue

            self._send_reminder_to_all_students(reminder_time_hhmm=norm)
            self.reminder_last_sent_by_time[norm] = self._local_date_key()
            self._persist_state()

    def _send_reminder_to_all_students(self, reminder_time_hhmm: str):
        # Recipients contract:
        # - recipients are taken ONLY from data/students.json (not sessions/db)
        # - status == "approved"
        # - chat_id exists
        students_raw = self.students_store.load()
        if not isinstance(students_raw, dict):
            return

        recipients: List[Tuple[int, int]] = []
        for _key, row in students_raw.items():
            if not isinstance(row, dict):
                continue
            status = row.get("status")
            if status != "approved":
                continue
            chat_id = row.get("chat_id")
            user_id = row.get("user_id", _key)
            try:
                user_id_int = int(user_id)
                chat_id_int = int(chat_id) if chat_id is not None else None
            except (TypeError, ValueError):
                continue
            if chat_id_int is None:
                continue
            recipients.append((user_id_int, chat_id_int))

        # We persist reminder-disabled keys as strings in state.json.
        old_disabled_user_ids: Set[str] = set(self.reminder_disabled_student_keys)

        disabled_user_ids: Set[str] = set()
        success_user_ids: Set[str] = set()

        text = f"⏰ Не забудь пройти тести!"

        for user_id_int, chat_id_int in recipients:
            user_id_str = str(user_id_int)
            if user_id_str in old_disabled_user_ids:
                continue
            try:
                self.api.send_message(chat_id_int, text)
                success_user_ids.add(user_id_str)
            except RuntimeError as exc:
                msg = str(exc)
                if "chat not found" in msg.lower():
                    disabled_user_ids.add(user_id_str)
            except urllib.error.HTTPError as exc:
                # urlopen can raise HTTPError before our BotApi parses the JSON payload.
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="ignore")
                except Exception:
                    body = ""
                combined = f"{exc} {body}".lower()
                if "chat not found" in combined:
                    disabled_user_ids.add(user_id_str)
            except Exception:
                # Don’t crash the bot on reminder send failures.
                pass

        # Variant 3 recovery update:
        # new_disabled = (old_disabled ∪ disabled_user_ids) - (old_disabled ∩ success_user_ids)
        new_disabled = (old_disabled_user_ids | disabled_user_ids) - (old_disabled_user_ids & success_user_ids)
        if new_disabled != old_disabled_user_ids:
            self.reminder_disabled_student_keys = new_disabled
            self._persist_state()

    # Cleanup: do not let tombstones pollute admin "deleted" filtering for approved students.
    def _cleanup_deleted_student_keys_tombstones(self):
        students_raw = self.students_store.load()
        approved_user_ids: Set[str] = set()

        if isinstance(students_raw, dict):
            for _key, row in students_raw.items():
                if not isinstance(row, dict):
                    continue
                if row.get("status") == "approved":
                    uid = row.get("user_id", _key)
                    try:
                        approved_user_ids.add(str(int(uid)))
                    except (TypeError, ValueError):
                        continue

        if not approved_user_ids:
            return

        before = set(self.deleted_student_keys)
        self.deleted_student_keys = set(self.deleted_student_keys) - (self.deleted_student_keys & approved_user_ids)
        if self.deleted_student_keys != before:
            self._persist_state()

    def _migrate_topics_payload(self, raw) -> List[Topic]:
        topics: List[Topic] = []
        if isinstance(raw, list):
            for index, item in enumerate(raw):
                if isinstance(item, dict):
                    topic_id = str(item.get("id", "")).strip()
                    name = str(item.get("name", "")).strip()
                    if topic_id and name:
                        topics.append(
                            Topic(
                                id=topic_id,
                                name=name,
                                order=int(item.get("order", index)),
                                active=bool(item.get("active", True)),
                            )
                        )
                else:
                    name = str(item).strip()
                    if name:
                        topic_id = self._slugify_topic_id(name)
                        topics.append(Topic(id=topic_id, name=name, order=index, active=True))
        return topics

    def _migrate_question_payload(self, raw) -> List[Question]:
        questions: List[Question] = []
        if not isinstance(raw, list):
            return questions
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            topic_id = str(item.get("topic_id", "")).strip()
            if not topic_id:
                legacy_topic = str(item.get("topic", "")).strip()
                topic = self._find_topic_by_name(legacy_topic) if legacy_topic else None
                topic_id = topic.id if topic else ""
            if not topic_id:
                continue
            questions.append(
                Question(
                    id=str(item.get("id", "")).strip() or f"legacy-{index + 1}",
                    topic_id=topic_id,
                    type=str(item.get("type", "single")).strip() or "single",
                    question=str(item.get("question", "")).strip(),
                    options=[str(option).strip() for option in item.get("options", []) if str(option).strip()],
                    answer=[int(answer) for answer in item.get("answer", []) if isinstance(answer, int) or str(answer).isdigit()],
                    explanation=str(item.get("explanation", "")).strip(),
                )
            )
        return questions

    def _topic_by_name_or_create(self, name: str) -> Topic:
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Topic name is required")
        found = self._find_topic_by_name(cleaned)
        if found:
            return found
        topic_id = self._slugify_topic_id(cleaned)
        while self._topic_by_id(topic_id):
            topic_id = f"{topic_id}-{random.randint(100, 999)}"
        topic = Topic(id=topic_id, name=cleaned, order=len(self.topics), active=True)
        self.topics.append(topic)
        return topic

    def _slugify_topic_id(self, name: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9а-яА-ЯіїєґІЇЄҐ]+", "-", name.strip().lower()).strip("-")
        return slug or f"topic-{random.randint(1000, 9999)}"

    def _topic_ref(self, topic_id: str) -> str:
        """
        Short deterministic reference for topic_id so Telegram callback_data stays within limits.
        """
        digest = hashlib.sha1(topic_id.encode("utf-8")).hexdigest()
        return digest[:10]

    def _topic_id_from_ref(self, topic_ref: str) -> Optional[str]:
        """
        Resolve a short topic_ref back to full topic_id by scanning active topics.
        """
        for topic in self.topics:
            if self._topic_ref(topic.id) == topic_ref:
                return topic.id
        return None

    def _resolve_topic_id(self, topic_id_or_ref: str) -> Optional[str]:
        """
        Accept either full topic_id (legacy/other flows) or short topic ref
        (admin inline callbacks) and always return full topic_id.
        """
        if self._topic_by_id(topic_id_or_ref):
            return topic_id_or_ref
        return self._topic_id_from_ref(topic_id_or_ref)

    def _load_topics(self) -> List[Topic]:
        raw = self.topics_store.load()
        topics: List[Topic] = []
        if isinstance(raw, list):
            for index, item in enumerate(raw):
                if isinstance(item, dict):
                    topic_id = str(item.get("id", "")).strip()
                    name = str(item.get("name", "")).strip()
                    if topic_id and name:
                        topics.append(Topic(id=topic_id, name=name, order=int(item.get("order", index)), active=bool(item.get("active", True))))
                else:
                    name = str(item).strip()
                    if name:
                        topic_id = self._slugify_topic_id(name)
                        topics.append(Topic(id=topic_id, name=name, order=index, active=True))
        return sorted(topics, key=lambda item: (item.order, item.name.lower()))

    def _save_topics(self, topics: List[Topic]):
        cleaned = []
        for index, topic in enumerate(sorted(topics, key=lambda item: (item.order, item.name.lower()))):
            cleaned.append({"id": topic.id, "name": topic.name, "order": index, "active": topic.active})
        self.topics_store.save(cleaned)
        self.topics = [Topic(**item) for item in cleaned]

    def _topic_by_id(self, topic_id: str) -> Optional[Topic]:
        for topic in self.topics:
            if topic.id == topic_id:
                return topic
        return None

    def _topic_name(self, topic_id: str) -> str:
        topic = self._topic_by_id(topic_id)
        return topic.name if topic else topic_id

    def _visible_topics(self) -> List[Topic]:
        return [topic for topic in self.topics if topic.active]

    def _extract_docx_text(self, path: Path) -> str:
        with zipfile.ZipFile(path) as archive:
            document_xml = archive.read("word/document.xml")
        root = ET.fromstring(document_xml)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = []
        for paragraph in root.findall(".//w:p", ns):
            texts = [node.text for node in paragraph.findall(".//w:t", ns) if node.text]
            if texts:
                paragraphs.append("".join(texts).strip())
        return "\n".join(line for line in paragraphs if line)

    def _extract_docx_text_with_images(self, path: Path) -> Tuple[str, Dict[int, dict]]:
        """
        Extracts:
        - human-readable paragraph text from word/document.xml (w:t)
        - inline images referenced by w:drawing/a:blip r:embed

        Saves images to:
          data/docx_images/<docx_sha256>/img_<n>.<ext>

        Returns:
        - extracted text where each image is represented as token [[IMG<n>]]
        - images_by_marker mapping n -> {"path": ..., "position": "top", "caption": ...}
        """
        docx_sha = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        images_dir = DATA_DIR / "docx_images" / docx_sha
        images_dir.mkdir(parents=True, exist_ok=True)

        images_by_marker: Dict[int, dict] = {}
        rid_to_marker: Dict[str, int] = {}

        with zipfile.ZipFile(path) as archive:
            document_xml = archive.read("word/document.xml")

            rels_path = "word/_rels/document.xml.rels"
            rels_map: Dict[str, str] = {}
            if rels_path in archive.namelist():
                rels_xml = archive.read(rels_path)
                rel_root = ET.fromstring(rels_xml)
                for rel in rel_root.findall(".//{*}Relationship"):
                    rid = rel.get("Id")
                    target = rel.get("Target")
                    if not rid or not target:
                        continue
                    rels_map[rid] = target

            root = ET.fromstring(document_xml)
            ns = {
                "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
                "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
                "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            }

            marker_replacements = []
            paragraphs: List[str] = []
            marker_count = 0

            # Each w:p becomes one line in our extracted text.
            for paragraph in root.findall(".//w:p", ns):
                text_nodes = [
                    node.text
                    for node in paragraph.findall(".//w:t", ns)
                    if node is not None and node.text
                ]
                paragraph_text = "".join(text_nodes).strip()

                # Find all embedded images in this paragraph.
                blips = paragraph.findall(".//a:blip", ns)
                markers_in_paragraph: List[str] = []

                for blip in blips:
                    # Check both r:embed and r:id for broader compatibility
                    embed_rid = blip.get(f"{{{ns['r']}}}embed") or blip.get(f"{{{ns['r']}}}id")
                    if not embed_rid:
                        continue

                    if embed_rid not in rid_to_marker:
                        target = rels_map.get(embed_rid)
                        if not target:
                            continue

                        # target usually like "media/image1.png"
                        target_name = target.split("/")[-1]
                        ext = Path(target_name).suffix.lower() or ".png"
                        if ext and ext != "":
                            pass
                        else:
                            ext = ".png"

                        marker_id = marker_count
                        marker_count += 1
                        rid_to_marker[embed_rid] = marker_id

                        archive_names = set(archive.namelist())
                        clean_target = target.lstrip("/")
                        media_candidates = [
                            clean_target,
                            f"word/{clean_target}",
                            f"word/media/{target_name}",
                            f"word/{target_name}",
                        ]
                        media_path = next((cand for cand in media_candidates if cand in archive_names), None)
                        if media_path is None:
                            continue
                        img_bytes = archive.read(media_path)

                        saved_path = images_dir / f"img_{marker_id}{ext}"
                        saved_path.write_bytes(img_bytes)

                        images_by_marker[marker_id] = {
                            # Store path relative to DATA_DIR in POSIX format for portability
                            "path": saved_path.relative_to(DATA_DIR).as_posix(),
                            "position": "top",
                            "caption": None,
                        }

                    markers_in_paragraph.append(f"[[IMG{rid_to_marker[embed_rid]}]]")

                if paragraph_text and markers_in_paragraph:
                    paragraphs.append(f"{paragraph_text} {' '.join(markers_in_paragraph)}".strip())
                elif markers_in_paragraph:
                    paragraphs.append(" ".join(markers_in_paragraph).strip())
                elif paragraph_text:
                    paragraphs.append(paragraph_text)

        extracted_text = "\n".join(line for line in paragraphs if line)
        return extracted_text, images_by_marker

    def _parse_docx_questions(
        self,
        text: str,
        topic_id: str,
        images_by_marker: Optional[Dict[int, dict]] = None,
    ) -> List[Question]:
        def normalize(line: str) -> str:
            cleaned = (
                line.replace("\u00ad", "")
                .replace("—", "-")
                .replace("\u00a0", " ")
                .replace("\u200b", "")
                .replace("\ufeff", "")
            )
            return re.sub(r"\s+", " ", cleaned).strip()

        raw_lines = [normalize(line) for line in text.splitlines()]
        lines = [line for line in raw_lines if line]
        questions: List[Question] = []
        current: Optional[Dict[str, object]] = None
        active_topic_id = topic_id
        q_pat = re.compile(r"^(?:Завдання|Питання|№)\s*(\d+)?[.:)]?\s*(.*)$", re.IGNORECASE)
        o_pat = re.compile(r"^(?:[-*•]|\(?\d+\)?|[A-Za-zА-Яа-я]\s*[\).:]|\d+\s*[\).:]|\d+\s*[\-:])\s*(.*)$")
        a_pat = re.compile(r"^(?:Відповідь|Answer|Correct answer)\s*[:\-]?\s*(.*)$", re.IGNORECASE)
        t_pat = re.compile(r"^(?:Тема|Topic)\s*[:\-]?\s*(.*)$", re.IGNORECASE)
        x_pat = re.compile(r"^(?:Тип|Type)\s*[:\-]?\s*(.*)$", re.IGNORECASE)
        e_pat = re.compile(r"^(?:Пояснення|Explanation)\s*[:\-]?\s*(.*)$", re.IGNORECASE)

        def parse_answer_indices(answer_text: str) -> List[int]:
            numbers = [int(item) for item in re.findall(r"\d+", normalize(answer_text))]
            return [num - 1 for num in numbers if num >= 1]

        def parse_matching_answer(answer_text: str) -> List[int]:
            normalized = normalize(answer_text).lower().replace(" ", "")
            matches = re.findall(r"(\d+)\s*[-=:]?\s*([a-zа-яіїєґ]|\d+)", normalized)
            if not matches:
                return []

            alphabet = "abcdefghijklmnopqrstuvwxyzабвгдеєжзиіїйклмнопрстуфхцчшщьюя"
            mapped: Dict[int, int] = {}
            for left_raw, right_raw in matches:
                left = int(left_raw) - 1
                if right_raw.isdigit():
                    right = int(right_raw) - 1
                else:
                    normalized_letter = "г" if right_raw == "ґ" else right_raw
                    right = alphabet.find(normalized_letter)
                    if right >= 26:
                        right -= 26
                if left >= 0 and right >= 0:
                    mapped[left] = right
            return [mapped[index] for index in sorted(mapped)]

        def parse_question_type(raw_type: str) -> str:
            cleaned = raw_type.strip().lower()
            if cleaned in {"single", "one", "одна", "один"}:
                return "single"
            if cleaned in {"multi", "multiple", "many", "кілька", "many-choice"}:
                return "multi"
            if cleaned in {"matching", "match", "зіставлення"}:
                return "matching"
            if cleaned in {"text", "free", "open", "open-ended", "відкрите"}:
                return "text"
            return cleaned or "single"

        # Buffer for images that appear BEFORE any question (current is None).
        pending_images: List[dict] = []

        def attach_pending_images(target: Dict[str, object]):
            """Attach buffered pending images to a newly created question dict."""
            nonlocal pending_images
            if not pending_images:
                return
            # Pick the best image (prefer "top" position).
            best_img = pending_images[0]
            for img in pending_images[1:]:
                if str(img.get("position", "")).strip().lower() == "top":
                    best_img = img
                    break
            target["image"] = best_img
            pending_images = []

        def flush():
            nonlocal current
            nonlocal pending_images
            if not current:
                return
            question_text = str(current.get("question", "")).strip()
            options = [str(option).strip() for option in current.get("options", []) if str(option).strip()]
            answer = [int(index) for index in current.get("answer", []) if isinstance(index, int) and index >= 0]
            current_topic = str(current.get("topic_id", active_topic_id)).strip() or active_topic_id
            question_type = str(current.get("type", "single")).strip() or "single"
            if question_text and current_topic:
                questions.append(
                    Question(
                        id=str(uuid.uuid4()),
                        topic_id=current_topic,
                        type=question_type,
                        question=question_text,
                        options=options,
                        answer=answer,
                        explanation=str(current.get("explanation", "")),
                        image=current.get("image"),  # preserve any already-attached image
                    )
                )
            current = None

        for line in lines:
            # 1. Parse and extract images from the line first
            line_images = []
            if images_by_marker and "[[IMG" in line:
                marker_ids = [int(x) for x in re.findall(r"\[\[IMG(\d+)\]\]", line)]
                line = re.sub(r"\[\[IMG\d+\]\]", "", line).strip()

                for marker_id in marker_ids:
                    # Support lookup by both int and string key for safety
                    new_img = images_by_marker.get(marker_id) or images_by_marker.get(str(marker_id))
                    if isinstance(new_img, dict):
                        line_images.append(new_img)

            # 2. Check for topic line
            if (m := t_pat.match(line)):
                name = m.group(1).strip()
                topic = self._find_topic_by_name(name)
                if topic:
                    active_topic_id = topic.id
                continue

            # 3. Check for new question match
            match = q_pat.match(line)
            if match:
                flush()
                current = {
                    "id": str(uuid.uuid4()),
                    "topic_id": active_topic_id,
                    "type": "single",
                    "question": match.group(2).strip(),
                    "options": [],
                    "answer": [],
                    "explanation": "",
                }
                # Attach images found on this new question line
                pending_images.extend(line_images)
                attach_pending_images(current)
                
                if not line:
                    continue
                continue

            # 4. If it's not a new question, attach line images to current active question or buffer them
            if line_images:
                is_current_done = False
                if current is not None:
                    if current.get("options") or current.get("answer") or current.get("explanation"):
                        is_current_done = True

                if current is not None and not is_current_done:
                    for new_img in line_images:
                        old_img = current.get("image")
                        old_pos = (
                            str(old_img.get("position", "")).strip().lower() if isinstance(old_img, dict) else ""
                        )
                        new_pos = str(new_img.get("position", "")).strip().lower()

                        if old_pos != "top" and new_pos == "top":
                            current["image"] = new_img
                        elif not isinstance(old_img, dict) or old_pos != "top":
                            current["image"] = new_img
                else:
                    pending_images.extend(line_images)

            if not line:
                continue

            if current is None:
                continue

            # Пропускаємо заголовки колонок у matching-питаннях
            if re.match(r"^(Лівий стовпець|Права колонка|Ліва колонка|Відповідність)[\s:]*", line, re.IGNORECASE):
                continue

            if (m := x_pat.match(line)):
                current["type"] = parse_question_type(m.group(1))
                continue

            if (m := a_pat.match(line)):
                answer_text = m.group(1).strip()
                question_type = str(current.get("type", "single")).strip().lower()
                if question_type in {"match", "matching"}:
                    parsed = parse_matching_answer(answer_text)
                else:
                    parsed = parse_answer_indices(answer_text)
                if parsed:
                    current["answer"] = parsed
                continue

            if (m := e_pat.match(line)):
                current["explanation"] = m.group(1).strip()
                continue

            if (m := o_pat.match(line)):
                opt = m.group(1).strip()
                if opt:
                    if str(current.get("type", "single")).strip().lower() == "matching":
                        opt = re.sub(r"^[a-zа-яіїєґ]\s*[\).:-]\s*", "", opt, flags=re.IGNORECASE)
                        opt = re.sub(r"^\d+\s*[\).:-]\s*", "", opt)
                    current["options"].append(opt)
                continue

            numbered_option = re.match(r"^\s*(\d+)\s*[\)\.\:\-]\s*(.+)$", line)
            if numbered_option and str(current.get("type", "single")).strip().lower() in {"single", "multi"}:
                current["options"].append(numbered_option.group(2).strip())
                continue

            if str(current.get("type", "single")).strip().lower() in {"single", "multi"}:
                fallback_opt = re.match(r"^\s*(\d+)\s*[\).:-]\s*(.+)$", line)
                if fallback_opt:
                    current["options"].append(fallback_opt.group(2).strip())
                    continue

            if not current["question"]:
                current["question"] = line
            else:
                question_type = str(current.get("type", "single")).strip().lower()
                option_like = re.match(r"^(?:[-*•]|\(?\d+\)?|[A-Za-zА-Яа-я]\s*[\).:]|\d+\s*[\).:])\s*(.+)$", line)
                if question_type in {"single", "multi", "matching"} and option_like:
                    current["options"].append(option_like.group(1).strip())
                elif question_type == "text":
                    current["explanation"] = f"{current['explanation']} {line}".strip()
                elif not current["options"]:
                    current["options"] = [part.strip() for part in line.split("|") if part.strip()]
                else:
                    current["explanation"] = f"{current['explanation']} {line}".strip()

        flush()
        return questions

    def _find_docx_source(self) -> Optional[Path]:
        if DOCX_FILE.exists():
            return DOCX_FILE
        docx_files = sorted(path for path in BASE_DIR.glob("*.docx") if path.is_file() and not path.name.startswith("~$"))
        return docx_files[0] if docx_files else None

    def _dedupe_question_id(self, question_id: str, existing_ids: Set[str]) -> str:
        base_id = question_id.strip() or str(uuid.uuid4())
        if base_id not in existing_ids:
            return base_id
        return str(uuid.uuid4())

    def _load_questions_from_docx(self) -> List[Question]:
        return []

    # This method extracts text and images from a DOCX and parses them into Question objects.
    # It was previously missing or incorrectly defined, leading to AttributeError.
    def _load_questions_from_uploaded_docx(self, path: Path, topic_id: str = "") -> List[Question]:
        extracted_text, images_by_marker = self._extract_docx_text_with_images(path)
        return self._parse_docx_questions(extracted_text, topic_id=topic_id, images_by_marker=images_by_marker)

    def _save_imported_questions(self, imported: List[Question]) -> Tuple[int, int]:
        existing_ids = {question.id for question in self.questions}
        added = 0
        duplicates = 0
        for question in imported:
            unique_id = self._dedupe_question_id(question.id, existing_ids)
            if unique_id != question.id:
                    duplicates += 1
                    question = Question(
                        id=unique_id,
                        topic_id=question.topic_id,
                        type=question.type,
                        question=question.question,
                        options=question.options,
                        answer=question.answer,
                        explanation=question.explanation,
                        image=question.image,
                    )
            if not question.topic_id:
                continue
            self.questions.append(question)
            existing_ids.add(question.id)
            added += 1
        self.questions_store.save([{"id": q.id, "topic_id": q.topic_id, "type": q.type, "question": q.question, "options": q.options, "answer": q.answer, "explanation": q.explanation, "image": q.image} for q in self.questions])
        return added, duplicates

    def _download_telegram_file(self, file_id: str) -> Optional[Path]:
        meta = self.api.request("getFile", {"file_id": file_id})
        file_path = meta.get("file_path")
        if not file_path:
            return None
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{self.token}/{file_path}", timeout=60) as response:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as handle:
                handle.write(response.read())
                return Path(handle.name)

    def _find_topic_by_name(self, name: str) -> Optional[Topic]:
        cleaned = name.strip().casefold()
        for topic in self.topics:
            if topic.name.strip().casefold() == cleaned:
                return topic
        return None

    def _ensure_default_topics(self):
        if not self.topics:
            self._save_topics(self.topics)

    def _load_data(self):
        # Cleanup reminders-related tombstone side-effects (approved students must never be hidden).
        self._cleanup_deleted_student_keys_tombstones()
        self.topics = self._migrate_topics_payload(self.topics_store.load())
        self._save_topics(self.topics)

        question_rows = self.questions_store.load()
        if isinstance(question_rows, list) and question_rows:
            self.questions = []
            for row in question_rows:
                if not isinstance(row, dict):
                    continue
                if "topic_id" in row:
                    self.questions.append(Question(**row))
                elif "topic" in row:
                    topic = self._topic_by_name_or_create(str(row.get("topic", "")).strip())
                    self.questions.append(
                        Question(
                            id=str(row.get("id", "")).strip() or f"legacy-{len(self.questions)+1}",
                            topic_id=topic.id,
                            type=str(row.get("type", "single")).strip() or "single",
                            question=str(row.get("question", "")).strip(),
                            options=[str(option).strip() for option in row.get("options", []) if str(option).strip()],
                            answer=[int(answer) for answer in row.get("answer", []) if isinstance(answer, int) or str(answer).isdigit()],
                            explanation=str(row.get("explanation", "")).strip(),
                        )
                    )
        else:
            self.questions = self._load_questions_from_docx()

        # Normalize persisted payload to always include `image` (backward compatible: missing => None).
        self.questions_store.save([{"id": q.id, "topic_id": q.topic_id, "type": q.type, "question": q.question, "options": q.options, "answer": q.answer, "explanation": q.explanation, "image": q.image} for q in self.questions])

        if self.topics and any(not topic.id for topic in self.topics):
            self.topics = [topic for topic in self.topics if topic.id]
            self._save_topics(self.topics)

        student_rows = self.students_store.load()
        session_rows = self.sessions_store.load_all()
        for key, row in student_rows.items():
            if not isinstance(row, dict):
                continue
            try:
                user_id_int = int(key)
            except (TypeError, ValueError):
                user_id_int = None
            normalized_row = dict(row)
            legacy_selected_topics = normalized_row.pop("selected_topics", None)
            legacy_current_test_topic = normalized_row.pop("current_test_topic", None)
            legacy_current_test_duration_minutes = normalized_row.pop("current_test_duration_minutes", None)
            if "selected_topic_ids" not in normalized_row and legacy_selected_topics is not None:
                normalized_row["selected_topic_ids"] = legacy_selected_topics
            if "current_test_topic_id" not in normalized_row and legacy_current_test_topic is not None:
                if legacy_current_test_topic:
                    normalized_row["current_test_topic_id"] = self._topic_id_from_menu(self._topic_by_name_or_create(str(legacy_current_test_topic)).id)
                else:
                    normalized_row["current_test_topic_id"] = None
            if "current_test_duration_seconds" not in normalized_row and legacy_current_test_duration_minutes is not None:
                normalized_row["current_test_duration_seconds"] = int(legacy_current_test_duration_minutes or 0) * 60 or None
            key = str(normalized_row.get("user_id", key))
            self.students[key] = StudentState(**normalized_row)

        for key, session in session_rows.items():
            try:
                user_id_int = int(key)
            except (TypeError, ValueError):
                user_id_int = None
            student = self.students.get(key)
            if not student:
                continue
            student.current_test = session.get("current_test", [])
            student.current_index = session.get("current_index", 0)
            student.current_question_id = session.get("current_question_id")
            student.current_question_message_id = session.get("current_question_message_id")
            student.pending_multi_answers = session.get("pending_multi_answers", [])
            student.matching_pairs = {
                int(left): int(right)
                for left, right in (session.get("matching_pairs", {}) or {}).items()
                if str(left).lstrip("-").isdigit() and str(right).lstrip("-").isdigit()
            }
            student.matching_selected_left = session.get("matching_selected_left")
            student.shuffled_options = session.get("shuffled_options", [])
            student.shuffled_matching_left = session.get("shuffled_matching_left", [])
            student.shuffled_matching_right = session.get("shuffled_matching_right", [])
            raw_current_test_topic_id = session.get("current_test_topic_id")
            normalized_current_topic_ids = (
                self._normalize_topic_ids([raw_current_test_topic_id]) if raw_current_test_topic_id else []
            )
            student.current_test_topic_id = normalized_current_topic_ids[0] if normalized_current_topic_ids else None
            student.current_test_score = session.get("current_test_score", 0)
            student.current_test_started_at = session.get("current_test_started_at")
            student.current_test_duration_seconds = session.get("current_test_duration_seconds") or self.test_duration_seconds
            student.selected_topic_ids = self._normalize_topic_ids(session.get("selected_topic_ids", student.selected_topic_ids or []))
            student.topic_stats = session.get("topic_stats", student.topic_stats or {})
            student.awaiting_name = session.get("awaiting_name", student.awaiting_name)
            student.awaiting_question = session.get("awaiting_question", student.awaiting_question)
            student.awaiting_docx_import = session.get("awaiting_docx_import", student.awaiting_docx_import)
            student.awaiting_docx_topic_id = session.get("awaiting_docx_topic_id", student.awaiting_docx_topic_id)
            student.awaiting_topic_action = session.get("awaiting_topic_action", student.awaiting_topic_action)
            student.topic_action_mode = session.get("topic_action_mode", student.topic_action_mode)
            student.topic_action_source = session.get("topic_action_source", student.topic_action_source)
            student.awaiting_delete_action = session.get("awaiting_delete_action", student.awaiting_delete_action)
            student.delete_action_mode = session.get("delete_action_mode", student.delete_action_mode)
            student.delete_action_source = session.get("delete_action_source", student.delete_action_source)

            # Admin edit-name (two-step)
            student.admin_edit_target_user_id = session.get("admin_edit_target_user_id", student.admin_edit_target_user_id)
            student.awaiting_admin_edit_last_name = session.get("awaiting_admin_edit_last_name", student.awaiting_admin_edit_last_name)
            student.awaiting_admin_edit_first_name = session.get("awaiting_admin_edit_first_name", student.awaiting_admin_edit_first_name)
        for student in self.students.values():
            student.selected_topic_ids = self._normalize_topic_ids(student.selected_topic_ids or [])
            student.matching_pairs = {
                int(left): int(right)
                for left, right in (student.matching_pairs or {}).items()
                if isinstance(left, int) or str(left).lstrip("-").isdigit()
            }
            student.matching_selected_left = int(student.matching_selected_left) if student.matching_selected_left is not None and str(student.matching_selected_left).lstrip("-").isdigit() else None
            student.shuffled_options = [int(index) for index in student.shuffled_options if isinstance(index, int) or str(index).isdigit()]
            student.shuffled_matching_left = [int(index) for index in student.shuffled_matching_left if isinstance(index, int) or str(index).isdigit()]
            student.shuffled_matching_right = [int(index) for index in student.shuffled_matching_right if isinstance(index, int) or str(index).isdigit()]
            # Keep topic_stats consistent with the normalized selected_topic_ids
            # (drop stale keys that no longer exist as topics)
            if student.topic_stats:
                student.topic_stats = {
                    topic_id: student.topic_stats.get(topic_id, {"correct": 0, "total": 0})
                    for topic_id in student.selected_topic_ids
                }
            else:
                student.topic_stats = {topic_id: {"correct": 0, "total": 0} for topic_id in student.selected_topic_ids}
            student.current_test_duration_seconds = student.current_test_duration_seconds or self.test_duration_seconds
            if student.user_id in self.admin_user_ids and student.status in {"new", "awaiting_name", "pending_approval"}:
                student.status = "approved"
                student.awaiting_name = False

        # Populate persisted admin chat ids from already-loaded student states.
        # This fixes case when admins never pressed /start after last restart.
        try:
            for admin_uid in self.admin_user_ids:
                admin_key = str(admin_uid)
                st = self.students.get(admin_key)
                if st is None:
                    continue
                if st.chat_id is not None:
                    self.admin_chat_ids[str(admin_uid)] = int(st.chat_id)
            self._persist_state()
        except Exception:
            pass

    def _persist_students(self, only_user_id: Optional[int] = None):
        payload = {}
        for key, state in self.students.items():
            # Tombstone placeholder: don't persist deleted records.
            if state.status == "deleted":
                continue

            payload[str(state.user_id)] = {
                "user_id": state.user_id,
                "chat_id": state.chat_id,
                "first_name": state.first_name,
                "last_name": state.last_name,
                "full_name": state.full_name,
                "status": state.status,
                "score": state.score,
                "total_attempts": state.total_attempts,
            }
        self.students_store.save(payload)
        if only_user_id is not None:
            target_state = self.students.get(str(only_user_id))
            if target_state is not None and target_state.status != "deleted":
                self.sessions_store.save_student(target_state)
            return
        for state in self.students.values():
            if state.status == "deleted":
                continue
            self.sessions_store.save_student(state)


    def _notify_admins(self, text: str, reply_markup: Optional[dict] = None):
        # Primary: persisted admin chat ids (survive bot restarts).
        admin_chat_ids: Set[int] = set(getattr(self, "admin_chat_ids", {}).values())

        print(f"[admin notify] start admin_chat_ids={sorted(list(admin_chat_ids))}")

        # Fallback: currently loaded in-memory student states (in case admin_chat_ids is empty).
        for state in self.students.values():
            if state.status == "deleted":
                continue
            if state.user_id in self.admin_user_ids and state.chat_id is not None:
                try:
                    admin_chat_ids.add(int(state.chat_id))
                except (TypeError, ValueError):
                    continue

        if not admin_chat_ids:
            return

        for admin_chat_id in admin_chat_ids:
            try:
                self.api.send_message(admin_chat_id, text, reply_markup=reply_markup)
            except Exception as exc:
                print(f"[admin notify] failed chat_id={admin_chat_id}: {exc}")

    def _student_key(self, user_id: int) -> str:
        return str(user_id)

    def _get_student(self, user_id: int, chat_id: int) -> StudentState:
        key = self._student_key(user_id)
        if key in getattr(self, "deleted_student_keys", set()):
            # Tombstone: don't recreate in-memory students after delete.
            # For admins, we *clear* the tombstone so they remain fully usable
            # (e.g. DOCX import + topic/question delete).
            if user_id in getattr(self, "admin_user_ids", set()):
                self.deleted_student_keys.remove(key)
                self._persist_state()
            else:
                # Use a non-empty label so admin lists/cards don't show "без імені".
                return StudentState(
                    user_id=user_id,
                    chat_id=chat_id,
                    status="deleted",
                    full_name=f"Учень {user_id}",
                )

        if key not in self.students:
            self.students[key] = StudentState(user_id=user_id, chat_id=chat_id)
            self._persist_students()

        student = self.students[key]
        student.chat_id = chat_id
        return student

    def _find_question(self, question_id: str) -> Optional[Question]:
        return next((question for question in self.questions if question.id == question_id), None)

    def _available_questions(self, topic_ids: List[str]) -> List[Question]:
        return [question for question in self.questions if question.topic_id in topic_ids]

    def _choose_question(self, topic_ids: List[str], used_ids: List[str]) -> Optional[Question]:
        available = [question for question in self.questions if question.topic_id in topic_ids and question.id not in used_ids]
        if not available:
            available = self._available_questions(topic_ids)
        return random.choice(available) if available else None

    def _build_keyboard(
        self,
        options: List[str],
        question_type: str = "single",
        selected_indexes: Optional[Set[int]] = None,
        matching_pairs: Optional[Dict[int, int]] = None,
        matching_selected_left: Optional[int] = None,
        matching_left_map: Optional[List[int]] = None,
        matching_right_map: Optional[List[int]] = None,
        compact_mode: bool = False,
    ):
        keyboard = []
        selected_indexes = selected_indexes or set()
        matching_pairs = matching_pairs or {}
        matching_left_map = matching_left_map or list(range(len(options) // 2 if question_type == "matching" else len(options)))
        matching_right_map = matching_right_map or list(range(len(options) - len(matching_left_map))) if question_type == "matching" else []

        def trim_label(text: str, max_length: int = 32) -> str:
            cleaned = re.sub(r"\s+", " ", str(text)).strip()
            return cleaned if len(cleaned) <= max_length else cleaned[: max_length - 1].rstrip() + "…"

        if question_type == "matching":
            half = len(options) // 2
            left_options = [re.sub(r"^\s*[\.\-•]+\s*", "", str(option).strip()) for option in (options[:half] if half else options)]
            right_options = [re.sub(r"^\s*[\.\-•]+\s*", "", str(option).strip()) for option in (options[half:] if half else [])]
            row_count = max(len(left_options), len(right_options))
            for index in range(row_count):
                row = []
                if index < len(left_options):
                    left_mark = "✅ " if index in matching_pairs else ("👉 " if matching_selected_left == index else "")
                    if compact_mode:
                        left_label = f"{left_mark}{index + 1}".strip()
                    else:
                        left_label = f"{left_mark}{index + 1}. {trim_label(left_options[index], 40)}"
                    row.append({"text": left_label, "callback_data": f"answer:left:{index}"})
                if index < len(right_options):
                    right_mark = "✅ " if index in matching_pairs.values() else ""
                    if compact_mode:
                        right_label = f"{right_mark}{chr(ord('a') + index)}".strip()
                    else:
                        right_label = f"{right_mark}{chr(ord('a') + index)}. {trim_label(right_options[index], 40)}"
                    row.append({"text": right_label, "callback_data": f"answer:right:{index}"})
                keyboard.append(row)
            keyboard.append([{"text": "▶️ Підтвердити вибір", "callback_data": "answer:submit"}])
            keyboard.append([{"text": "🧹 Скинути", "callback_data": "answer:reset"}])
            return {"inline_keyboard": keyboard}
        if question_type == "multi":
            for index, option in enumerate(options, start=1):
                if compact_mode:
                    label = f"{index}"
                    if (index - 1) in selected_indexes:
                        label = f"✅ {label}"
                else:
                    label = f"{index}. {trim_label(option, 34)}"
                    if (index - 1) in selected_indexes:
                        label = f"✅ {label}"
                keyboard.append([{"text": label, "callback_data": f"answer:{index-1}"}])
            keyboard.append([{"text": "▶️ Підтвердити вибір", "callback_data": "answer:submit"}])
        else:
            for index, option in enumerate(options, start=1):
                if compact_mode:
                    label = f"{index}"
                else:
                    label = f"{index}. {trim_label(option, 34)}"
                keyboard.append([{"text": label, "callback_data": f"answer:{index-1}"}])
        return {"inline_keyboard": keyboard}

    def _compact_mode_for_question(self, question: Question) -> bool:
        if question.type == "text":
            return False
        threshold = 24
        try:
            return any(len(str(opt)) > threshold for opt in (question.options or []) if opt is not None)
        except Exception:
            return False

    def _render_compact_options_text(
        self,
        question: Question,
        matching_left_map: Optional[List[int]] = None,
        matching_right_map: Optional[List[int]] = None,
    ) -> str:
        matching_left_pattern = r'^[\s\.\:\-\u2013\u2014]+\s*'
        options_pattern = r'^[\s\.\:\-\u2013\u2014\u2022•]+\s*'
        if question.type == "matching":
            half = len(question.options) // 2
            left_source = question.options[:half] if half else question.options
            right_source = question.options[half:] if half else []

            if matching_left_map is not None:
                left_options = [left_source[i] for i in matching_left_map if 0 <= i < len(left_source)]
            else:
                left_options = left_source

            if matching_right_map is not None:
                right_options = [right_source[i] for i in matching_right_map if 0 <= i < len(right_source)]
            else:
                right_options = right_source

            left_lines = "\n".join(
                    f"{i + 1}) {re.sub(matching_left_pattern, '', str(opt)).strip()}"
                for i, opt in enumerate(left_options)
            )
            right_lines = "\n".join(
                    f"{chr(ord('a') + i)}) {re.sub(options_pattern, '', str(opt)).strip()}"
                for i, opt in enumerate(right_options)
            )
            return f"Ліва колонка:\n{left_lines}\n\nПрава колонка:\n{right_lines}"
        lines = "\n".join(
                    f"{i + 1}) {re.sub(options_pattern, '', str(opt)).strip()}"
            for i, opt in enumerate(question.options or [])
        )
        return f"Варіанти:\n{lines}"

    def _get_topics(self) -> List[Topic]:
        return [topic for topic in self.topics if topic.active]

    def _topic_id_from_menu(self, topic_id: str) -> str:
        return topic_id if self._topic_by_id(topic_id) else ""

    def _normalize_topic_ids(self, topic_ids: List[str]) -> List[str]:
        """
        Normalizes a list of raw topic identifiers into valid topic_id values that:
        - exist in self.topics
        - are active
        - are unique (preserve order)
        
        Also supports legacy state where value could be stored as topic name instead of topic_id.
        """
        cleaned: List[str] = []
        if not topic_ids:
            return cleaned

        topic_by_id: Dict[str, Topic] = {t.id: t for t in self.topics}
        topic_by_name: Dict[str, Topic] = {t.name.casefold(): t for t in self.topics if t.name}

        for raw in topic_ids:
            if raw is None:
                continue
            raw_str = str(raw).strip()
            if not raw_str:
                continue

            topic = topic_by_id.get(raw_str)
            if not topic:
                topic = topic_by_name.get(raw_str.casefold())

            if topic and topic.active and topic.id not in cleaned:
                cleaned.append(topic.id)

        return cleaned

    def _add_topic(self, name: str) -> bool:
        cleaned = name.strip()
        if not cleaned:
            return False
        if self._find_topic_by_name(cleaned):
            return False
        topic_id = self._slugify_topic_id(cleaned)
        while self._topic_by_id(topic_id):
            topic_id = f"{topic_id}-{random.randint(100, 999)}"
        self.topics.append(Topic(id=topic_id, name=cleaned, order=len(self.topics), active=True))
        self._save_topics(self.topics)
        return True

    def _rename_topic(self, topic_id: str, new_name: str) -> bool:
        topic = self._topic_by_id(topic_id)
        if not topic:
            return False
        cleaned = new_name.strip()
        if not cleaned:
            return False
        topic.name = cleaned
        self._save_topics(self.topics)
        return True

    def _delete_topic(self, topic_id: str) -> int:
        topic = self._topic_by_id(topic_id)
        if not topic:
            return 0
        self.topics = [item for item in self.topics if item.id != topic_id]
        self._save_topics(self.topics)
        return 1

    def _delete_question(self, question_id: str) -> int:
        return self._delete_questions_by_filter(lambda question: question.id == question_id)

    def _delete_questions_by_filter(self, predicate) -> int:
        before = len(self.questions)
        to_delete = [q for q in self.questions if predicate(q)]
        self.questions = [question for question in self.questions if not predicate(question)]
        deleted = before - len(self.questions)
        if deleted <= 0:
            return 0

        # Clean up deleted question images
        # Build set of image paths referenced by the remaining questions to avoid deleting shared images
        remaining_image_paths = set()
        for q in self.questions:
            if isinstance(getattr(q, "image", None), dict):
                path = q.image.get("path")
                if path:
                    remaining_image_paths.add(path)

        for q in to_delete:
            if isinstance(getattr(q, "image", None), dict):
                path = q.image.get("path")
                if path and path not in remaining_image_paths:
                    full_path = DATA_DIR / str(path).replace("\\", "/")
                    try:
                        if full_path.exists():
                            full_path.unlink()
                            # If the parent directory (e.g. data/docx_images/sha) is empty, remove it too
                            parent_dir = full_path.parent
                            if parent_dir.exists() and parent_dir.name != "docx_images":
                                if not any(parent_dir.iterdir()):
                                    parent_dir.rmdir()
                    except Exception as exc:
                        print(f"Failed to delete image {full_path}: {exc}")

        self.questions_store.save([{"id": q.id, "topic_id": q.topic_id, "type": q.type, "question": q.question, "options": q.options, "answer": q.answer, "explanation": q.explanation, "image": q.image} for q in self.questions])
        return deleted

    def _delete_topic_questions(self, topic_id: str) -> int:
        return self._delete_questions_by_filter(lambda question: question.topic_id == topic_id)

    def _restore_topic(self, topic_id: str) -> bool:
        topic = self._topic_by_id(topic_id)
        if not topic:
            return False
        topic.active = True
        self._save_topics(self.topics)
        return True

    def _topic_question_count(self, topic_id: str) -> int:
        return sum(1 for question in self.questions if question.topic_id == topic_id)

    def _build_questions_keyboard(self, topic_id: Optional[str] = None):
        keyboard = []
        _ = [question for question in self.questions if topic_id is None or question.topic_id == topic_id]
        keyboard.append([{"text": "⬅️ До тем", "callback_data": "admin:topics"}])
        keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
        return {"inline_keyboard": keyboard}

    def _build_topics_keyboard(self):
        keyboard = []
        for topic in self._get_topics():
            keyboard.append([{"text": topic.name, "callback_data": f"topic:{topic.id}"}])
        keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
        return {"inline_keyboard": keyboard}

    def _build_admin_keyboard(self):
        return {"inline_keyboard": [[{"text": "👥 Учні", "callback_data": "admin:students"}], [{"text": "📊 Результати", "callback_data": "admin:results"}], [{"text": "⏱ -30 с", "callback_data": "admin:time:-30"}, {"text": "⏱ +30 с", "callback_data": "admin:time:+30"}], [{"text": "📥 Імпорт DOCX", "callback_data": "admin:importdocx"}], [{"text": "⚙️ Налаштування тем", "callback_data": "admin:topics"}]]}

    def _show_admin_topics_menu(self, chat_id: int):
        keyboard = []
        for topic in self.topics:
            if topic.active:
                keyboard.append([
                    {"text": f"✏️ {topic.name}", "callback_data": f"admin:topic:edit:{self._topic_ref(topic.id)}"},
                    {"text": "Видалити тему", "callback_data": f"admin:topic:delete:{self._topic_ref(topic.id)}"},
                    {"text": "🗑 Усі питання", "callback_data": f"admin:topic:delete_questions:{self._topic_ref(topic.id)}"},
                ])
            else:
                keyboard.append([
                    {"text": f"♻️ {topic.name} (вимкнена)", "callback_data": f"admin:topic:restore:{self._topic_ref(topic.id)}"},
                    {"text": "🗑 Видалити тему", "callback_data": f"admin:topic:purge:{self._topic_ref(topic.id)}"},
                ])
        keyboard.append([{"text": "➕ Додати тему", "callback_data": "topic:add"}])
        keyboard.append([{"text": "📥 Імпорт питань у тему", "callback_data": "admin:importdocx"}])
        keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
        self.api.send_message(chat_id, "Керування темами:", reply_markup={"inline_keyboard": keyboard})

    def _build_students_keyboard(self):
        # Modern compact ranking (Duolingo/Quizizz style)
        keyboard_rows = []
        used_stats_service = False
        try:
            students_for_ranking = {
                k: s
                for k, s in self.students.items()
                if getattr(s, "status", "new") != "deleted" and str(getattr(s, "user_id")) not in self.deleted_student_keys
            }
            ranking_payload = self.stats_service.build_students_ranking_buttons(students_for_ranking.values())
            if isinstance(ranking_payload, dict):
                keyboard_rows = ranking_payload.get("inline_keyboard", []) or []
            elif isinstance(ranking_payload, list):
                keyboard_rows = ranking_payload
            used_stats_service = True
        except Exception:
            # Fallback to legacy list (must never break admin UI)
            keyboard_rows = []
            for student in sorted(self.students.values(), key=lambda item: item.user_id):
                status_icon = (
                    "✅" if student.status == "approved" else
                    "⏳" if student.status == "pending_approval" else
                    "🚫" if student.status == "blocked" else
                    "📝"
                )
                total_tests = self.results_store.user_result_count(student.user_id)
                name_label = (
                    f"{student.full_name or 'Без імені'} | "
                    f"📚 {total_tests} | {status_icon}"
                )
                keyboard_rows.append([{"text": name_label, "callback_data": f"student:view:{student.user_id}"}])

        # StatsService.build_students_ranking_buttons() already includes main menu row.
        if not used_stats_service:
            keyboard_rows.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])

        return {"inline_keyboard": keyboard_rows}

    def _show_student_details(self, chat_id: int, student: StudentState):
        # New modern profile card
        full_name = (
            student.full_name
            or f"{student.first_name} {student.last_name}".strip()
            or str(student.user_id)
        )

        try:
            analytics = self.stats_service.compute_student_analytics(
                user_id=student.user_id,
                full_name=full_name,
                status=student.status,
            )
            text = self.stats_service.format_student_profile(analytics)
        except Exception:
            # Fallback to legacy (never break)
            total_tests = self.results_store.user_result_count(student.user_id)
            lines = [
                "📌 Карточка учня:",
                f"• Ім'я: {full_name}",
                f"• ID: {student.user_id}",
                f"• Тестів: {total_tests}",
            ]
            text = "\n".join(lines)

        keyboard = {"inline_keyboard": []}
        if student.status == "approved":
            keyboard["inline_keyboard"].append(
                [{"text": "🚫 Заблокувати", "callback_data": f"student:block:{student.user_id}"}]
            )
        elif student.status == "pending_approval":
            keyboard["inline_keyboard"].append(
                [{"text": "✅ Схвалити", "callback_data": f"student:approve:{student.user_id}"}]
            )
        elif student.status == "blocked":
            keyboard["inline_keyboard"].append(
                [{"text": "✅ Розблокувати", "callback_data": f"student:unblock:{student.user_id}"}]
            )
        keyboard["inline_keyboard"].append(
            [{"text": "✏️ Редагувати ім’я/прізвище", "callback_data": f"admin:edit_student_name:{student.user_id}"}]
        )
        keyboard["inline_keyboard"].append(
            [{"text": "🗑 Видалити учня", "callback_data": f"student:delete:{student.user_id}"}]
        )
        keyboard["inline_keyboard"].append(
            [{"text": "🏠 Головне меню", "callback_data": "main_menu"}]
        )

        self.api.send_message(chat_id, text, reply_markup=keyboard)

    def _build_post_test_keyboard(self):
        return {"inline_keyboard": [[{"text": "🔁 Пройти ще раз", "callback_data": "restart_test"}], [{"text": "⬅️ До тем", "callback_data": "back_to_topics"}], [{"text": "🏠 Головне меню", "callback_data": "main_menu"}]]}

    def _build_back_to_main_keyboard(self):
        return {"inline_keyboard": [[{"text": "🏠 Головне меню", "callback_data": "main_menu"}]]}

    def _build_import_topics_keyboard(self):
        keyboard = []
        for topic in self._get_topics():
            keyboard.append([{"text": topic.name, "callback_data": f"import_topic:{topic.id}"}])
        keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
        return {"inline_keyboard": keyboard}

    def _send_chunked_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None):
        chunks = []
        current = ""
        for line in text.split("\n"):
            if len(current) + len(line) + 1 > 3500 and current:
                chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}".strip("\n") if current else line
        if current:
            chunks.append(current)
        for index, chunk in enumerate(chunks):
            self.api.send_message(chat_id, chunk, reply_markup=reply_markup if index == len(chunks) - 1 else None)

    def _format_duration(self, total_seconds: int) -> str:
        minutes, seconds = divmod(max(0, total_seconds), 60)
        return f"{minutes} хв {seconds} с" if seconds else f"{minutes} хв"

    def _show_main_menu(self, chat_id: int, user_id: int):
        is_admin = user_id in self.admin_user_ids
        reminders_line = (
            f"Нагадування увімкнені: {', '.join(self.reminder_times)}"
            if self.reminders_enabled and self.reminder_times
            else "Нагадування вимкнені"
        )
        self.api.send_message(
            chat_id,
            f"Головне меню:\nПоточний час тесту: {self._format_duration(self.test_duration_seconds)}.\n{reminders_line}",
            reply_markup=self._build_main_menu_keyboard(is_admin),
        )

    def _build_main_menu_keyboard(self, is_admin: bool):
        keyboard = []
        if is_admin:
            keyboard.extend([
                [{"text": "👥 Учні", "callback_data": "admin:students"}],
                [{"text": "📊 Результати", "callback_data": "admin:results"}],
                [{"text": "🧠 Рейтинг найважчих питань", "callback_data": "admin:hardest"}],
                [{"text": "⏱ -30 с", "callback_data": "admin:time:-30"}, {"text": "⏱ +30 с", "callback_data": "admin:time:+30"}],
                [{"text": "🔔 Нагадування", "callback_data": "admin:reminders_menu"}],
                [{"text": "⚙️ Налаштування тем", "callback_data": "admin:topics"}],
            ])
        else:
            keyboard.append([{"text": "📌 Моя картка", "callback_data": "student:mycard"}])

        keyboard.append([{"text": "📚 Пройти Тести", "callback_data": "back_to_topics"}])
        return {"inline_keyboard": keyboard}

    def _time_is_up(self, student: StudentState) -> bool:
        return student.current_test_started_at is not None and student.current_test_duration_seconds is not None and (time.time() - float(student.current_test_started_at)) >= float(student.current_test_duration_seconds)

    def _finish_test_due_to_timeout(self, student: StudentState):
        student.current_question_id = None
        student.current_question_message_id = None
        student.current_test_topic_id = None
        student.current_test_score = 0
        student.current_test_started_at = None
        student.current_test_duration_seconds = None
        student.matching_pairs = {}
        student.matching_selected_left = None
        student.shuffled_options = []
        student.shuffled_matching_left = []
        student.shuffled_matching_right = []
        self._persist_students(only_user_id=student.user_id)
        self.api.send_message(student.chat_id, "⏰ Час тесту вийшов. Тест завершено.", reply_markup=self._build_post_test_keyboard())

    def _handle_start(self, message: dict):
        chat = message["chat"]
        user = message["from"]
        user_id = user["id"]

        # remove tombstone on /start and switch deleted->new
        key = self._student_key(user_id)
        state_dirty = False
        if key in getattr(self, "deleted_student_keys", set()):
            self.deleted_student_keys.remove(key)
            state_dirty = True
        if key in getattr(self, "reminder_disabled_student_keys", set()):
            self.reminder_disabled_student_keys.remove(key)
            state_dirty = True
        if state_dirty:
            self._persist_state()

        student = self._get_student(user_id, chat["id"])

        # Persist admin chat_id for reliable _notify_admins() after restarts.
        # (Telegram ids sometimes arrive as strings depending on serialization; normalize to int.)
        try:
            user_id_int = int(user_id)
        except (TypeError, ValueError):
            user_id_int = None

        if user_id_int is not None and user_id_int in self.admin_user_ids:
            try:
                self.admin_chat_ids[str(user_id_int)] = int(chat["id"])
                self._persist_state()
            except (TypeError, ValueError):
                pass

        # /start should reset any "awaiting ..." admin workflows,
        # so we don't end up showing stale "theme not found" messages.
        student.awaiting_docx_import = False
        student.awaiting_docx_topic_id = None
        student.awaiting_topic_action = False
        student.topic_action_mode = None
        student.topic_action_source = None
        student.awaiting_delete_action = False
        student.delete_action_mode = None
        student.delete_action_source = None
        self._persist_students()

        if student.status == "deleted":
            student.status = "new"
            self._persist_students()

        if student.status in {"new", "awaiting_name"}:
            # Restart onboarding: clear possibly stale names from previous partial state.
            student.last_name = ""
            student.first_name = ""
            student.full_name = ""

            student.awaiting_name = True
            student.status = "awaiting_name"
            self._persist_students()
            self.api.send_message(chat["id"], "Введи прізвище.")
            return
        if student.status != "approved":
            self.api.send_message(chat["id"], "Твої дані ще не схвалено адміністрацією.")
            return
        self._show_main_menu(chat["id"], user["id"])

    def _handle_text(self, message: dict):
        chat = message["chat"]
        user = message["from"]
        text = message.get("text", "").strip()
        student = self._get_student(user["id"], chat["id"])

        try:
            user_id_int = int(user["id"])
        except (TypeError, ValueError):
            user_id_int = None

        # Admin reminder times raw input (e.g. "22:15,22:30") after tapping "Налаштувати час(и)".
        if user_id_int is not None and user_id_int in getattr(self, "awaiting_remindertimes_admin_user_ids", set()):
            raw_times = [t.strip() for t in text.split(",") if t.strip()]
            normalized_times: List[str] = []
            for t in raw_times:
                norm = self._normalize_hhmm(t)
                if norm and norm not in normalized_times:
                    normalized_times.append(norm)

            if not normalized_times:
                self.api.send_message(chat["id"], "Не вдалося розпізнати час. Приклад: 22:15,22:30", reply_markup=self._build_back_to_main_keyboard())
                return

            self.reminder_times = normalized_times
            self._persist_state()

            self.awaiting_remindertimes_admin_user_ids.remove(user_id_int)
            self.api.send_message(
                chat["id"],
                f"Час нагадувань оновлено: {', '.join(self.reminder_times)}.",
                reply_markup=self._build_back_to_main_keyboard(),
            )
            return

        if text.startswith("/start"):
            self._handle_start(message)
            return

        if user_id_int is not None and user_id_int in self.admin_user_ids and student.awaiting_topic_action:
            mode = student.topic_action_mode
            source = student.topic_action_source

            if text.startswith("/"):
                self.api.send_message(chat["id"], "Команда не може бути назвою теми.", reply_markup=self._build_back_to_main_keyboard())
                return

            student.awaiting_topic_action = False
            student.topic_action_mode = None
            student.topic_action_source = None
            self._persist_students()

            if mode == "rename" and source:
                if self._rename_topic(source, text):
                    self.api.send_message(chat["id"], f"Тему перейменовано на «{text}».", reply_markup=self._build_back_to_main_keyboard())
                    self._show_admin_topics_menu(chat["id"])
                else:
                    self.api.send_message(chat["id"], "Не вдалося перейменувати тему.", reply_markup=self._build_back_to_main_keyboard())
                return

            if self._add_topic(text):
                self.api.send_message(chat["id"], f"Тему «{text}» додано.", reply_markup=self._build_back_to_main_keyboard())
                self._show_admin_topics_menu(chat["id"])
            else:
                self.api.send_message(chat["id"], "Тема вже існує або порожня.", reply_markup=self._build_back_to_main_keyboard())
            return

        if student.awaiting_docx_topic_id and user["id"] in self.admin_user_ids:
            topic = self._topic_by_id(student.awaiting_docx_topic_id)
            if not topic or not topic.active:
                self.api.send_message(chat["id"], "Тему не знайдено.")
                return
            student.awaiting_docx_import = True
            self._persist_students()
            self.api.send_message(chat["id"], "Надішли .docx файлом. Питання будуть імпортовані у вибрану тему.")
            return

        # Admin: edit student first/last name (two-step text input)
        if student.awaiting_admin_edit_last_name or student.awaiting_admin_edit_first_name:
            if user["id"] not in self.admin_user_ids:
                return

            target_id = student.admin_edit_target_user_id
            if target_id is None:
                student.awaiting_admin_edit_last_name = False
                student.awaiting_admin_edit_first_name = False
                self._persist_students()
                return

            target_student = self.students.get(str(target_id))
            if not target_student:
                self.api.send_message(chat["id"], "Учня не знайдено.")
                student.awaiting_admin_edit_last_name = False

                student.awaiting_admin_edit_first_name = False

                student.admin_edit_target_user_id = None
                self._persist_students()
                return

            # normalize as onboarding does
            cleaned = " ".join(word.capitalize() for word in text.split())

            if student.awaiting_admin_edit_last_name:
                # Step 1: last name (surname)
                target_student.last_name = cleaned
                target_student.full_name = f"{target_student.last_name} {target_student.first_name}".strip()

                student.awaiting_admin_edit_last_name = False
                student.awaiting_admin_edit_first_name = True
                self._persist_students()

                self.api.send_message(chat["id"], "Введи ім'я.")
                return

            if student.awaiting_admin_edit_first_name:
                # Step 2: first name (given name)
                target_student.first_name = cleaned
                target_student.full_name = f"{target_student.last_name} {target_student.first_name}".strip()

                # Auto-approval: only promote students who are still onboarding,
                # never unblock a blocked student or resurrect a deleted one.
                if target_student.status in {"new", "awaiting_name", "pending_approval"}:
                    target_student.status = "approved"
                    target_student.awaiting_name = False

                student.awaiting_admin_edit_first_name = False
                student.admin_edit_target_user_id = None
                self._persist_students()

                self.api.send_message(
                    chat["id"],
                    f"Готово! Оновлено ім'я/прізвище учня (ID: {target_id}).",
                    reply_markup=self._build_back_to_main_keyboard(),
                )
                return

        if student.awaiting_name:
            # If user sends a command like /start while onboarding expects a name,
            # don't treat it as a surname and don't persist it.
            if text.startswith("/"):
                self.api.send_message(chat["id"], "Команда не може бути назвою. Введи прізвище.")
                return

            cleaned = " ".join(text.split())
            if not cleaned:
                self.api.send_message(chat["id"], "Введи текст.")
                return

            # Step 1 (surname)
            if not student.last_name:
                student.last_name = " ".join(word.capitalize() for word in cleaned.split())
                self._persist_students()
                self.api.send_message(chat["id"], "Введи ім'я.")
                return

            # Step 2 (given name)
            student.first_name = " ".join(word.capitalize() for word in cleaned.split())
            student.full_name = f"{student.last_name} {student.first_name}".strip()
            student.awaiting_name = False
            if user_id_int is not None and user_id_int in self.admin_user_ids:
                student.status = "approved"
                msg = "Дані отримано. Ти маєш адмін-доступ." if student.user_id in self.admin_user_ids else "Твої дані схвалено. Доступ відкрито."
                self.api.send_message(chat["id"], msg, reply_markup=self._build_back_to_main_keyboard())
            else:
                student.status = "pending_approval"
                self.api.send_message(chat["id"], "Запит прийнято. Адміністрація розгляне твою заявку та надішле відповідь.", reply_markup=self._build_back_to_main_keyboard())
                self._notify_admins(
                    f"🆕 Нова заявка на схвалення: {student.full_name or f'Учень {student.user_id}'} (ID: {student.user_id})",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "✅ Схвалити", "callback_data": f"student:approve:{student.user_id}"}],
                            [{"text": "🚫 Відхилити", "callback_data": f"student:reject:{student.user_id}"}],
                        ]
                    },
                )
            self._persist_students()
            return

        if student.current_question_id:
            question = self._find_question(student.current_question_id)
            if not question:
                self.api.send_message(chat["id"], "Питання не знайдено.")
                return
            if question.type == "matching":
                self._grade_matching_text_input(student, text)
            else:
                self.api.send_message(chat["id"], "Для відповіді користуйся кнопками.")
            return

        self.api.send_message(chat["id"], "Натисни /start, щоб почати роботу.")

    def _handle_document(self, message: dict):
        chat = message["chat"]
        user = message["from"]
        student = self._get_student(user["id"], chat["id"])
        document = message.get("document")
        if not document:
            return
        if user["id"] not in self.admin_user_ids:
            self.api.send_message(chat["id"], "Документ можуть імпортувати лише адміністратори.")
            return
        # Defensive import gating:
        # DOCX import must happen ONLY when admin explicitly entered import mode AND selected a topic.
        if not student.awaiting_docx_import or not student.awaiting_docx_topic_id:
            self.api.send_message(chat["id"], "Спочатку обери тему для імпорту DOCX.")
            return
        file_name = document.get("file_name", "")
        if not file_name.lower().endswith(".docx"):
            self.api.send_message(chat["id"], "Потрібен файл .docx.")
            return
        downloaded = self._download_telegram_file(document["file_id"])
        if downloaded is None:
            self.api.send_message(chat["id"], "Не вдалося завантажити файл.")
            return

        added = 0
        imported: List[Question] = []
        try:
            imported = self._load_questions_from_uploaded_docx(downloaded, topic_id=student.awaiting_docx_topic_id or "")
            added, _ = self._save_imported_questions(imported)
        except Exception as exc:
            self.api.send_message(chat["id"], f"Помилка імпорту DOCX: {exc}")
            return
        finally:
            try:
                downloaded.unlink(missing_ok=True)
            except OSError:
                pass

        student.awaiting_docx_import = False
        student.awaiting_docx_topic_id = None
        self._persist_students()

        if added == 0:
            self.api.send_message(chat["id"], f"Файл «{file_name}» отримано, але придатних питань не знайдено.")
            return

        self.api.send_message(
            chat["id"],
            f"Імпорт із «{file_name}» завершено.\nЗнайдено питань: {len(imported)}.\nДодано питань: {added}.",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "⬅️ До тем", "callback_data": "back_to_topics"}],
                    [{"text": "🏠 Головне меню", "callback_data": "main_menu"}],
                ]
            },
        )

    def _send_admin_help(self, chat_id: int):
        lines = [
            "Команди адміністратора:",
            "/students — список учнів",
            "/approve <user_id> — надати доступ",
            "/results — усі результати",
            "/results <user_id> — результати конкретного учня",
            "/settime <minutes> — встановити час тесту",
            f"Поточний час тесту: {self._format_duration(self.test_duration_seconds)}.",
            "/reminders on|off — увімкнути або вимкнути нагадування",
            "/remindertimes <HH:MM,HH:MM,...> — час нагадувань (24-год формат)",
            "/reminders show — показати поточні налаштування нагадувань",
            "Для імпорту: спочатку вибери тему в меню тем, потім надішли DOCX.",
        ]
        self.api.send_message(chat_id, "\n".join(lines))

    def _send_results_report(
        self,
        chat_id: int,
        target_user_id: Optional[int] = None,
        page: int = 0,
        limit: int = 15,
    ):
        """
        Admin "results" dashboard:
        - Global (target_user_id=None): weak topics + weak students summary (dashboard) with pagination over topics
        - Per-user (target_user_id=<id>): compact last results with percent
        """
        limit = max(1, int(limit))
        page = max(0, int(page))

        def score_emoji_ratio(ratio: float) -> str:
            if ratio >= 0.7:
                return "🟢"
            if ratio >= 0.4:
                return "🟡"
            return "🔴"

        def row_questions_count(row) -> int:
            if len(row) > 8 and row[8]:
                try:
                    return max(1, int(row[8]))
                except (TypeError, ValueError):
                    pass
            return max(1, DEFAULT_TEST_LENGTH)

        if target_user_id is None:
            all_rows = self.results_store.list_results()
            if not all_rows:
                self.api.send_message(
                    chat_id,
                    "📊 Дашборд результатів\n\nНемає результатів.",
                    reply_markup=self._build_back_to_main_keyboard(),
                )
                return

            # ---- Aggregate topics globally ----
            topic_aggs: Dict[str, Dict[str, float]] = {}
            for row in all_rows:
                _rid, _uid, _full_name, score, _attempts, topic_id, topic_name, _created_at = row[:8]
                q_cnt = row_questions_count(row)
                tid = topic_id or ""
                if not tid:
                    continue
                key = tid
                if key not in topic_aggs:
                    topic_aggs[key] = {"sum": 0.0, "sum_q": 0.0, "count": 0.0}
                topic_aggs[key]["sum"] += float(score)
                topic_aggs[key]["sum_q"] += float(q_cnt)
                topic_aggs[key]["count"] += 1.0

            topic_list: List[Tuple[str, str, float, float, int]] = []
            for tid, agg in topic_aggs.items():
                count = int(agg["count"])
                if count <= 0:
                    continue
                avg = float(agg["sum"]) / float(count)
                ratio = float(agg["sum"]) / float(max(1.0, agg["sum_q"]))
                label = (self._topic_name(tid) if tid else "—")
                topic_list.append((tid, label, avg, ratio, count))

            topic_list.sort(key=lambda x: (x[3], -x[4], x[1].lower()))  # weak -> strong
            total_topics = len(topic_list)
            page_count = (total_topics + limit - 1) // limit
            page = min(page, max(0, page_count - 1))
            start = page * limit
            shown_topics = topic_list[start : start + limit]

            # ---- Weak students summary ----
            # group by user_id across all_rows
            student_aggs: Dict[int, Dict[str, float]] = {}
            student_names: Dict[int, str] = {}
            for row in all_rows:
                _rid, uid, full_name, score, _attempts, _topic_id, _topic_name, _created_at = row[:8]
                q_cnt = row_questions_count(row)
                uid_int = int(uid)
                # If admin deleted this student (tombstone), don't include it in ranking lists.
                if str(uid_int) in getattr(self, "deleted_student_keys", set()):
                    continue

                student_names[uid_int] = full_name or student_names.get(uid_int, "") or str(uid_int)
                if uid_int not in student_aggs:
                    student_aggs[uid_int] = {"sum": 0.0, "sum_q": 0.0, "count": 0.0}
                student_aggs[uid_int]["sum"] += float(score)
                student_aggs[uid_int]["sum_q"] += float(q_cnt)
                student_aggs[uid_int]["count"] += 1.0

            students_list: List[Tuple[int, str, float, float, int]] = []
            for uid, agg in student_aggs.items():
                cnt = int(agg["count"])
                if cnt <= 0:
                    continue
                avg = float(agg["sum"]) / float(cnt)
                ratio = float(agg["sum"]) / float(max(1.0, agg["sum_q"]))
                students_list.append((uid, student_names.get(uid, f"Учень {uid}"), avg, ratio, cnt))

            # weak students -> low accuracy first
            approved_students = [
                s
                for s in self.students.values()
                if getattr(s, "status", "new") == "approved"
                and str(getattr(s, "user_id")) not in getattr(self, "deleted_student_keys", set())
            ]
            approved_student_ids = {int(s.user_id) for s in approved_students}
            student_name_map = {
                int(s.user_id): (
                    (s.full_name if s.full_name and s.full_name not in {"Без імені", "Без имени"} else "")
                    or f"{s.first_name} {s.last_name}".strip()
                    or f"Учень {s.user_id}"
                )
                for s in approved_students
            }

            passed_ids = {t[0] for t in students_list}
            ordered_students = sorted(students_list, key=lambda x: (x[3], -x[4], x[1].lower()))

            not_passed_students: List[Tuple[int, str, float, float, int]] = []
            for uid in approved_student_ids:
                if uid not in passed_ids:
                    not_passed_students.append((uid, student_name_map.get(uid, f"Учень {uid}"), 0.0, 0.0, 0))

            low_students = [t for t in ordered_students if t[3] < 0.4]

            weak_students = (not_passed_students + low_students)[:10]

            legend = "🟢 70–100% — добре; 🟡 40–69% — середній рівень; 🔴 <40% — потрібно підтягнути. Також показані ті, хто НЕ проходив тести."
            # counts for "учнів у групах"
            total_users_in_results = len(student_aggs)
            lines = [
                f"📊 Аналіз результатів: лідери та підтримка",
                legend,
                "",
                f"👥 З результатами: {total_users_in_results} | У групах показано: ?",
                "",
                f"📖 Найслабші теми (сторінка {page+1}/{page_count})",
            ]
            if not shown_topics:
                lines.append("—")
            for idx, (_tid, label, avg, ratio, cnt) in enumerate(shown_topics, start=1 + start):
                emoji = score_emoji_ratio(ratio)
                acc = int(round(ratio * 100.0))
                lines.append(f"{idx}) {label} — {avg:.1f} ({acc}%) {emoji} (спроб: {cnt})")

            lines.append("")
            # 3 groups: leaders -> mid -> help-needed (each up to 10 rows)
            leaders_students = [t for t in ordered_students if t[3] >= 0.7]
            leaders_students = sorted(leaders_students, key=lambda x: (-x[3], -x[4], x[1].lower()))[:10]

            mid_students = [t for t in ordered_students if 0.4 <= t[3] < 0.7]
            mid_students = sorted(mid_students, key=lambda x: (-x[3], -x[4], x[1].lower()))[:10]

            help_students = weak_students[:10]

            # fill in summary line (leaders/mid/help must exist first)
            shown_in_groups = len(leaders_students) + len(mid_students) + len(help_students)
            for i, line in enumerate(lines):
                if line.startswith("👥 З результатами:"):
                    lines[i] = f"👥 З результатами: {total_users_in_results} | У групах показано: {shown_in_groups}"
                    break

            lines.append("🏆 Лідери")
            for rank, (uid, nm, avg, ratio, cnt) in enumerate(leaders_students, start=1):
                emoji = score_emoji_ratio(ratio)
                acc = int(round(ratio * 100.0))
                lines.append(f"{rank}) {nm} — {avg:.1f} {emoji} — 🎯{acc}% (тести: {cnt})")

            lines.append("")
            if mid_students:
                lines.append("🟡 Середній рівень")
            for rank, (uid, nm, avg, ratio, cnt) in enumerate(mid_students, start=1):
                emoji = score_emoji_ratio(ratio)
                acc = int(round(ratio * 100.0))
                lines.append(f"{rank}) {nm} — {avg:.1f} {emoji} — 🎯{acc}% (тести: {cnt})")

            lines.append("")
            lines.append("👥 Учні, яким потрібна допомога")
            for rank, (uid, nm, avg, ratio, cnt) in enumerate(help_students, start=1):
                emoji = score_emoji_ratio(ratio)
                acc = int(round(ratio * 100.0))
                lines.append(f"{rank}) {nm} — {avg:.1f} {emoji} — 🎯{acc}% (тести: {cnt})")

            # pagination buttons for global topics
            inline_keyboard = []
            nav = []
            if page > 0:
                nav.append({"text": "⬅️", "callback_data": f"admin:results:page:{page-1}"})
            if page + 1 < page_count:
                nav.append({"text": "➡️", "callback_data": f"admin:results:page:{page+1}"})
            if nav:
                inline_keyboard.append(nav)

            inline_keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
            self.api.send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": inline_keyboard})
            return

        # ---- per-user: keep list but add percent ----
        rows = self.results_store.user_results(target_user_id)
        if not rows:
            student = self.students.get(str(target_user_id))
            student_name = (
                getattr(student, "full_name", "").strip()
                or f"{getattr(student, 'first_name', '').strip()} {getattr(student, 'last_name', '').strip()}".strip()
                or str(target_user_id)
            ) if student else str(target_user_id)

            self.api.send_message(
                chat_id,
                f"📊 Результати учня {student_name}\n\nНе здавав тести: 0 спроб.",
                reply_markup=self._build_back_to_main_keyboard(),
            )
            return

        full_name = rows[0][2] or f"Учень {target_user_id}"
        total = len(rows)
        page_count = (total + limit - 1) // limit
        page = min(page, max(0, page_count - 1))
        start = page * limit
        shown = rows[start : start + limit]

        lines = [f"📊 Останні результати: {full_name} (сторінка {page+1}/{page_count})"]
        for row in shown:
            _result_id, _uid, _nm, score, _attempts, topic_id, topic_name, created_at = row[:8]
            q_cnt = row_questions_count(row)
            score_int = int(score)
            ratio = float(score_int) / float(q_cnt)
            emoji = score_emoji_ratio(ratio)
            percent = int(round(ratio * 100.0))
            date_short = str(created_at)[:10].replace("-", ".") if created_at else "—"
            t_label = topic_name or self._topic_name(topic_id)
            lines.append(f"{emoji} {date_short} — {t_label} — {score_int}/{q_cnt} ({percent}%)")

        inline_keyboard = []
        nav = []
        if page > 0:
            nav.append({"text": "⬅️", "callback_data": f"admin:results:user:{target_user_id}:page:{page-1}"})
        if page + 1 < page_count:
            nav.append({"text": "➡️", "callback_data": f"admin:results:user:{target_user_id}:page:{page+1}"})
        if nav:
            inline_keyboard.append(nav)

        inline_keyboard.append([{"text": "⬅️ До учнів", "callback_data": "admin:students"}])
        inline_keyboard.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])

        self.api.send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": inline_keyboard})

    def _start_test(self, student: StudentState, topic_id: Optional[str] = None):
        student.awaiting_topic_action = False
        student.topic_action_mode = None
        student.topic_action_source = None
        student.awaiting_delete_action = False
        student.delete_action_mode = None
        student.delete_action_source = None
        student.matching_pairs = {}
        student.matching_selected_left = None

        # Guard: не дозволяємо стартувати тест, якщо студент не схвалений
        # (без винятків для адмінів — адмін має пройти реєстрацію як учень)
        if student.status != "approved":
            student.current_test = []
            student.current_index = 0
            student.current_question_id = None
            student.current_question_message_id = None
            self._persist_students()
            self.api.send_message(student.chat_id, "Доступ заборонено")
            return

        # Resolve topic_id safely:
        # - prefer explicit topic_id if it exists in self.topics
        # - otherwise use student.selected_topic_ids
        # - otherwise fallback to DEFAULT_TEST_TOPIC_NAME (mapped to its topic.id)
        # This prevents "topic name/id" mixups causing tests to start from a wrong topic.
        default_topic = self._find_topic_by_name(DEFAULT_TEST_TOPIC_NAME)
        default_topic_id = default_topic.id if default_topic else (self.topics[0].id if self.topics else None)

        resolved_topic_id: Optional[str] = None
        if topic_id and self._topic_by_id(topic_id):
            resolved_topic_id = topic_id
        elif topic_id:
            matched_by_name = self._find_topic_by_name(str(topic_id))
            resolved_topic_id = matched_by_name.id if matched_by_name else None

        if resolved_topic_id:
            topic_ids = [resolved_topic_id]
        else:
            topic_ids = student.selected_topic_ids or ([default_topic_id] if default_topic_id else [])

        available = self._available_questions(topic_ids)
        if not available:
            self.api.send_message(student.chat_id, "Немає питань для обраної теми.")
            return
        student.current_test = []
        student.pending_multi_answers = []
        student.score = 0
        student.current_test_score = 0
        student.current_test_topic_id = topic_ids[0]
        student.current_test_started_at = time.time()
        student.current_test_duration_seconds = self.test_duration_seconds
        used_ids: List[str] = []
        accuracy = self.results_store.topic_accuracy(student.user_id)
        bias_topics = sorted(topic_ids, key=lambda tid: accuracy.get(tid, 0.0))
        test_length = min(DEFAULT_TEST_LENGTH, len(available))
        for _ in range(test_length):
            question = self._choose_question(bias_topics, used_ids)
            if not question:
                break
            student.current_test.append(question.id)
            used_ids.append(question.id)
        if not student.current_test:
            self.api.send_message(student.chat_id, "Не вдалося сформувати тест.")
            return
        student.current_index = 0
        student.current_question_id = student.current_test[0]
        self._persist_students(only_user_id=student.user_id)
        self._send_current_question(student)

    def _send_current_question(self, student: StudentState):
        question = self._find_question(student.current_question_id or "")
        if not question:
            self.api.send_message(student.chat_id, "Помилка вибору питання.")
            return
        if self._time_is_up(student):
            self._finish_test_due_to_timeout(student)
            return
        # Optional photo rendering (DOCX-imported “question-level” image)
        # NOTE: for now "below" is sent as a separate message AFTER the main question message
        # because Telegram text+inline keyboards are in a single message.
        image_meta = question.image if isinstance(getattr(question, "image", None), dict) else None
        photo_position = "top"
        photo_path = None
        photo_caption = None
        if image_meta:
            photo_position = str(image_meta.get("position", "top")).strip().lower() or "top"
            raw_path = image_meta.get("path")
            photo_caption = image_meta.get("caption")
            if raw_path:
                # Resolve path relative to DATA_DIR (normalize Windows separators for Linux)
                photo_path = DATA_DIR / str(raw_path).replace("\\", "/")
                if not photo_path.exists():
                    photo_path = None

        if photo_position == "top" and photo_path:
            try:
                self.api.send_photo(student.chat_id, str(photo_path), caption=photo_caption)
            except Exception:
                # Don’t crash the quiz on missing/bad image files
                pass

        text = f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}"
        timer_line = ""
        if student.current_test_started_at is not None and student.current_test_duration_seconds is not None:
            elapsed = int(time.time() - float(student.current_test_started_at))
            remaining = max(0, int(student.current_test_duration_seconds) - elapsed)
            timer_line = f"\n⏳ Залишилось часу: {remaining // 60} хв {remaining % 60} с"
            if question.type != "matching":
                text += timer_line

        compact_mode = self._compact_mode_for_question(question)

        if question.type == "matching":
            half = len(question.options) // 2
            left_options = question.options[:half] if half else question.options
            right_options = question.options[half:] if half else []
            student.shuffled_matching_left = random.sample(list(range(len(left_options))), len(left_options)) if left_options else []
            student.shuffled_matching_right = random.sample(list(range(len(right_options))), len(right_options)) if right_options else []
            shuffled_left_options = [left_options[index] for index in student.shuffled_matching_left] if left_options else []
            shuffled_right_options = [right_options[index] for index in student.shuffled_matching_right] if right_options else []
            block_lines = ["Ліва колонка:"]
            block_lines.extend([f"{i + 1}) {opt}" for i, opt in enumerate(shuffled_left_options)])
            block_lines.append("")
            block_lines.append("Права колонка:")
            block_lines.extend([f"{chr(ord('a') + i)}) {opt}" for i, opt in enumerate(shuffled_right_options)])
            if compact_mode:
                text += "\nНатискай спочатку лівий номер, потім праву букву." + timer_line + "\n\n" + "\n".join(block_lines) + "\n\nПари: нічого"
            else:
                text += "\nНатискай спочатку лівий номер, потім праву букву." + timer_line + "\n\nПари: нічого"
            student.matching_pairs = {}
            student.matching_selected_left = None
            sent_message = self.api.send_message(
                student.chat_id,
                text,
                        reply_markup=self._build_keyboard(
                            shuffled_left_options + shuffled_right_options,
                            question_type="matching",
                            matching_pairs={},
                            matching_selected_left=None,
                            compact_mode=compact_mode,
                        ),
            )
            if isinstance(sent_message, dict) and "message_id" in sent_message:
                student.current_question_message_id = sent_message["message_id"]
                self._persist_students(only_user_id=student.user_id)

            if photo_position != "top" and photo_path:
                try:
                    self.api.send_photo(student.chat_id, str(photo_path), caption=photo_caption)
                except Exception:
                    pass
            return

        if question.type == "multi":
            student.shuffled_options = random.sample(list(range(len(question.options))), len(question.options)) if question.options else []
            shuffled_options = [question.options[index] for index in student.shuffled_options]
            if compact_mode:
                compact_multi_pattern = r'^[\s\.\:\-•\u2013\u2014]+\s*'
                opts_lines = "\n".join(
                    f"{i + 1}) {re.sub(compact_multi_pattern, '', str(opt)).strip()}"
                    for i, opt in enumerate(shuffled_options)
                )
                text += f"\n\nВаріанти:\n{opts_lines}"
            if question.type == "matching":
                text += "\n\nВибрано: нічого"
            sent_message = self.api.send_message(
                student.chat_id,
                text,
                reply_markup=self._build_keyboard(
                    shuffled_options,
                    question_type=question.type,
                    selected_indexes={student.shuffled_options.index(i) for i in student.pending_multi_answers if i in student.shuffled_options},
                    compact_mode=compact_mode,
                ),
            )
        else:
            student.shuffled_options = random.sample(list(range(len(question.options))), len(question.options)) if question.options else []
            shuffled_options = [question.options[index] for index in student.shuffled_options]
            if compact_mode:
                compact_options_pattern = r'^[\s\.\:\-\u2013\u2014\u2022•]+\s*'
                opts_lines = "\n".join(
                    f"{i + 1}) {re.sub(compact_options_pattern, '', str(opt)).strip()}"
                    for i, opt in enumerate(shuffled_options)
                )
                text += f"\n\nВаріанти:\n{opts_lines}"
            sent_message = self.api.send_message(
                student.chat_id,
                text,
                reply_markup=self._build_keyboard(
                    shuffled_options,
                    question_type=question.type,
                    selected_indexes=None,
                    compact_mode=compact_mode,
                ),
            )

        if isinstance(sent_message, dict) and "message_id" in sent_message:
            student.current_question_message_id = sent_message["message_id"]
            self._persist_students(only_user_id=student.user_id)

        # Render "below" images for single/multi (matching already returns earlier).
        if photo_position != "top" and photo_path:
            try:
                self.api.send_photo(student.chat_id, str(photo_path), caption=photo_caption)
            except Exception:
                pass

    def _check_answer(self, question: Question, answer_indexes: Set[int]) -> bool:
        return set(question.answer) == answer_indexes

    def _parse_matching_answer(self, text: str) -> List[Tuple[int, int]]:
        pairs = []
        normalized = text.lower().replace(";", ",").replace(" ", "")
        alphabet = "abcdefghijklmnopqrstuvwxyzабвгдеєжзиіїйклмнопрстуфхцчшщьюя"
        for chunk in normalized.split(","):
            match = re.match(r"^(\d+)([a-zа-яіїєґ])$", chunk)
            if not match:
                match = re.match(r"^(\d+)[-=:](\d+|[a-zа-яіїєґ])$", chunk)
            if not match:
                continue
            left_raw, right_raw = match.groups()
            left = int(left_raw)
            if right_raw.isdigit():
                right = int(right_raw)
            else:
                normalized_letter = "г" if right_raw == "ґ" else right_raw
                right = alphabet.find(normalized_letter)
                if right >= 26:
                    right -= 26
                right += 1
            if left > 0 and right > 0:
                pairs.append((left, right))
        return pairs

    def _grade_matching_text_input(self, student: StudentState, text: str):
        parsed = self._parse_matching_answer(text)
        left_map = student.shuffled_matching_left or []
        right_map = student.shuffled_matching_right or []
        translated: List[Tuple[int, int]] = []
        for left, right in parsed:
            orig_left = (left_map[left - 1] + 1) if left_map and 1 <= left <= len(left_map) else left
            orig_right = (right_map[right - 1] + 1) if right_map and 1 <= right <= len(right_map) else right
            translated.append((orig_left, orig_right))
        self._grade_matching_question(student, translated)

    def _canonical_key_for_question(self, question: Question) -> str:
        def norm(value: str) -> str:
            cleaned = str(value or "").strip()
            cleaned = re.sub(r"\s+", " ", cleaned)
            return cleaned.casefold()

        payload = {
            "type": question.type,
            "question": norm(question.question),
            "options": [norm(opt) for opt in (question.options or [])],
        }

        answers = list(question.answer or [])
        if question.type != "matching":
            answers = sorted(answers)
        payload["answer"] = answers

        canonical_raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha1(canonical_raw.encode("utf-8")).hexdigest()
        return f"cq:{digest}"

    def _grade_question(self, student: StudentState, selected_indexes: Set[int]):
        question = self._find_question(student.current_question_id or "")
        if not question:
            self.api.send_message(student.chat_id, "Питання не знайдено.")
            return
        correct = self._check_answer(question, selected_indexes)
        self.results_store.record_question_attempt(
            question_id=question.id,
            topic_id=question.topic_id,
            correct=correct,
            canonical_key=self._canonical_key_for_question(question),
            question_text=(question.question or "").strip(),
        )
        student.total_attempts += 1
        stats = student.topic_stats.setdefault(question.topic_id, {"correct": 0, "total": 0})
        stats["total"] += 1
        selected_text = ", ".join(question.options[index] for index in sorted(selected_indexes) if 0 <= index < len(question.options)) or "без вибору"
        correct_text = ", ".join(question.options[index] for index in question.answer if 0 <= index < len(question.options)) or "немає даних"
        if correct:
            student.score += 1
            student.current_test_score += 1
            stats["correct"] += 1
            self.api.send_message(student.chat_id, f"🟩 Правильно.\nТвоя відповідь: {selected_text}\n\n{question.explanation}")
        else:
            self.api.send_message(student.chat_id, f"🟥 Неправильно.\nТвоя відповідь: {selected_text}\nПравильна відповідь: 🟩 {correct_text}\n\n{question.explanation}")
        self._advance_after_answer(student, question)

    def _grade_matching_question(self, student: StudentState, pairs: List[Tuple[int, int]]):
        question = self._find_question(student.current_question_id or "")
        if not question:
            self.api.send_message(student.chat_id, "Питання не знайдено.")
            return

        def letter(value: int) -> str:
            alphabet = "abcdefghijklmnopqrstuvwxyz"
            return alphabet[value - 1] if 1 <= value <= len(alphabet) else str(value)

        expected_pairs = {(index + 1, value + 1) for index, value in enumerate(question.answer)}
        provided_pairs = {(left, right) for left, right in pairs if left > 0 and right > 0}
        correct = provided_pairs == expected_pairs
        self.results_store.record_question_attempt(
            question_id=question.id,
            topic_id=question.topic_id,
            correct=correct,
            canonical_key=self._canonical_key_for_question(question),
            question_text=(question.question or "").strip(),
        )

        student.total_attempts += 1
        stats = student.topic_stats.setdefault(question.topic_id, {"correct": 0, "total": 0})
        stats["total"] += 1

        if correct:
            student.score += 1
            student.current_test_score += 1
            stats["correct"] += 1
            provided_text = ", ".join(f"{left}{letter(right)}" for left, right in sorted(provided_pairs)) or "без вибору"
            self.api.send_message(student.chat_id, f"🟩 Правильно.\nТвоя відповідь: {provided_text}\n\n{question.explanation}")
        else:
            expected_text = ", ".join(f"{left}{letter(right)}" for left, right in sorted(expected_pairs)) or "немає даних"
            provided_text = ", ".join(f"{left}{letter(right)}" for left, right in sorted(provided_pairs)) or "без вибору"
            self.api.send_message(student.chat_id, f"🟥 Неправильно.\nТвоя відповідь: {provided_text}\nПравильна відповідь: 🟩 {expected_text}\n\n{question.explanation}")

        self._advance_after_answer(student, question)

    def _advance_after_answer(self, student: StudentState, question: Question):
        student.current_index += 1
        student.pending_multi_answers = []
        student.matching_pairs = {}
        student.matching_selected_left = None
        student.shuffled_options = []
        student.shuffled_matching_left = []
        student.shuffled_matching_right = []
        if student.current_index >= len(student.current_test):
            topic_id = student.current_test_topic_id or question.topic_id
            attempts = self.results_store.next_attempt_number(student.user_id, topic_id)
            self.results_store.add_result(
                student.user_id,
                student.full_name or f"{student.first_name} {student.last_name}".strip() or str(student.user_id),
                student.current_test_score,
                attempts,
                topic_id=topic_id,
                topic_name=self._topic_name(topic_id),
                questions_count=len(student.current_test) if isinstance(student.current_test, list) else DEFAULT_TEST_LENGTH,
            )
            student.current_question_id = None
            student.current_question_message_id = None
            student.current_test_topic_id = None
            student.current_test_score = 0
            student.current_test_started_at = None
            student.current_test_duration_seconds = None
            self._persist_students(only_user_id=student.user_id)
            total_questions = len(student.current_test) if isinstance(student.current_test, list) and student.current_test else DEFAULT_TEST_LENGTH
            self.api.send_message(student.chat_id, f"Тест завершено. Твої бали: {student.score}/{total_questions}", reply_markup=self._build_post_test_keyboard())
            return
        student.current_question_id = student.current_test[student.current_index]
        student.current_question_message_id = None
        self._persist_students(only_user_id=student.user_id)
        self._send_current_question(student)

    def _handle_callback(self, callback_query: dict):
        user = callback_query["from"]
        message = callback_query.get("message")
        if not message:
            self.api.answer_callback_query(callback_query["id"], "")
            return
        chat_id = message["chat"]["id"]
        data = callback_query.get("data", "")
        student = self._get_student(user["id"], chat_id)

        if data.startswith("admin:"):
            try:
                user_id_int = int(user["id"])
            except (TypeError, ValueError):
                self.api.answer_callback_query(callback_query["id"], "Немає ID")
                return
            is_admin = user_id_int in self.admin_user_ids
            if user_id_int not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            action = data.split(":", 1)[1].strip()

            # Admin: edit student first/last name (two-step text input)
            if action.startswith("edit_student_name:"):
                if user["id"] not in self.admin_user_ids:
                    return
                target_raw = action.split(":", 1)[1].strip()
                try:
                    target_id = int(target_raw)
                except (TypeError, ValueError):
                    self.api.answer_callback_query(callback_query["id"], "Невірний ID учня")
                    return

                target_student = self.students.get(str(target_id))
                if not target_student or target_student.status == "deleted":
                    self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                    return

                student.admin_edit_target_user_id = target_id
                student.awaiting_admin_edit_last_name = True
                student.awaiting_admin_edit_first_name = False
                self._persist_students()

                self.api.send_message(
                    chat_id,
                    f"✏️ Редагування імені учня\nID: {target_id}\n\nВведи прізвище:",
                )
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action == "students":
                self._handle_admin_command({"chat": message["chat"], "from": user, "text": "/students"})
                self.api.answer_callback_query(callback_query["id"], "Відкрито список учнів")
                return

            # Results: supports pagination
            # admin:results -> page 0
            # admin:results:page:<n> -> global results page n
            # admin:results:user:<user_id> -> user results page 0
            # admin:results:user:<user_id>:page:<n> -> user results page n
            if action == "results":
                self._send_results_report(chat_id, target_user_id=None, page=0)
                self.api.answer_callback_query(callback_query["id"], "Відкрито результати")
                return

            if action == "hardest":
                top = self.results_store.hardest_questions_global(limit=5, min_attempts=5)
                if not top:
                    self.api.send_message(
                        chat_id,
                        "Немає достатньо даних для рейтингу (потрібно ≥ 5 спроб на питання).",
                    )
                else:
                    lines = ["🧠 Рейтинг найважчих питань (за точністю):"]
                    for idx, (_canonical_key, _topic_id, total_attempts, correct_attempts, accuracy, question_text) in enumerate(top, start=1):
                        q_text = str(question_text or "").strip() or str(_canonical_key)
                        if len(q_text) > 220:
                            q_text = q_text[:217] + "..."
                        lines.append(
                            f"{idx}) {q_text}\n"
                    f"   Точність: {accuracy * 100:.0f}% ({correct_attempts}/{total_attempts})"
                        )
                    self.api.send_message(
                        chat_id,
                        "\n\n".join(lines),
                        reply_markup=self._build_back_to_main_keyboard(),
                    )
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action.startswith("results:page:"):
                try:
                    page = int(action.split(":", 2)[2])
                except (IndexError, ValueError):
                    page = 0
                self._send_results_report(chat_id, target_user_id=None, page=page)
                self.api.answer_callback_query(callback_query["id"], "Перегляд сторінки")
                return

            if action.startswith("results:user:"):
                parts = action.split(":")
                # results:user:<user_id>[:page:<n>]
                if len(parts) >= 3:
                    user_part = parts[2]
                    try:
                        target_user_id = int(user_part)
                    except ValueError:
                        self.api.answer_callback_query(callback_query["id"], "Невірний user_id")
                        return

                    page = 0
                    if len(parts) >= 5 and parts[3] == "page":
                        try:
                            page = int(parts[4])
                        except (ValueError, IndexError):
                            page = 0

                    self._send_results_report(chat_id, target_user_id=target_user_id, page=page)
                    self.api.answer_callback_query(callback_query["id"], "Перегляд результатів")
                    return

            if action.startswith("time:"):
                time_action = action.split(":", 1)[1]
                if time_action == "show":
                    self.api.send_message(chat_id, f"Поточний час тесту: {self._format_duration(self.test_duration_seconds)}.")
                    self.api.answer_callback_query(callback_query["id"], "Показано час")
                    return
                deltas = {"-30": -30, "+30": 30}
                if time_action not in deltas:
                    self.api.answer_callback_query(callback_query["id"], "Невідома дія")
                    return
                self.test_duration_seconds = max(10, self.test_duration_seconds + deltas[time_action])
                self._persist_state()
                self.api.send_message(chat_id, f"Час тесту оновлено: {self._format_duration(self.test_duration_seconds)}.")
                self.api.answer_callback_query(callback_query["id"], "Час оновлено")
                return
            if action == "reminders_menu":
                self.api.answer_callback_query(callback_query["id"], "")
                enabled = bool(getattr(self, "reminders_enabled", False))
                times = getattr(self, "reminder_times", [])
                self.api.send_message(
                    chat_id,
                    f"🔔 Нагадування\nСтатус: {'увімкнені' if enabled else 'вимкнені'}\nЧас: {', '.join(times) if times else '—'}",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "✅ Ввімкнути", "callback_data": "admin:reminders:on"}, {"text": "⛔ Вимкнути", "callback_data": "admin:reminders:off"}],
                            [{"text": "⏰ Налаштувати час", "callback_data": "admin:remindertimes:help"}],
                            [{"text": "🏠 Головне меню", "callback_data": "main_menu"}],
                        ]
                    },
                )
                return

            if action.startswith("reminders:"):
                reminder_action = action.split(":", 1)[1].strip()
                if reminder_action == "on":
                    self.reminders_enabled = True
                    self._persist_state()
                    self.api.send_message(chat_id, "Нагадування увімкнені.")
                elif reminder_action == "off":
                    self.reminders_enabled = False
                    self._persist_state()
                    self.api.send_message(chat_id, "Нагадування вимкнені.")
                elif reminder_action == "show":
                    enabled = bool(getattr(self, "reminders_enabled", False))
                    times = getattr(self, "reminder_times", [])
                    self.api.send_message(
                        chat_id,
                        f"Нагадування: {'увімкнені' if enabled else 'вимкнені'}\n"
                        f"Час: {', '.join(times) if times else '—'}",
                    )
                else:
                    self.api.send_message(
                        chat_id,
                        "Невідома дія. Використай кнопки: увімкнути / вимкнути / показати.\n"
                        "Для налаштування часу — команду /remindertimes <HH:MM,HH:MM,...>",
                    )

                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action.startswith("remindertimes:"):
                remindertimes_action = action.split(":", 1)[1].strip()
                if remindertimes_action == "help":
                    times = getattr(self, "reminder_times", [])
                    try:
                        self.awaiting_remindertimes_admin_user_ids.add(int(user["id"]))
                    except (TypeError, ValueError):
                        pass
                    self.api.send_message(
                        chat_id,
                        "Налаштування часу нагадувань:\n"
                        "• Введи час для нагадувань (формат HH:MM)\n"
                        "Приклад: 09:00,14:30\n"
                        "Можна вказати кілька разів на день через кому\n"
                        f"Поточний час: {', '.join(times) if times else '—'}",
                        reply_markup=self._build_back_to_main_keyboard(),
                    )
                else:
                    self.api.send_message(chat_id, "Невідома дія для нагадувань часу.", reply_markup=self._build_back_to_main_keyboard())
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action == "topics":
                try:
                    self._show_admin_topics_menu(chat_id)
                except Exception as e:
                    print(f"[ERROR] _show_admin_topics_menu failed: {e}")
                    raise
                self.api.answer_callback_query(callback_query["id"], "Відкрито теми")
                return
            if action == "importdocx":
                student.awaiting_docx_import = False
                student.awaiting_docx_topic_id = None
                self._persist_students()
                self.api.send_message(chat_id, "Оберіть тему для імпорту DOCX:", reply_markup=self._build_import_topics_keyboard())
                self.api.answer_callback_query(callback_query["id"], "Оберіть тему")
                return
            if action.startswith("topic:edit:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                if not resolved_topic_id:
                    self.api.answer_callback_query(callback_query["id"], "Тему не знайдено")
                    return
                student.awaiting_topic_action = True
                student.topic_action_mode = "rename"
                student.topic_action_source = resolved_topic_id
                self._persist_students()
                self.api.send_message(chat_id, "Введи нову назву теми одним повідомленням.")
                self.api.answer_callback_query(callback_query["id"], "Очікую нову назву")
                return

            if action.startswith("topic:delete:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None
                if topic:
                    student.awaiting_delete_action = True
                    student.delete_action_mode = "topic"
                    student.delete_action_source = topic_ref
                    self._persist_students()
                    self.api.send_message(
                        chat_id,
                        f"Видалити тему «{topic.name}»? Використай кнопку нижче.",
                        reply_markup={
                            "inline_keyboard": [
                                [{"text": "Так, видалити", "callback_data": f"admin:confirm_delete:topic:{topic_ref}"}, {"text": "Ні", "callback_data": "admin:cancel_delete"}]
                            ]
                        },
                    )
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action.startswith("topic:questions:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None
                if topic:
                    self.api.send_message(chat_id, f"Питання теми «{topic.name}»:", reply_markup=self._build_questions_keyboard(resolved_topic_id))
                self.api.answer_callback_query(callback_query["id"], "Відкрито питання теми")
                return

            if action.startswith("topic:delete_questions:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None
                if topic:
                    student.awaiting_delete_action = True
                    student.delete_action_mode = "topic_questions"
                    student.delete_action_source = topic_ref
                    self._persist_students()
                    self.api.send_message(
                        chat_id,
                        f"Видалити всі питання теми «{topic.name}»?",
                        reply_markup={
                            "inline_keyboard": [
                                [
                                    {"text": "Так, видалити", "callback_data": f"admin:confirm_delete:topic_questions:{topic_ref}"},
                                    {"text": "Ні", "callback_data": "admin:cancel_delete"},
                                ]
                            ]
                        },
                    )
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action.startswith("topic:purge:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None
                if topic:
                    student.awaiting_delete_action = True
                    student.delete_action_mode = "purge_topic"
                    student.delete_action_source = topic_ref
                    self._persist_students()
                    self.api.send_message(
                        chat_id,
                        f"Назавжди видалити тему «{topic.name}»? Питання теж буде видалено.",
                        reply_markup={
                            "inline_keyboard": [
                                [{"text": "Так, видалити", "callback_data": f"admin:confirm_delete:purge_topic:{topic_ref}"}, {"text": "Ні", "callback_data": "admin:cancel_delete"}]
                            ]
                        },
                    )
                self.api.answer_callback_query(callback_query["id"], "")
                return

            if action.startswith("topic:restore:"):
                topic_ref = action.split(":", 2)[2]
                resolved_topic_id = self._resolve_topic_id(topic_ref)
                topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None
                if topic and self._restore_topic(resolved_topic_id):
                    self.api.send_message(chat_id, f"Тему «{topic.name}» увімкнено.")
                    self._show_admin_topics_menu(chat_id)
                self.api.answer_callback_query(callback_query["id"], "Тему увімкнено")
                return
            if action.startswith("question:delete:"):
                question_id = action.split(":", 2)[2]
                question = self._find_question(question_id)
                if question:
                    self.api.send_message(
                        chat_id,
                        f"Видалити питання «{question.question}»?",
                        reply_markup={
                            "inline_keyboard": [
                                [
                                    {"text": "Так, видалити", "callback_data": f"admin:confirm_delete:question:{question_id}"},
                                    {"text": "Ні", "callback_data": "admin:cancel_delete"},
                                ]
                            ]
                        },
                    )
                self.api.answer_callback_query(callback_query["id"])
                return
            if action == "cancel_delete":
                prev_mode = student.delete_action_mode
                student.awaiting_delete_action = False
                student.delete_action_mode = None
                student.delete_action_source = None
                self._persist_students()

                # Navigation fix: return to correct admin menu depending on what was being deleted
                if prev_mode in {"topic", "topic_questions", "purge_topic"}:
                    self._show_admin_topics_menu(chat_id)

                self.api.answer_callback_query(callback_query["id"], "Скасовано")
                return
            if action.startswith("confirm_delete:"):
                _, mode, target_id = action.split(":", 2)
                if mode == "student":
                    try:
                        target_id_int = int(target_id)
                    except (TypeError, ValueError):
                        self.api.answer_callback_query(callback_query["id"], "Некоректний ID")
                        return

                    target_student = self.students.get(target_id)
                    if target_student and target_id in self.students:
                        # Tombstone only for non-admins; admins must stay fully usable for DOCX/import/delete flows.
                        if target_id not in {str(i) for i in self.admin_user_ids}:
                            self.deleted_student_keys.add(target_id)
                            self._persist_state()

                        target_student.status = "deleted"
                        target_student.full_name = target_student.full_name or f"Учень {target_student.user_id}"

                        # Cleanup external storage (so it won't come back after restart)
                        self.sessions_store.delete_student(target_id_int)
                        self.results_store.delete_student_history(target_id_int)

                        self._persist_students()
                        self.api.send_message(chat_id, "Учня видалено.", reply_markup=self._build_back_to_main_keyboard())
                        self.api.answer_callback_query(callback_query["id"], "Учня видалено")
                    else:
                        self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                    return

                if mode == "question":
                    deleted = self._delete_question(target_id)
                    if deleted:
                        self.api.send_message(chat_id, "Питання видалено.")
                        self._show_admin_topics_menu(chat_id)
                    self.api.answer_callback_query(callback_query["id"], "Питання видалено" if deleted else "Не знайдено")
                    return
                if mode == "topic_questions":
                    if not student.awaiting_delete_action or student.delete_action_mode != "topic_questions" or student.delete_action_source != target_id:
                        self.api.answer_callback_query(callback_query["id"], "Немає підтвердження")
                        return
                    resolved_topic_id = self._resolve_topic_id(target_id)
                    if not resolved_topic_id:
                        student.awaiting_delete_action = False
                        student.delete_action_mode = None
                        student.delete_action_source = None
                        self._persist_students(only_user_id=student.user_id)
                        self.api.answer_callback_query(callback_query["id"], "Не знайдено")
                        return
                    deleted = self._delete_topic_questions(resolved_topic_id)
                    topic = self._topic_by_id(resolved_topic_id)
                    student.awaiting_delete_action = False
                    student.delete_action_mode = None
                    student.delete_action_source = None
                    self._persist_students(only_user_id=student.user_id)
                    if topic:
                        self.api.send_message(chat_id, f"Усі питання теми «{topic.name}» видалено.")
                        self._show_admin_topics_menu(chat_id)
                    self.api.answer_callback_query(callback_query["id"], "Питання видалено" if deleted else "Немає питань")
                    return
                if not student.awaiting_delete_action:
                    self.api.answer_callback_query(callback_query["id"], "Немає підтвердження")
                    return
                if student.delete_action_mode == "topic" and mode == "topic" and student.delete_action_source == target_id:
                    resolved_topic_id = self._resolve_topic_id(target_id)
                    topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None

                    deleted = False
                    questions_count = self._topic_question_count(resolved_topic_id) if resolved_topic_id else 0

                    if topic:
                        if questions_count > 0:
                            self.api.send_message(
                                chat_id,
                                "Тему не можна видалити, поки в ній є питання. Спочатку видали питання.",
                            )
                            self._show_admin_topics_menu(chat_id)
                            self.api.answer_callback_query(callback_query["id"], "Є питання")

                            student.awaiting_delete_action = False
                            student.delete_action_mode = None
                            student.delete_action_source = None
                            self._persist_students()
                            return

                        deleted = self._delete_topic(resolved_topic_id)
                        if deleted:
                            self.api.send_message(chat_id, "Тему видалено.")
                            self._show_admin_topics_menu(chat_id)

                        self.api.answer_callback_query(callback_query["id"], "Тему видалено" if deleted else "Не знайдено")
                    else:
                        self.api.answer_callback_query(callback_query["id"], "Не знайдено")

                    student.awaiting_delete_action = False
                    student.delete_action_mode = None
                    student.delete_action_source = None
                    self._persist_students()
                    return

                elif student.delete_action_mode == "purge_topic" and mode == "purge_topic" and student.delete_action_source == target_id:
                    resolved_topic_id = self._resolve_topic_id(target_id)
                    topic = self._topic_by_id(resolved_topic_id) if resolved_topic_id else None

                    if topic:
                        self.questions = [
                            question for question in self.questions if question.topic_id != resolved_topic_id
                        ]
                        self.questions_store.save(
                            [
                                {
                                    "id": q.id,
                                    "topic_id": q.topic_id,
                                    "type": q.type,
                                    "question": q.question,
                                    "options": q.options,
                                    "answer": q.answer,
                                    "explanation": q.explanation,
                                    "image": q.image,
                                }
                                for q in self.questions
                            ]
                        )

                        deleted = self._delete_topic(resolved_topic_id)
                        if deleted:
                            self.api.send_message(chat_id, "Тему та всі питання в ній видалено.")
                            self._show_admin_topics_menu(chat_id)
                        self.api.answer_callback_query(callback_query["id"], "Видалено" if deleted else "Не знайдено")

                    student.awaiting_delete_action = False
                    student.delete_action_mode = None
                    student.delete_action_source = None
                    self._persist_students(only_user_id=student.user_id)
                    return

                self.api.answer_callback_query(callback_query["id"], "Немає підтвердження")
                return

        if data == "main_menu":
            if student.status != "approved" and user["id"] not in self.admin_user_ids:
                self.api.send_message(chat_id, "Твої дані ще не схвалено адміністрацією.")
                self.api.answer_callback_query(callback_query["id"], "Доступ не відкрито")
                return
            # Leaving any import-related UI: clear stale DOCX import flags.
            student.awaiting_docx_import = False
            student.awaiting_docx_topic_id = None
            self._persist_students(only_user_id=student.user_id)

            self._show_main_menu(chat_id, user["id"])
            self.api.answer_callback_query(callback_query["id"], "Відкрито меню")
            return
        if data == "back_to_topics":
            if student.status != "approved" and user["id"] not in self.admin_user_ids:
                self.api.send_message(chat_id, "Твої дані ще не схвалено адміністрацією.")
                self.api.answer_callback_query(callback_query["id"], "Доступ не відкрито")
                return
            # Leaving any import-related UI: clear stale DOCX import flags.
            student.awaiting_docx_import = False
            student.awaiting_docx_topic_id = None
            self._persist_students(only_user_id=student.user_id)

            self.api.send_message(chat_id, "Оберіть тему:", reply_markup=self._build_topics_keyboard())
            self.api.answer_callback_query(callback_query["id"], "Відкрито список тем")
            return
        if data.startswith("import_topic:"):
            try:
                user_id_int = int(user["id"])
            except (TypeError, ValueError):
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            if user_id_int not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            topic_id = data.split(":", 1)[1]
            topic = self._topic_by_id(topic_id)
            if not topic or not topic.active:
                self.api.answer_callback_query(callback_query["id"], "Тему не знайдено")
                return
            student.awaiting_docx_import = True
            student.awaiting_docx_topic_id = topic_id
            self._persist_students()
            self.api.send_message(chat_id, f"Надішли .docx файлом для теми «{topic.name}».")
            self.api.answer_callback_query(callback_query["id"], f"Очікую DOCX для {topic.name}")
            return
        if data == "topic:add":
            try:
                user_id_int = int(user["id"])
            except (TypeError, ValueError):
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            if user_id_int not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            student.awaiting_topic_action = True
            student.topic_action_mode = "add"
            student.topic_action_source = None
            self._persist_students()
            self.api.send_message(chat_id, "Введи назву нової теми")
            self.api.answer_callback_query(callback_query["id"], "Очікую назву теми")
            return
        if data.startswith("topic:"):
            topic_id = data.split(":", 1)[1]
            student.selected_topic_ids = [topic_id]
            self._persist_students()
            self._start_test(student, topic_id)
            self.api.answer_callback_query(callback_query["id"], f"Починаю тему: {self._topic_name(topic_id)}")
            return
        if data == "restart_test":
            topic_id = student.current_test_topic_id or (student.selected_topic_ids[0] if student.selected_topic_ids else None)
            self._start_test(student, topic_id)
            self.api.answer_callback_query(callback_query["id"], "Тест перезапущено")
            return
        if data == "student:mycard":
            # Only approved students can view their own card.
            if student.status != "approved":
                self.api.answer_callback_query(callback_query["id"], "Доступ не відкрито")
                self.api.send_message(
                    chat_id,
                    "Твої дані ще не схвалено адміністрацією.",
                    reply_markup=self._build_back_to_main_keyboard(),
                )
                return

            full_name = (
                student.full_name
                or f"{student.first_name} {student.last_name}".strip()
                or str(student.user_id)
            )

            analytics = self.stats_service.compute_student_analytics(
                user_id=student.user_id,
                full_name=full_name,
                status=student.status,
            )
            text = self.stats_service.format_student_profile(analytics)

            keyboard = {
                "inline_keyboard": [
                    [{"text": "🏠 Головне меню", "callback_data": "main_menu"}]
                ]
            }
            self.api.send_message(chat_id, text, reply_markup=keyboard)
            self.api.answer_callback_query(callback_query["id"], "Відкрито картку учня")
            return

        if data.startswith("student:view:"):
            try:
                user_id_int = int(user["id"])
            except (TypeError, ValueError):
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            if user_id_int not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            target_id = data.split(":", 2)[2]
            target_student = self.students.get(target_id)
            if target_student:
                self._show_student_details(chat_id, target_student)
                self.api.answer_callback_query(callback_query["id"], "Відкрито картку учня")
            else:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
            return
        if data.startswith("student:approve:"):
            if user["id"] not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return
            target_id = data.split(":", 2)[2]
            target_student = self.students.get(target_id)
            if target_student and target_student.status != "deleted":
                # Ensure the student is actually pending approval — don't approve
                # a student who was rejected and then re-created by /start without
                # re-entering their name (issue: tombstone is cleared early in _handle_start).
                if target_student.status != "pending_approval":
                    self.api.answer_callback_query(callback_query["id"], "Учень не очікує схвалення")
                    return
                target_student.status = "approved"
                self._persist_students()
                self._show_student_details(chat_id, target_student)

                # notify student
                if getattr(target_student, "chat_id", None) is not None:
                    try:
                        self.api.send_message(
                            target_student.chat_id,
                            "Твої дані схвалено. Доступ відкрито.",
                            reply_markup=self._build_back_to_main_keyboard(),
                        )
                    except RuntimeError as exc:
                        print(f"[student approve notify] failed chat_id={target_student.chat_id}: {exc}")

                # notify all admins
                self._notify_admins(
                    f"✅ Учня схвалено: {target_student.full_name or f'Учень {target_student.user_id}'} (ID: {target_student.user_id})"
                )
                self.api.answer_callback_query(callback_query["id"], "Учня схвалено")
            else:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
            return
        if data.startswith("student:block:"):
            if user["id"] not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return

            target_id_raw = data.split(":", 2)[2]
            try:
                target_id_int = int(target_id_raw)
                target_id = str(target_id_int)
            except (TypeError, ValueError):
                target_id_int = None
                target_id = target_id_raw

            # allow blocking even other admins

            target_student = self.students.get(target_id)
            if not target_student:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                return

            target_student.status = "blocked"
            # stop active test for this student
            target_student.current_test = []
            target_student.current_index = 0
            target_student.current_question_id = None
            target_student.current_question_message_id = None
            print(f"[admin] block student target_id={target_id} -> current_question_id=None")
            self._persist_students()
            self._show_student_details(chat_id, target_student)
            self.api.answer_callback_query(callback_query["id"], "Учня заблоковано")
            return
        if data.startswith("student:reject:"):
            if user["id"] not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return

            target_id_raw = data.split(":", 2)[2]
            try:
                target_id_int = int(target_id_raw)
                target_id = str(target_id_int)
            except (TypeError, ValueError):
                target_id_int = None
                target_id = target_id_raw

            target_student = self.students.get(target_id)
            if not target_student:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                return

            if target_id in self.students:
                del self.students[target_id]
            if target_id_int is not None:
                self.sessions_store.delete_student(target_id_int)
                self.results_store.delete_student_history(target_id_int)
            self.deleted_student_keys.add(target_id)
            self._persist_state()
            self._persist_students()

            self.api.edit_message_text(
                chat_id=chat_id,
                message_id=message["message_id"],
                text=f"🚫 Запит від учня {target_student.full_name or target_id} відхилено і видалено.",
                reply_markup={"inline_keyboard": []}
            )
            self.api.answer_callback_query(callback_query["id"], "Запит відхилено")
            
            if getattr(target_student, "chat_id", None) is not None:
                try:
                    self.api.send_message(
                        target_student.chat_id,
                        "Твій запит було відхилено адміністратором."
                    )
                except RuntimeError as exc:
                    print(f"[student reject notify] failed chat_id={target_student.chat_id}: {exc}")
            
            self._notify_admins(
                f"🚫 Запит учня відхилено: {target_student.full_name or f'Учень {target_student.user_id}'} (ID: {target_student.user_id})"
            )
            return
        if data.startswith("student:unblock:"):
            if user["id"] not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return

            target_id_raw = data.split(":", 2)[2]
            try:
                target_id_int = int(target_id_raw)
                target_id = str(target_id_int)
            except (TypeError, ValueError):
                target_id_int = None
                target_id = target_id_raw

            target_student = self.students.get(target_id)
            if not target_student:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                return

            target_student.status = "approved"
            self._persist_students()
            self._show_student_details(chat_id, target_student)

            # notify student
            if getattr(target_student, "chat_id", None) is not None:
                try:
                    self.api.send_message(
                        target_student.chat_id,
                        "Твій акаунт розблоковано. Доступ відкрито.",
                        reply_markup=self._build_back_to_main_keyboard(),
                    )
                except RuntimeError as exc:
                    print(f"[student unblock notify] failed chat_id={target_student.chat_id}: {exc}")

            self.api.answer_callback_query(callback_query["id"], "Учня розблоковано")
            return
        if data.startswith("student:delete:"):
            if user["id"] not in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Немає прав")
                return

            target_id_raw = data.split(":", 2)[2]
            try:
                target_id = str(int(target_id_raw))
            except (TypeError, ValueError):
                target_id = target_id_raw

            target_student = self.students.get(target_id)
            if not target_student:
                self.api.answer_callback_query(callback_query["id"], "Учня не знайдено")
                return

            # Don't allow deleting an admin account.
            try:
                target_id_int = int(target_id)
            except (TypeError, ValueError):
                target_id_int = None
            if target_id_int is not None and target_id_int in self.admin_user_ids:
                self.api.answer_callback_query(callback_query["id"], "Не можна видалити адміністратора")
                return

            self.api.send_message(
                chat_id,
                f"Видалити учня «{target_student.full_name or 'без імені'}» (ID: {target_student.user_id})?",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "Так, видалити", "callback_data": f"admin:confirm_delete:student:{target_id}"}],
                        [{"text": "Ні", "callback_data": f"student:view:{target_id}"}],
                    ]
                },
            )
            self.api.answer_callback_query(callback_query["id"], "")
            return

        if data.startswith("answer:"):
            if not student.current_question_id:
                self.api.answer_callback_query(callback_query["id"], "Немає активного питання")
                return

            if student.status != "approved":
                self.api.answer_callback_query(callback_query["id"], "Доступ заборонено")
                return

            if self._time_is_up(student):
                self._finish_test_due_to_timeout(student)
                self.api.answer_callback_query(callback_query["id"], "Час вийшов")
                return
            question = self._find_question(student.current_question_id)
            if not question:
                self.api.answer_callback_query(callback_query["id"], "Питання не знайдено")
                return

            compact_mode = self._compact_mode_for_question(question)

            timer_line = ""
            if student.current_test_started_at is not None and student.current_test_duration_seconds is not None:
                elapsed = int(time.time() - float(student.current_test_started_at))
                remaining = max(0, int(student.current_test_duration_seconds) - elapsed)
                timer_line = f"\n⏳ Залишилось часу: {remaining // 60} хв {remaining % 60} с"

            raw = data.split(":", 1)[1]
            if question.type == "matching":
                left_count = len(question.options) // 2 if len(question.options) // 2 else len(question.options)
                if left_count > 0 and len(student.matching_pairs) >= left_count and raw not in {"submit", "reset"}:
                    self.api.answer_callback_query(callback_query["id"], "Усі пари вже зіставлено. Використай «Підтвердити вибір» або «Скинути».")
                    return
            if question.type == "matching":
                half = len(question.options) // 2
                left_count = half if half else len(question.options)
                right_count = len(question.options) - left_count
                left_map = student.shuffled_matching_left if student.shuffled_matching_left else list(range(left_count))
                right_map = student.shuffled_matching_right if student.shuffled_matching_right else list(range(right_count))
                left_options = question.options[:half] if half else question.options
                right_options = question.options[half:] if half else []
                shuffled_left_options = [left_options[i] for i in left_map if 0 <= i < len(left_options)]
                shuffled_right_options = [right_options[i] for i in right_map if 0 <= i < len(right_options)]

                if raw == "submit":
                    # Convert shuffled indices back to original indices for grading
                    # left_map[callback_idx] = original_index for left, right_map similarly for right
                    pairs = [(left_map[left] + 1, right_map[right] + 1) for left, right in sorted(student.matching_pairs.items())]
                    self._grade_matching_question(student, pairs)
                    student.matching_pairs = {}
                    student.matching_selected_left = None
                    self._persist_students(only_user_id=student.user_id)
                    self.api.answer_callback_query(callback_query["id"], "Відповідь отримано")
                    return

                if raw == "reset":
                    if compact_mode and not student.matching_pairs and student.matching_selected_left is None:
                        self.api.answer_callback_query(callback_query["id"], "")
                        return
                    student.matching_pairs = {}
                    student.matching_selected_left = None
                    self._persist_students(only_user_id=student.user_id)

                    self.api.edit_message_text(
                        chat_id,
                        message["message_id"],
                        (f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}\nНатискай спочатку лівий номер, потім праву букву.{timer_line}"
                              + (f"\n\n{self._render_compact_options_text(question, matching_left_map=left_map, matching_right_map=right_map)}" if compact_mode else "")
                          + f"\n\nПари скинуто"),
                        reply_markup=self._build_keyboard(
                            shuffled_left_options + shuffled_right_options,
                            question_type="matching",
                            matching_pairs={},
                            matching_selected_left=None,
                            compact_mode=compact_mode,
                            matching_left_map=left_map,
                            matching_right_map=right_map,
                        ),
                    )
                    self.api.answer_callback_query(callback_query["id"], "Скинуто")
                    return

                parts = data.split(":")
                if len(parts) != 3:
                    self.api.answer_callback_query(callback_query["id"], "Невідома кнопка")
                    return

                side, raw_index = parts[1], parts[2]
                try:
                    index = int(raw_index)
                except ValueError:
                    self.api.answer_callback_query(callback_query["id"], "Невідома кнопка")
                    return

                half = len(question.options) // 2
                left_count = half if half else len(question.options)
                right_count = len(question.options) - left_count
                left_map = student.shuffled_matching_left if student.shuffled_matching_left else list(range(left_count))
                right_map = student.shuffled_matching_right if student.shuffled_matching_right else list(range(right_count))

                if side == "left":
                    if index < 0 or index >= left_count:
                        self.api.answer_callback_query(callback_query["id"], "Невірний номер")
                        return
                    if left_count > 0 and len(student.matching_pairs) >= left_count:
                        self.api.answer_callback_query(callback_query["id"], "Усі пари вже зіставлено. Використай «Підтвердити вибір» або «Скинути».")
                        return
                    if student.matching_selected_left == index:
                        student.matching_selected_left = None
                        self._persist_students(only_user_id=student.user_id)
                        pairs_text = ", ".join(
                            str(left + 1) + chr(ord("a") + right)
                            for left, right in sorted(student.matching_pairs.items())
                        ) or "нічого"
                        self.api.edit_message_text(
                            chat_id,
                            message["message_id"],
                            (f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}\nНатискай спочатку лівий номер, потім праву букву.{timer_line}"
                              + (f"\n\n{self._render_compact_options_text(question, matching_left_map=left_map, matching_right_map=right_map)}" if compact_mode else "")
                             + f"\n\nПари: {pairs_text}"),
                            reply_markup=self._build_keyboard(
                                shuffled_left_options + shuffled_right_options,
                                question_type="matching",
                                matching_pairs=student.matching_pairs,
                                matching_selected_left=student.matching_selected_left,
                                compact_mode=compact_mode,
                            ),
                        )
                        self.api.answer_callback_query(callback_query["id"], "Знято вибір")
                        return

                    else:
                        student.matching_selected_left = index
                        self._persist_students(only_user_id=student.user_id)
                        pairs_text = ", ".join(
                            str(left + 1) + chr(ord("a") + right)
                            for left, right in sorted(student.matching_pairs.items())
                        ) or "нічого"
                        self.api.edit_message_text(
                            chat_id,
                            message["message_id"],
                            (f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}\nНатискай спочатку лівий номер, потім праву букву.{timer_line}"
                             + (f"\n\n{self._render_compact_options_text(question, matching_left_map=left_map, matching_right_map=right_map)}" if compact_mode else "")
                              + f"\n\nПари: {pairs_text}"),
                            reply_markup=self._build_keyboard(
                                shuffled_left_options + shuffled_right_options,
                                question_type="matching",
                                matching_pairs=student.matching_pairs,
                                matching_selected_left=student.matching_selected_left,
                                compact_mode=compact_mode,
                            ),
                        )
                        self.api.answer_callback_query(callback_query["id"], f"Обрано {index + 1}")
                        return

                if side == "right":
                    if index < 0 or index >= right_count:
                        self.api.answer_callback_query(callback_query["id"], "Невірна літера")
                        return
                    if left_count > 0 and len(student.matching_pairs) >= left_count:
                        self.api.answer_callback_query(callback_query["id"], "Усі пари вже зіставлено. Використай «Підтвердити вибір» або «Скинути».")
                        return

                    chosen_left = next((left_index for left_index, chosen_right in student.matching_pairs.items() if chosen_right == index), None)
                    if student.matching_selected_left is None:
                        if len(student.matching_pairs) >= left_count and left_count > 0:
                            self.api.answer_callback_query(callback_query["id"], "Усі пари вже зіставлено. Використай «Підтвердити вибір» або «Скинути».")
                        else:
                            self.api.answer_callback_query(callback_query["id"], "Спочатку обери номер зліва")
                        return

                    if student.matching_selected_left in student.matching_pairs and student.matching_pairs[student.matching_selected_left] == index:
                        self.api.answer_callback_query(callback_query["id"], "Ця пара вже зафіксована")
                        return

                    if chosen_left is not None:
                        self.api.answer_callback_query(callback_query["id"], "Ця літера вже використана. Натисни «Скинути», щоб змінити.")
                        return
                    if len(student.matching_pairs) >= left_count and left_count > 0:
                        self.api.answer_callback_query(callback_query["id"], "Усі пари вже зіставлено. Використай «Підтвердити вибір» або «Скинути».")
                        return

                    student.matching_pairs[student.matching_selected_left] = index
                    student.matching_selected_left = None
                    self._persist_students(only_user_id=student.user_id)

                    all_paired = len(student.matching_pairs) >= left_count and left_count > 0
                    pairs_text = ", ".join(
                        f"{left + 1}{chr(ord('a') + right)}"
                        for left, right in sorted(student.matching_pairs.items())
                    ) or "нічого"
                    question_text = f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}\nНатискай спочатку лівий номер, потім праву букву.{timer_line}"
                    if compact_mode:
                        question_text += f"\n\n{self._render_compact_options_text(question, matching_left_map=left_map, matching_right_map=right_map)}"
                    if all_paired:
                        question_text += "\n\n✅ Усі пари відмічено. Тепер доступне лише підтвердження або скидання."
                    question_text += f"\n\nПари: {pairs_text}"

                    self.api.edit_message_text(
                        chat_id,
                        message["message_id"],
                        question_text,
                        reply_markup=self._build_keyboard(
                            shuffled_left_options + shuffled_right_options,
                            question_type="matching",
                            matching_pairs=student.matching_pairs,
                            matching_selected_left=student.matching_selected_left,
                            compact_mode=compact_mode,
                        ),
                    )
                    self.api.answer_callback_query(callback_query["id"], f"Пара: {pairs_text}")
                    return

                self.api.answer_callback_query(callback_query["id"], "Невідома кнопка")
                return

            if raw == "submit":
                if question.type == "multi":
                    self._grade_question(student, set(student.pending_multi_answers))
                    student.pending_multi_answers = []
                    self._persist_students(only_user_id=student.user_id)
                self.api.answer_callback_query(callback_query["id"], "Відповідь отримано")
                return

            try:
                selected = int(raw)
            except ValueError:
                self.api.answer_callback_query(callback_query["id"], "Невідома кнопка")
                return
            if question.type == "multi":
                original_selected = student.shuffled_options[selected] if 0 <= selected < len(student.shuffled_options) else selected
                if original_selected in student.pending_multi_answers:
                    student.pending_multi_answers.remove(original_selected)
                else:
                    student.pending_multi_answers.append(original_selected)
                self._persist_students(only_user_id=student.user_id)
                # Keep selection visible via highlighted buttons/checkboxes, not by re-rendering the selected text.
                compact_mode = self._compact_mode_for_question(question)
                shuffled_options = [question.options[i] for i in student.shuffled_options]

                updated_text = f"Питання {student.current_index + 1}/{len(student.current_test)}\n\n{question.question}"

                # Preserve timer line on every answer click.
                if student.current_test_started_at is not None and student.current_test_duration_seconds is not None:
                    elapsed = int(time.time() - float(student.current_test_started_at))
                    remaining = max(0, int(student.current_test_duration_seconds) - elapsed)
                    updated_text += f"\n⏳ Залишилось часу: {remaining // 60} хв {remaining % 60} с"

                if compact_mode:
                    compact_options_pattern = r'^[\s\.\:\-\u2013\u2014\u2022•]+\s*'
                    opts_lines = "\n".join(
                        f"{i + 1}) {re.sub(compact_options_pattern, '', str(opt)).strip()}"
                        for i, opt in enumerate(shuffled_options)
                    )
                    updated_text += f"\n\nВаріанти:\n{opts_lines}"

                self.api.edit_message_text(
                    chat_id,
                    message["message_id"],
                    updated_text,
                    reply_markup=self._build_keyboard(
                        shuffled_options,
                        question_type="multi",
                        selected_indexes={student.shuffled_options.index(i) for i in student.pending_multi_answers if i in student.shuffled_options},
                        compact_mode=compact_mode,
                    ),
                )
                self.api.answer_callback_query(callback_query["id"], "Вибір збережено")
                return
            original_selected = student.shuffled_options[selected] if 0 <= selected < len(student.shuffled_options) else selected
            self._grade_question(student, {original_selected})
            self.api.answer_callback_query(callback_query["id"], "Відповідь отримано")
            return
        self.api.answer_callback_query(callback_query["id"], "Невідома кнопка")

    def _handle_admin_command(self, message: dict):
        chat = message["chat"]
        user = message["from"]
        text = message.get("text", "")
        if user["id"] not in self.admin_user_ids:
            return
        if text.startswith("/students"):
            self.api.send_message(chat["id"], "🏆 Рейтинг учнів", reply_markup=self._build_students_keyboard())
        elif text.startswith("/approve"):
            parts = text.split()
            if len(parts) != 2:
                self.api.send_message(chat["id"], "Використання: /approve <user_id>")
                return
            student = self.students.get(parts[1])
            if not student or student.status == "deleted":
                self.api.send_message(chat["id"], "Учня не знайдено.")
                return
            student.status = "approved"
            self._persist_students()
            if getattr(student, "chat_id", None) is not None:
                try:
                    self.api.send_message(
                        student.chat_id,
                        "Твої дані схвалено. Доступ відкрито.",
                        reply_markup=self._build_back_to_main_keyboard(),
                    )
                except Exception as exc:
                    logger.warning("Failed to notify approved student %s: %s", student.user_id, exc)
            self.api.send_message(chat["id"], f"Учню {student.full_name} надано доступ.")
        elif text.startswith("/results"):
            parts = text.split()
            if len(parts) == 1:
                self._send_results_report(chat["id"])
            elif len(parts) == 2 and parts[1].isdigit():
                self._send_results_report(chat["id"], int(parts[1]))
            else:
                self.api.send_message(chat["id"], "Використання: /results або /results <user_id>")
        elif text.startswith("/settime"):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                self.api.send_message(chat["id"], "Використання: /settime <minutes>")
                return
            minutes = max(1, int(parts[1]))
            self.test_duration_seconds = minutes * 60
            self._persist_state()
            self.api.send_message(chat["id"], f"Час тесту встановлено на {minutes} хв.")
        elif text.startswith("/hardest"):
            top = self.results_store.hardest_questions_global(limit=5, min_attempts=5)
            if not top:
                self.api.send_message(chat["id"], "Немає достатньо даних для рейтингу (потрібно ≥ 5 спроб на питання).")
                return

            lines = ["🧠 Рейтинг найважчих питань (за точністю):"]
            for idx, (_canonical_key, _topic_id, total_attempts, correct_attempts, accuracy, question_text) in enumerate(top, start=1):
                q_text = str(question_text or "").strip() or str(_canonical_key)
                # Keep message readable: limit per-question text length.
                if len(q_text) > 220:
                    q_text = q_text[:217] + "..."

                lines.append(
                    f"{idx}) {q_text}\n"
                    f"   Точність: {accuracy * 100:.0f}% ({correct_attempts}/{total_attempts})"
                )

            self.api.send_message(chat["id"], "\n\n".join(lines))
            return

        elif text.startswith("/reminders"):
            parts = text.split(maxsplit=2)
            if text == "/reminders show":
                enabled = bool(getattr(self, "reminders_enabled", False))
                times = getattr(self, "reminder_times", [])
                self.api.send_message(
                    chat["id"],
                    f"Нагадування: {'увімкнені' if enabled else 'вимкнені'}\nЧас: {', '.join(times) if times else '—'}",
                )
                return

            if len(parts) != 2 or parts[1] not in {"on", "off"}:
                self.api.send_message(chat["id"], 'Використання: /reminders on|off або /reminders show')
                return

            self.reminders_enabled = parts[1] == "on"
            self._persist_state()
            self.api.send_message(chat["id"], f"Нагадування: {'увімкнено' if self.reminders_enabled else 'вимкнено'}.")
            return

        elif text.startswith("/remindertimes"):
            parts = text.split(maxsplit=1)
            if len(parts) != 2:
                self.api.send_message(chat["id"], 'Використання: /remindertimes <HH:MM,HH:MM,...>')
                return

            raw_times = parts[1].split(",")
            normalized_times: List[str] = []
            for t in raw_times:
                norm = self._normalize_hhmm(t)
                if norm and norm not in normalized_times:
                    normalized_times.append(norm)

            if not normalized_times:
                self.api.send_message(chat["id"], "Не вдалося розпізнати час. Приклад: /remindertimes 09:15,21:30")
                return

            self.reminder_times = normalized_times
            self._persist_state()
            self.api.send_message(chat["id"], f"Час нагадувань оновлено: {', '.join(self.reminder_times)}.")
            return

        else:
            self._send_admin_help(chat["id"])

    def process_update(self, update: dict):
        if "message" in update:
            message = update["message"]
            if message.get("document"):
                self._handle_document(message)
                return
            text = message.get("text", "").strip()
            student = self._get_student(message["from"]["id"], message["chat"]["id"])
            if text.startswith("/start"):
                self._handle_start(message)
                return
            if (
                student.awaiting_topic_action
                or student.awaiting_name
                or student.awaiting_docx_topic_id
                or student.awaiting_admin_edit_last_name
                or student.awaiting_admin_edit_first_name
            ):
                self._handle_text(message)
                return

            # Admin remindertimes input must be accepted even if an admin is currently inside a quiz
            # (otherwise we hit the "Для відповіді користуйся кнопками." branch).
            try:
                user_id_int = int(message["from"]["id"])
            except (TypeError, ValueError, KeyError):
                user_id_int = None

            if user_id_int is not None and user_id_int in getattr(self, "awaiting_remindertimes_admin_user_ids", set()):
                self._handle_text(message)
                return

            if text.startswith("/menu"):
                if student.status == "new":
                    self.api.send_message(message["chat"]["id"], "Спочатку натисни /start один раз.")
                elif student.status == "approved":
                    self._show_main_menu(message["chat"]["id"], message["from"]["id"])
                else:
                    self.api.send_message(message["chat"]["id"], "Твої дані ще не схвалено адміністрацією.")
                return
            if (
                text.startswith("/students")
                or text.startswith("/approve")
                or text.startswith("/results")
                or text.startswith("/settime")
                or text.startswith("/admin")
                or text.startswith("/hardest")
                or text.startswith("/reminders")
                or text.startswith("/remindertimes")
            ):
                self._handle_admin_command(message)
                return
            if student.current_question_id:
                question = self._find_question(student.current_question_id)
                if question and question.type == "matching":
                    self._grade_matching_text_input(student, text)
                else:
                    self.api.send_message(message["chat"]["id"], "Для відповіді користуйся кнопками.")
                return
            self._handle_text(message)
            return
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])

    def run(self):
        offset = None
        while True:
            try:
                updates = self.api.get_updates(offset)
                self._check_and_send_reminders()
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        self.process_update(update)
                    except Exception:
                        logger.exception("Error processing update %s", update.get("update_id"))
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    logger.warning("Telegram conflict: another bot instance is already running.")
                else:
                    logger.warning("Telegram HTTP error %s: %s", exc.code, exc)
                self._check_and_send_reminders()
                time.sleep(POLL_INTERVAL_SECONDS)
            except urllib.error.URLError as exc:
                logger.warning("Telegram network error: %s", exc)
                self._check_and_send_reminders()
                time.sleep(POLL_INTERVAL_SECONDS)
            except Exception:
                logger.exception("Unexpected error in polling loop")
                self._check_and_send_reminders()
                time.sleep(POLL_INTERVAL_SECONDS)


def ensure_default_files():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not QUESTIONS_FILE.exists():
        QUESTIONS_FILE.write_text("[]", encoding="utf-8")
    if not ADMINS_FILE.exists():
        ADMINS_FILE.write_text(json.dumps({"admin_user_ids": []}, ensure_ascii=False, indent=2), encoding="utf-8")
    if not STUDENTS_FILE.exists():
        STUDENTS_FILE.write_text("{}", encoding="utf-8")
    if not STATE_FILE.exists():
        STATE_FILE.write_text("{}", encoding="utf-8")
    if not TOPICS_FILE.exists():
        TOPICS_FILE.write_text("[]", encoding="utf-8")


def main():
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    ensure_default_files()
    bot = QuizBot()
    bot.run()


if __name__ == "__main__":
    main()
