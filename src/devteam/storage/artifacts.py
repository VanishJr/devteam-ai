"""Content-addressed store for code revisions, test suites and logs.

An artifact is stored under the SHA-256 of its content. Storing the same content again
adds nothing, and content that was changed behind our back no longer matches its hash:
`get` refuses to return it.

An artifact produced by a model links to the LLM call that produced it. The link is a row
in its own table, because two calls can produce the same content: the content is stored
once and keeps a link to each call. The call id is the `call_id` of a row of the LLM call
log (`devteam.llm.call_log`); the database does not check that the row exists.

Events refer to artifacts by putting the hash into their payload. The event says what the
artifact is (a revision, a test suite, a log); the store only keeps bytes.

Requirements (docs/requirements.md): F9, N3, N6.
"""

import hashlib
import sqlite3
from collections.abc import Callable

from devteam.storage.db import utc_now, write_transaction

# Model output can contain half of a two-part character (a lone surrogate), which strict
# UTF-8 refuses. "surrogatepass" stores it as it is, so text always comes back unchanged
# and a paid model response is never lost at this step. The event log accepts such text too.
_HALF_CHARACTERS = "surrogatepass"


class ArtifactCorruptedError(RuntimeError):
    """The stored content of an artifact no longer matches its hash."""


def content_hash(content: bytes) -> str:
    """Return the hash an artifact with this content is stored under."""
    return hashlib.sha256(content).hexdigest()


class ArtifactStore:
    """The artifacts of one database."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], str] = utc_now) -> None:
        """Use `conn`, which must already be migrated. `clock` exists for tests."""
        self._conn = conn
        self._clock = clock

    def put(self, content: str | bytes, *, llm_call_id: str | None = None) -> str:
        """Store `content` and return its hash. Text is stored as UTF-8.

        Pass `llm_call_id` when a model produced the content. Storing the same content
        again keeps the one entry and only adds the link if it is new.
        """
        if not isinstance(content, str | bytes):
            raise TypeError(f"content must be str or bytes, not {type(content).__name__}")
        if llm_call_id is not None and (not isinstance(llm_call_id, str) or not llm_call_id):
            raise TypeError("llm_call_id must be a non-empty string or None")
        data = content.encode("utf-8", _HALF_CHARACTERS) if isinstance(content, str) else content
        artifact_hash = content_hash(data)
        with write_transaction(self._conn):
            now = self._clock()
            if not self._exists("SELECT 1 FROM artifacts WHERE hash = ?", artifact_hash):
                self._conn.execute(
                    "INSERT INTO artifacts (hash, content, created_at) VALUES (?, ?, ?)",
                    (artifact_hash, data, now),
                )
            if llm_call_id is not None and not self._exists(
                "SELECT 1 FROM artifact_llm_calls WHERE artifact_hash = ? AND llm_call_id = ?",
                artifact_hash,
                llm_call_id,
            ):
                self._conn.execute(
                    "INSERT INTO artifact_llm_calls (artifact_hash, llm_call_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (artifact_hash, llm_call_id, now),
                )
        return artifact_hash

    def get(self, artifact_hash: str) -> bytes:
        """Return the content stored under `artifact_hash`.

        Raises `KeyError` if there is no such artifact and `ArtifactCorruptedError` if the
        stored content does not match the hash.
        """
        query = "SELECT content FROM artifacts WHERE hash = ?"
        row = self._conn.execute(query, (artifact_hash,)).fetchone()
        if row is None:
            raise KeyError(artifact_hash)
        if content_hash(row["content"]) != artifact_hash:
            raise ArtifactCorruptedError(f"artifact {artifact_hash} does not match its hash")
        return row["content"]

    def get_text(self, artifact_hash: str) -> str:
        """Return the content stored under `artifact_hash` as text."""
        return self.get(artifact_hash).decode("utf-8", _HALF_CHARACTERS)

    def llm_calls(self, artifact_hash: str) -> list[str]:
        """Return the ids of the LLM calls that produced this artifact, oldest first.

        The list is empty for an artifact no model produced, such as a sandbox log.
        Raises `KeyError` if there is no such artifact.
        """
        if not self._exists("SELECT 1 FROM artifacts WHERE hash = ?", artifact_hash):
            raise KeyError(artifact_hash)
        query = "SELECT llm_call_id FROM artifact_llm_calls WHERE artifact_hash = ? ORDER BY rowid"
        return [row["llm_call_id"] for row in self._conn.execute(query, (artifact_hash,))]

    def verify(self) -> list[str]:
        """Return the hashes of all artifacts whose content does not match (empty = fine)."""
        rows = self._conn.execute("SELECT hash, content FROM artifacts ORDER BY hash")
        return [row["hash"] for row in rows if content_hash(row["content"]) != row["hash"]]

    def _exists(self, query: str, *values: str) -> bool:
        """Return whether `query` finds a row."""
        return self._conn.execute(query, values).fetchone() is not None
