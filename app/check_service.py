"""核对单编排：建核对、跑匹配、标注/改标来源与冲突回退。"""

from __future__ import annotations

import json
import sqlite3

from . import db, reconcile
from .reconcile import SOURCE_A, SOURCE_B, ReconcileError
from .service import STATUS_COMPLETED, ServiceError, _int_field, _session_row


def _clock_fields(data, source: str) -> tuple[int, int, int, int]:
    first = _int_field(data, f"first_{source.lower()}",
                       f"{source} 钟预计首击时刻", 0, 10_000_000)
    interval = _int_field(data, f"interval_{source.lower()}",
                          f"{source} 钟固定击打间隔", 1, 10_000_000)
    jitter = _int_field(data, f"jitter_{source.lower()}",
                        f"{source} 钟前后浮动毫秒数", 0, 10_000_000)
    return first, interval, jitter


def _parse_sounds(raw) -> list[int]:
    """抄录框允许逗号、空格、分号、换行混排。"""
    if raw is None:
        raise ServiceError("请抄录每一声的时刻")
    parts = str(raw).replace("，", ",").replace("；", ",").replace(";", ",")
    tokens = [p.strip() for chunk in parts.split(",") for p in chunk.split()]
    tokens = [p for p in tokens if p != ""]
    if not tokens:
        raise ServiceError("请至少抄录一声实录时刻")
    sounds: list[int] = []
    for token in tokens:
        try:
            value = int(token)
        except ValueError as exc:
            raise ServiceError(f"实录时刻“{token}”不是整数毫秒") from exc
        if value < 0:
            raise ServiceError("实录时刻不能为负数")
        sounds.append(value)
    sounds.sort()
    return sounds


def _load_json(row, column: str, fallback):
    try:
        return json.loads(row[column])
    except (TypeError, json.JSONDecodeError):
        return fallback


def _check_row(conn, check_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM checks WHERE id = ?", (check_id,)).fetchone()
    if row is None:
        raise ServiceError("找不到这张核对单")
    return row


def _check_event(conn, check_id: int, kind: str, message: str) -> None:
    conn.execute(
        "INSERT INTO check_events (check_id, created_at, kind, message) "
        "VALUES (?, ?, ?, ?)",
        (check_id, db.now_iso(), kind, message),
    )


def _specs_from_row(row: dict) -> tuple[reconcile.ClockSpec, reconcile.ClockSpec]:
    spec_a = reconcile.validate_spec(
        SOURCE_A, row["expected_a"], row["first_a"], row["interval_a"],
        row["jitter_a"])
    spec_b = reconcile.validate_spec(
        SOURCE_B, row["expected_b"], row["first_b"], row["interval_b"],
        row["jitter_b"])
    return spec_a, spec_b


def _run_from_row(row: dict, labels: dict[int, str]) -> reconcile.ReconcileResult:
    spec_a, spec_b = _specs_from_row(row)
    sounds = _load_json(row, "sounds_json", [])
    return reconcile.reconcile(spec_a, spec_b, sounds, labels)


def _session_brief(conn, session_id) -> dict | None:
    if session_id is None:
        return None
    row = conn.execute(
        "SELECT id, status, initial_hand, initial_next, target, next_strike "
        "FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    return dict(row) if row else None


def create_check(data) -> int:
    session_a_id = _int_field(data, "session_a", "A 钟完工单", 1)
    session_b_id = _int_field(data, "session_b", "B 钟完工单", 1)
    if session_a_id == session_b_id:
        raise ServiceError("请选两张不同的完工单")

    first_a, interval_a, jitter_a = _clock_fields(data, SOURCE_A)
    first_b, interval_b, jitter_b = _clock_fields(data, SOURCE_B)
    sounds = _parse_sounds(data.get("sounds"))

    conn = db.connect()
    try:
        db.init_db(conn)
        with db.transaction(conn):
            row_a = _session_row(conn, session_a_id)
            row_b = _session_row(conn, session_b_id)
            if row_a["status"] != STATUS_COMPLETED or row_b["status"] != STATUS_COMPLETED:
                raise ServiceError("两张完工单都必须是“已完工”状态才能核对")
            expected_a = row_a["next_strike"]
            expected_b = row_b["next_strike"]
            try:
                spec_a = reconcile.validate_spec(
                    SOURCE_A, expected_a, first_a, interval_a, jitter_a)
                spec_b = reconcile.validate_spec(
                    SOURCE_B, expected_b, first_b, interval_b, jitter_b)
            except ReconcileError as exc:
                raise ServiceError(str(exc)) from exc
            result = reconcile.reconcile(spec_a, spec_b, sounds, {})

            cur = conn.execute(
                """
                INSERT INTO checks
                    (created_at, updated_at, session_a_id, session_b_id,
                     expected_a, expected_b, first_a, interval_a, jitter_a,
                     first_b, interval_b, jitter_b, sounds_json, labels_json,
                     verdict, verdict_label, result_reason, solution_count,
                     truncated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
                """,
                (db.now_iso(), db.now_iso(), session_a_id, session_b_id,
                 expected_a, expected_b, first_a, interval_a, jitter_a,
                 first_b, interval_b, jitter_b, json.dumps(sounds),
                 result.verdict, result.verdict_label, result.reason,
                 len(result.solutions), 1 if result.truncated else 0),
            )
            check_id = int(cur.lastrowid)
            _check_event(
                conn, check_id, "created",
                f"建核对单：A 钟应敲 {expected_a} 下（完工单 #{session_a_id}），"
                f"B 钟应敲 {expected_b} 下（完工单 #{session_b_id}），"
                f"实录 {len(sounds)} 声；结论：{result.verdict_label}。",
            )
            return check_id
    finally:
        conn.close()


def list_completed_sessions() -> list[dict]:
    conn = db.connect()
    try:
        db.init_db(conn)
        rows = conn.execute(
            """
            SELECT id, created_at, target, next_strike, initial_hand,
                   initial_next
            FROM sessions WHERE status = ? ORDER BY id DESC LIMIT 100
            """,
            (STATUS_COMPLETED,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_checks() -> list[dict]:
    conn = db.connect()
    try:
        db.init_db(conn)
        rows = conn.execute(
            "SELECT id, created_at, session_a_id, session_b_id, expected_a, "
            "expected_b, verdict, verdict_label, solution_count "
            "FROM checks ORDER BY id DESC LIMIT 50"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_check(check_id: int) -> dict:
    conn = db.connect()
    try:
        db.init_db(conn)
        row = _check_row(conn, check_id)
        sounds = _load_json(row, "sounds_json", [])
        labels = _load_json(row, "labels_json", {})
        labels = {int(k): v for k, v in labels.items()}
        result = _run_from_row(dict(row), labels)
        events = conn.execute(
            "SELECT * FROM check_events WHERE check_id = ? ORDER BY id DESC LIMIT 40",
            (check_id,),
        ).fetchall()

        # 逐声视图：每声给出标注、各分法里出现过的来源集合，供师傅重听。
        per_sound = []
        for idx, time in enumerate(sounds):
            sources = sorted({sol.assign.get(idx) for sol in result.solutions
                              if idx in sol.assign})
            per_sound.append({
                "index": idx,
                "time": time,
                "label": labels.get(idx, ""),
                "possible_sources": sources,
                "agreed": len(sources) == 1,
            })
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "session_a": _session_brief(conn, row["session_a_id"]),
            "session_b": _session_brief(conn, row["session_b_id"]),
            "expected_a": row["expected_a"],
            "expected_b": row["expected_b"],
            "clock_a": {"first": row["first_a"], "interval": row["interval_a"],
                        "jitter": row["jitter_a"]},
            "clock_b": {"first": row["first_b"], "interval": row["interval_b"],
                        "jitter": row["jitter_b"]},
            "sounds": sounds,
            "labels": labels,
            "verdict": row["verdict"],
            "verdict_label": row["verdict_label"],
            "stored_reason": row["result_reason"],
            "stored_solution_count": row["solution_count"],
            "truncated": bool(row["truncated"]),
            "result": result,
            "per_sound": per_sound,
            "events": [dict(e) for e in events],
            "tolerance": reconcile.TRANSCRIBE_TOLERANCE,
        }
    finally:
        conn.close()


def label_sound(check_id: int, data) -> dict:
    """给某声标注 / 改标 / 清除来源；新标注使所有分法失效则整体回退。"""
    sound_index = _int_field(data, "sound_index", "要标注的声序号", 0)
    action = (data.get("label_action") or "").strip()
    source = (data.get("source") or "").strip()
    if action == "clear":
        new_source = None
    else:
        if source not in (SOURCE_A, SOURCE_B):
            raise ServiceError("标注来源必须是 A 钟或 B 钟")
        new_source = source

    conn = db.connect()
    try:
        db.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _check_row(conn, check_id)
            sounds = _load_json(row, "sounds_json", [])
            if sound_index >= len(sounds):
                raise ServiceError(
                    f"这张核对单只有 {len(sounds)} 声，没有第 {sound_index + 1} 声")
            old_labels = {int(k): v for k, v in
                          _load_json(row, "labels_json", {}).items()}
            old_source = old_labels.get(sound_index)
            if new_source is None:
                new_labels = dict(old_labels)
                new_labels.pop(sound_index, None)
            else:
                new_labels = dict(old_labels)
                new_labels[sound_index] = new_source

            result = _run_from_row(dict(row), new_labels)
            if not result.feasible:
                # 先落一条退回流水并提交，再向调用方报错；
                # 库中旧标注与旧结论始终保持不变。
                _check_event(
                    conn, check_id, "label_rejected",
                    f"第 {sound_index + 1} 声（{sounds[sound_index]} 毫秒）"
                    f"标注为{'清除' if new_source is None else new_source + ' 钟'}后，"
                    "所有分法都失效，已退回该标注，原标注与核对结果照旧。",
                )
                conn.execute("COMMIT")
                raise ServiceError(
                    "这次标注会让所有分法都失效，已退回；原标注和上次核对结果保持不变。"
                )

            conn.execute(
                """
                UPDATE checks
                SET labels_json = ?, verdict = ?, verdict_label = ?,
                    result_reason = ?, solution_count = ?, truncated = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(new_labels), result.verdict, result.verdict_label,
                 result.reason, len(result.solutions),
                 1 if result.truncated else 0, db.now_iso(), check_id),
            )
            if new_source is None:
                message = (f"已清除第 {sound_index + 1} 声"
                           f"（{sounds[sound_index]} 毫秒）的来源标注，重新核对："
                           f"{result.verdict_label}。")
            elif old_source is None:
                message = (f"第 {sound_index + 1} 声（{sounds[sound_index]} 毫秒）"
                           f"标注为 {new_source} 钟，重新核对：{result.verdict_label}。")
            else:
                message = (f"第 {sound_index + 1} 声（{sounds[sound_index]} 毫秒）"
                           f"来源由 {old_source} 钟改为 {new_source} 钟，"
                           f"重新核对：{result.verdict_label}。")
            _check_event(conn, check_id, "labeled", message)
            conn.execute("COMMIT")
            return {"message": message, "verdict": result.verdict,
                    "verdict_label": result.verdict_label}
        except BaseException:
            # 退回分支已自行 COMMIT，其余异常一律回滚。
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def delete_check(check_id: int) -> None:
    conn = db.connect()
    try:
        db.init_db(conn)
        with db.transaction(conn):
            _check_row(conn, check_id)
            conn.execute("DELETE FROM checks WHERE id = ?", (check_id,))
    finally:
        conn.close()
