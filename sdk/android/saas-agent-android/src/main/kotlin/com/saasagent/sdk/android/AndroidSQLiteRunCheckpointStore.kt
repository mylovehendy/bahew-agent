package com.saasagent.sdk.android

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import com.saasagent.sdk.runtime.RunCheckpoint
import com.saasagent.sdk.runtime.RunCheckpointStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.io.Closeable

/**
 * Process-death-resilient SQLite implementation of [RunCheckpointStore].
 *
 * Persists `idempotency_key`, `run_id`, `last_seq`, and `status` locally so killed or
 * backgrounded Android apps can reconcile and resume active Runs from `after_seq`.
 */
class AndroidSQLiteRunCheckpointStore(
    context: Context,
    dbName: String = "saas_agent_checkpoints.db",
) : RunCheckpointStore, Closeable {
    private val dbHelper = CheckpointDbHelper(context.applicationContext, dbName)
    private val mutex = Mutex()

    override suspend fun upsert(checkpoint: RunCheckpoint) {
        mutex.withLock {
            withContext(Dispatchers.IO) {
                val values = ContentValues().apply {
                    put("local_turn_id", checkpoint.localTurnId)
                    put("conversation_id", checkpoint.conversationId)
                    put("idempotency_key", checkpoint.idempotencyKey)
                    put("run_id", checkpoint.runId)
                    put("last_seq", checkpoint.lastSeq)
                    put("status", checkpoint.status)
                    put("updated_at_ms", checkpoint.updatedAtEpochMs)
                }
                dbHelper.writableDatabase.insertWithOnConflict(
                    TABLE_NAME,
                    null,
                    values,
                    SQLiteDatabase.CONFLICT_REPLACE,
                )
            }
        }
    }

    override suspend fun getByLocalTurnId(localTurnId: String): RunCheckpoint? = mutex.withLock {
        withContext(Dispatchers.IO) {
            dbHelper.readableDatabase.rawQuery(
                "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_ms " +
                    "FROM $TABLE_NAME WHERE local_turn_id = ? LIMIT 1",
                arrayOf(localTurnId),
            ).use { cursor ->
                if (!cursor.moveToFirst()) return@withContext null
                cursorToCheckpoint(cursor)
            }
        }
    }

    override suspend fun getByRunId(runId: String): RunCheckpoint? = mutex.withLock {
        withContext(Dispatchers.IO) {
            dbHelper.readableDatabase.rawQuery(
                "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_ms " +
                    "FROM $TABLE_NAME WHERE run_id = ? LIMIT 1",
                arrayOf(runId),
            ).use { cursor ->
                if (!cursor.moveToFirst()) return@withContext null
                cursorToCheckpoint(cursor)
            }
        }
    }

    override suspend fun listPending(conversationId: String?): List<RunCheckpoint> = mutex.withLock {
        withContext(Dispatchers.IO) {
            val sql = buildString {
                append(
                    "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_ms " +
                        "FROM $TABLE_NAME WHERE status NOT IN ('completed', 'failed', 'cancelled') ",
                )
                if (conversationId != null) {
                    append("AND conversation_id = ? ")
                }
                append("ORDER BY updated_at_ms DESC")
            }
            val args = if (conversationId != null) arrayOf(conversationId) else emptyArray()
            val out = mutableListOf<RunCheckpoint>()
            dbHelper.readableDatabase.rawQuery(sql, args).use { cursor ->
                while (cursor.moveToNext()) {
                    out.add(cursorToCheckpoint(cursor))
                }
            }
            out
        }
    }

    override suspend fun updateProgress(runId: String, lastSeq: Long, status: String) {
        mutex.withLock {
            withContext(Dispatchers.IO) {
                dbHelper.writableDatabase.execSQL(
                    "UPDATE $TABLE_NAME SET last_seq = MAX(last_seq, ?), status = ?, updated_at_ms = ? WHERE run_id = ?",
                    arrayOf<Any>(lastSeq, status, System.currentTimeMillis(), runId),
                )
            }
        }
    }

    override suspend fun delete(localTurnId: String) {
        mutex.withLock {
            withContext(Dispatchers.IO) {
                dbHelper.writableDatabase.delete(TABLE_NAME, "local_turn_id = ?", arrayOf(localTurnId))
            }
        }
    }

    override fun close() {
        dbHelper.close()
    }

    private fun cursorToCheckpoint(cursor: android.database.Cursor): RunCheckpoint {
        return RunCheckpoint(
            localTurnId = cursor.getString(0),
            conversationId = cursor.getString(1),
            idempotencyKey = cursor.getString(2),
            runId = if (cursor.isNull(3)) null else cursor.getString(3),
            lastSeq = cursor.getLong(4),
            status = cursor.getString(5),
            updatedAtEpochMs = cursor.getLong(6),
        )
    }

    private class CheckpointDbHelper(
        context: Context,
        dbName: String,
    ) : SQLiteOpenHelper(context, dbName, null, DB_VERSION) {
        override fun onCreate(db: SQLiteDatabase) {
            db.execSQL(
                """
                CREATE TABLE IF NOT EXISTS $TABLE_NAME (
                    local_turn_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    run_id TEXT,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )
                """.trimIndent(),
            )
            db.execSQL("CREATE INDEX IF NOT EXISTS idx_cp_run_id ON $TABLE_NAME (run_id)")
            db.execSQL("CREATE INDEX IF NOT EXISTS idx_cp_conv_status ON $TABLE_NAME (conversation_id, status)")
        }

        override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit
    }

    companion object {
        private const val DB_VERSION = 1
        private const val TABLE_NAME = "run_checkpoints"
    }
}
