from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional


@dataclass(frozen=True)
class StudentAnalytics:
    user_id: int
    full_name: str
    status: str
    total_attempts: int
    best_score: int
    last_score: int
    avg_score: float
    topic_accuracy: Dict[str, float]  # topic_id -> accuracy [0..1]
    best_questions_count: int = 10
    last_questions_count: int = 10
    best_percent: int = 0
    last_percent: int = 0
    avg_percent: int = 0


class StatsService:
    """
    Lightweight analytics + admin UI helpers.

    NOTE: The main bot wraps calls in try/except and falls back to legacy UI,
    so this service must be robust and never throw for missing/empty data.
    """

    def __init__(
        self,
        results_store: Any,
        sessions_store: Any,
        topic_name_fn: Callable[[str], str],
        default_test_length: int,
    ):
        self._results_store = results_store
        self._sessions_store = sessions_store
        self._topic_name_fn = topic_name_fn
        self._default_test_length = int(default_test_length)

    @staticmethod
    def _safe_str(value: Any) -> str:
        return str(value) if value is not None else ""

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def compute_student_analytics(
        self,
        user_id: int,
        full_name: str = "",
        status: str = "",
    ) -> StudentAnalytics:
        user_id = self._safe_int(user_id)
        full_name = full_name or f"ID {user_id}"
        status = status or ""

        total_attempts = 0
        best_score = 0
        best_questions_count = max(1, self._default_test_length)
        best_percent = 0
        last_score = 0
        last_questions_count = max(1, self._default_test_length)
        last_percent = 0
        avg_score = 0.0
        avg_percent = 0

        # results_store API (as implemented in bot.py)
        try:
            total_attempts = int(self._results_store.user_result_count(user_id))
        except Exception:
            total_attempts = 0

        try:
            topic_accuracy = self._results_store.topic_accuracy(user_id)
        except Exception:
            topic_accuracy = {}

        try:
            rows = self._results_store.user_results(user_id) or []
        except Exception:
            rows = []

        if rows:
            # Each row shape: (id, user_id, full_name, score, attempts, topic_id, topic_name, created_at[, questions_count])
            scores: List[int] = []
            q_counts: List[int] = []
            best_ratio = -1.0
            for idx, row in enumerate(rows):
                try:
                    sc = int(row[3])
                    qc = max(1, self._safe_int(row[8], self._default_test_length)) if len(row) > 8 else max(1, self._default_test_length)
                except Exception:
                    continue
                scores.append(sc)
                q_counts.append(qc)
                ratio = float(sc) / float(qc)
                if idx == 0 or (ratio > best_ratio) or (ratio == best_ratio and sc > best_score):
                    best_ratio = ratio
                    best_score = sc
                    best_questions_count = qc
                    best_percent = int(round(ratio * 100))
                if idx == 0:
                    last_score = sc
                    last_questions_count = qc
                    last_percent = int(round(ratio * 100))
            if scores:
                avg_score = float(sum(scores)) / float(len(scores))
                avg_percent = int(round((float(sum(scores)) / float(max(1, sum(q_counts)))) * 100))

        # Keep topic_accuracy as returned (ratio 0..1)
        return StudentAnalytics(
            user_id=user_id,
            full_name=full_name,
            status=status,
            total_attempts=total_attempts,
            best_score=best_score,
            last_score=last_score,
            avg_score=avg_score,
            topic_accuracy={str(k): float(v) for k, v in (topic_accuracy or {}).items()},
            best_questions_count=best_questions_count,
            last_questions_count=last_questions_count,
            best_percent=best_percent,
            last_percent=last_percent,
            avg_percent=avg_percent,
        )

    def format_student_profile(self, analytics: StudentAnalytics | Dict[str, Any]) -> str:
        default_q = max(1, self._default_test_length)
        if isinstance(analytics, dict):
            # tolerate old/partial shape
            user_id = self._safe_int(analytics.get("user_id", 0))
            full_name = self._safe_str(analytics.get("full_name", "")) or f"ID {user_id}"
            status = self._safe_str(analytics.get("status", ""))
            total_attempts = self._safe_int(analytics.get("total_attempts", 0))
            best_score = self._safe_int(analytics.get("best_score", 0))
            last_score = self._safe_int(analytics.get("last_score", 0))
            avg_score = float(analytics.get("avg_score", 0.0) or 0.0)
            topic_accuracy = {str(k): float(v) for k, v in (analytics.get("topic_accuracy", {}) or {}).items()}
            best_questions_count = max(1, self._safe_int(analytics.get("best_questions_count", default_q), default_q))
            last_questions_count = max(1, self._safe_int(analytics.get("last_questions_count", default_q), default_q))
            percent_best = self._safe_int(
                analytics.get("best_percent"),
                int(round((best_score / best_questions_count) * 100)),
            ) if "best_percent" in analytics else int(round((best_score / best_questions_count) * 100))
            percent_last = self._safe_int(
                analytics.get("last_percent"),
                int(round((last_score / last_questions_count) * 100)),
            ) if "last_percent" in analytics else int(round((last_score / last_questions_count) * 100))
            percent_avg = self._safe_int(
                analytics.get("avg_percent"),
                int(round((avg_score / default_q) * 100)) if avg_score else 0,
            ) if "avg_percent" in analytics else (int(round((avg_score / default_q) * 100)) if avg_score else 0)
        else:
            user_id = analytics.user_id
            full_name = analytics.full_name
            status = analytics.status
            total_attempts = analytics.total_attempts
            best_score = analytics.best_score
            last_score = analytics.last_score
            avg_score = analytics.avg_score
            topic_accuracy = analytics.topic_accuracy
            best_questions_count = max(1, analytics.best_questions_count)
            last_questions_count = max(1, analytics.last_questions_count)
            percent_best = analytics.best_percent
            percent_last = analytics.last_percent
            percent_avg = analytics.avg_percent

        # Topic stats: show top 3 accuracies (if any)
        topic_lines: List[str] = []
        try:
            sorted_items = sorted(topic_accuracy.items(), key=lambda kv: kv[1], reverse=True)
            for topic_id, acc in sorted_items[:3]:
                topic_name = self._topic_name_fn(topic_id) if self._topic_name_fn else topic_id
                percent = int(round(float(acc) * 100))
                topic_lines.append(f"• {topic_name}: {percent}%")
        except Exception:
            topic_lines = []

        lines = [
            "📌 Карточка учня:",
            f"• Ім'я: {full_name}",
            f"• ID: {user_id}",
            f"• Статус: {status or '—'}",
            f"• Спроб: {total_attempts}",
            f"• Найкраще: {best_score}/{best_questions_count} ({percent_best}%)",
            f"• Останній тест: {last_score}/{last_questions_count} ({percent_last}%)",
            f"• Середній: {avg_score:.1f}/{default_q} ({percent_avg}%)",
        ]

        if topic_lines:
            lines.append("• Точність по темах (топ):")
            lines.extend(topic_lines)

        return "\n".join(lines)

    def build_students_ranking_buttons(self, students_for_ranking: Iterable[Any]) -> Dict[str, Any]:
        """
        Returns Telegram inline_keyboard structure:
        { "inline_keyboard": [[{"text": ..., "callback_data": ...}], ...] }
        """
        keyboard_rows: List[List[Dict[str, str]]] = []
        try:
            students = list(students_for_ranking or [])
        except Exception:
            students = []

        analytics_by_uid: Dict[int, Optional[StudentAnalytics]] = {}
        for student in students:
            user_id = self._safe_int(getattr(student, "user_id", 0))
            if user_id not in analytics_by_uid:
                try:
                    analytics_by_uid[user_id] = self.compute_student_analytics(user_id=user_id)
                except Exception:
                    analytics_by_uid[user_id] = None

        def score_key(student: Any) -> float:
            user_id = self._safe_int(getattr(student, "user_id", 0))
            analytics = analytics_by_uid.get(user_id)
            return float(analytics.avg_score) if analytics is not None else 0.0

        try:
            students_sorted = sorted(students, key=score_key, reverse=True)
        except Exception:
            students_sorted = list(students)

        for student in students_sorted:
            user_id = self._safe_int(getattr(student, "user_id", 0))
            full_name = self._safe_str(getattr(student, "full_name", "")) or self._safe_str(
                getattr(student, "first_name", "")
            )
            if not full_name:
                full_name = f"{user_id}"

            # status icon
            status = self._safe_str(getattr(student, "status", ""))
            if status == "awaiting_name":
                full_name = "Учень вводить ПІБ"

            status_icon = (
                "✅" if status == "approved" else
                "⏳" if status == "pending_approval" else
                "🚫" if status == "blocked" else
                "📝"
            )

            analytics = analytics_by_uid.get(user_id)
            total_tests = int(analytics.total_attempts) if analytics is not None else 0
            avg_score = float(analytics.avg_score) if analytics is not None else 0.0

            label = f"{full_name} | 📚 {total_tests} | {status_icon} | 🏅 {avg_score:.1f}"
            keyboard_rows.append([{"text": label, "callback_data": f"student:view:{user_id}"}])

        # main menu button (matches bot legacy fallback)
        keyboard_rows.append([{"text": "🏠 Головне меню", "callback_data": "main_menu"}])
        return {"inline_keyboard": keyboard_rows}
