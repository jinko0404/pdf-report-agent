from dataclasses import dataclass, field
from threading import RLock
from uuid import uuid4


from app.agent.question import ReportQuestion


@dataclass
class PendingComparison:
    request_id: str
    plan: ReportQuestion
    scope_mode: str
    report_ids: list[str] | None
    choices: list[dict]
    sources: list[dict]


@dataclass
class ConversationSession:
    session_id: str
    scope_mode: str = "all"
    report_ids: list[str] | None = None
    history: list[dict[str, str]] = field(default_factory=list)
    previous_sources: list[dict] = field(default_factory=list)
    pending_comparison: PendingComparison | None = None
    lock: RLock = field(default_factory=RLock)


_sessions: dict[str, ConversationSession] = {}
_sessions_lock = RLock()


def create_session() -> ConversationSession:
    session = ConversationSession(session_id=uuid4().hex)
    with _sessions_lock:
        _sessions[session.session_id] = session
    return session


def get_session(session_id: str) -> ConversationSession | None:
    with _sessions_lock:
        return _sessions.get(session_id)
