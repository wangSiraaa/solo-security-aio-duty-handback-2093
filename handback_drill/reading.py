"""Cold-storage reading room on top of the hand-back drill.

This implements **one** of the two strategies described in the brief: the
sealed-index method.

At handover an immutable, clock-versioned index is sealed with the voucher.
It records exactly which cabinet acceptance completed the whole delivery, so
the front desk can keep serving a still-valid original short slip even when
the timeliness desk is unreachable.  Later errata never rewrite a sealed index:
a genuinely new re-open request first chases the index out of the old archive,
signs a new version, and only then opens the cabinet.

It also answers the recurring question the drill is about:

    Can a custody record that was locked into cold storage still be opened?

Yes -- but only when

* the last (not the first) cabinet acceptance completed the delivery,
* the corrected completion still falls inside the clause's allowed beats,
* the reader is still permitted (and not revoked), and
* the requested part is inside the reader's permitted scope,
* and the cold cabinet is actually openable.

Short slips keep the validity window frozen at the tick they were signed.  A
later erratum cannot widen it, and an already-expired slip is never revived
by a re-open.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable

from .domain import cabinet_label
from .errors import DrillError
from .engine import Engine


def _loads(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    return json.loads(value)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class ReadingRoom:
    """Reading-room operations sharing the engine's durable SQLite store."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.store = engine.store

    # ------------------------------------------------------------------
    # low-level helpers
    # ------------------------------------------------------------------

    @property
    def now(self) -> int:
        return self.engine.tick

    def _one(self, sql: str, params: Iterable[Any] = ()):
        row = self.store.query_one(sql, params)
        return dict(row) if row else None

    def _all(self, sql: str, params: Iterable[Any] = ()):
        return [dict(r) for r in self.store.query_all(sql, params)]

    # ------------------------------------------------------------------
    # readers
    # ------------------------------------------------------------------

    def add_reader(self, reader_id: str, name: str, *, library: str | None = None,
                   identity_verified: bool = True, at: int | None = None) -> dict[str, Any]:
        tick = self.now if at is None else at
        self.store.execute(
            """
            INSERT INTO readers(id, name, library, identity_verified, created_tick)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              name=excluded.name, library=excluded.library,
              identity_verified=excluded.identity_verified
            """,
            (reader_id, name, library, 1 if identity_verified else 0, tick),
        )
        self.store.event("reader_registered", {"reader_id": reader_id}, tick=tick)
        return self._one("SELECT * FROM readers WHERE id=?", (reader_id,))

    def reader(self, reader_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM readers WHERE id=?", (reader_id,))
        if row is None:
            raise DrillError("unknown_reader", f"未知来访者: {reader_id}", 404)
        return row

    def is_revoked(self, reader_id: str, cold_record_id: str) -> bool:
        return self._one(
            "SELECT 1 FROM revocations WHERE reader_id=? AND cold_record_id=?",
            (reader_id, cold_record_id),
        ) is not None

    def revoke(self, reader_id: str, cold_record_id: str, *, reason: str = "",
               at: int | None = None) -> dict[str, Any]:
        """Remove one reader's current reading right for one cold record.

        The record itself stays in cold storage and stays openable for
        everyone else; only this reader is barred.
        """
        tick = self.now if at is None else at
        self.store.execute(
            """
            INSERT INTO revocations(reader_id, cold_record_id, tick, reason)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(reader_id, cold_record_id) DO UPDATE SET
              tick=excluded.tick, reason=excluded.reason
            """,
            (reader_id, cold_record_id, tick, reason),
        )
        self.store.event(
            "reading_right_revoked",
            {"reader_id": reader_id, "cold_record_id": cold_record_id},
            tick=tick,
        )
        return {
            "reader_id": reader_id,
            "cold_record_id": cold_record_id,
            "revoked_tick": tick,
            "cold_accessible": self.cold_record(cold_record_id)["cold_accessible"],
        }

    def reinstantiate_reader(self, reader_id: str, cold_record_id: str,
                             *, at: int | None = None) -> dict[str, Any]:
        """Lift a revocation (used only when a fresh real order is authorised)."""
        tick = self.now if at is None else at
        self.store.execute(
            "DELETE FROM revocations WHERE reader_id=? AND cold_record_id=?",
            (reader_id, cold_record_id),
        )
        self.store.event(
            "reading_right_restored",
            {"reader_id": reader_id, "cold_record_id": cold_record_id},
            tick=tick,
        )
        return {"reader_id": reader_id, "cold_record_id": cold_record_id, "revoked": False}

    # ------------------------------------------------------------------
    # cold record + sealed index
    # ------------------------------------------------------------------

    def cold_record(self, record_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM cold_records WHERE id=?", (record_id,))
        if row is None:
            raise DrillError("unknown_cold_record", f"冷档中没有原件号: {record_id}", 404)
        rec = dict(row)
        for key in ("required_cabinets", "actual_acceptance", "permissions", "directories"):
            rec[key] = _loads(rec[key], {} if key in ("actual_acceptance", "permissions") else [])
        rec["cold_accessible"] = bool(rec["cold_accessible"])
        return rec

    def _derive_acceptance_from_voucher(self, order_id: str, required: list[str]) -> dict[str, int]:
        voucher = self.engine._voucher_for_order(order_id)
        if voucher is None or voucher["status"] != "completed":
            raise DrillError(
                "delivery_not_completed",
                "原件只能从一张已实际办结的两柜凭条封存进冷档",
                details={"order_id": order_id, "voucher_status": voucher["status"] if voucher else None},
            )
        found = {a["cabinet"]: int(a["tick"]) for a in voucher["acceptances"]}
        missing = [c for c in required if c not in found]
        if missing:
            raise DrillError(
                "delivery_not_completed",
                "凭条未取得全部所需柜的实际回条，不能封存为可查原件",
                details={"missing_cabinets": missing},
            )
        return found

    @staticmethod
    def completion_tick(acceptance: dict[str, Any], required: list[str]) -> int:
        """The **last** cabinet acceptance completes the delivery.

        The earlier half is never counted as completion.
        """
        return max(int(acceptance[code]) for code in required)

    def seal_record(
        self,
        *,
        record_id: str,
        title: str,
        order_id: str,
        actual_acceptance: dict[str, int] | None = None,
        allow_beats: int,
        clock_version: str,
        permissions: dict[str, list[str]],
        directories: list[str],
        cold_accessible: bool = True,
        at: int | None = None,
    ) -> dict[str, Any]:
        """Seal the original into cold storage and sign sealed index v1."""

        tick = self.now if at is None else at
        arch = self.store.meta_get("archive_code", "ARCH-DRILL-01")

        # Validate the delivery actually completed.
        voucher = self.engine._voucher_for_order(order_id)
        if voucher is None or voucher["status"] != "completed":
            raise DrillError("delivery_not_completed", "没有已办结的凭条可以封进冷档", 404)
        required = list(voucher["body"].get("required_cabinets") or [])

        acceptance = dict(actual_acceptance) if actual_acceptance else \
            self._derive_acceptance_from_voucher(order_id, required)
        missing = [c for c in required if c not in acceptance]
        if missing:
            raise DrillError("delivery_not_completed", "缺少柜的实际接受点", details={"missing": missing})

        completion = self.completion_tick(acceptance, required)
        cold_tick = completion
        reading_deadline = cold_tick + int(allow_beats)

        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO cold_records(
                  id, archive_code, title, voucher_id, order_id,
                  required_cabinets, actual_acceptance, permissions, directories,
                  cold_accessible, allow_beats, cold_tick, created_tick
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id, arch, title, voucher["id"], order_id,
                    _dumps(required), _dumps(acceptance), _dumps(permissions),
                    _dumps(directories), 1 if cold_accessible else 0,
                    int(allow_beats), cold_tick, tick,
                ),
            )
            index_id = f"IDX-{record_id}-v1"
            self.store.execute(
                """
                INSERT INTO sealed_indexes(
                  id, cold_record_id, voucher_id, version, clock_version,
                  acceptance_snapshot, errata_applied, completion_tick, cold_tick,
                  allow_beats, reading_deadline, supersedes, sealed_tick
                ) VALUES(?, ?, ?, 1, ?, ?, '[]', ?, ?, ?, ?, NULL, ?)
                """,
                (
                    index_id, record_id, voucher["id"], clock_version,
                    _dumps(acceptance), completion, cold_tick, int(allow_beats),
                    reading_deadline, tick,
                ),
            )
            self.store.event(
                "cold_record_sealed",
                {
                    "cold_record_id": record_id,
                    "completion_tick": completion,
                    "cold_tick": cold_tick,
                    "clock_version": clock_version,
                },
                tick=tick,
            )

        return {
            "cold_record": self.cold_record(record_id),
            "sealed_index": self.latest_sealed_index(record_id),
            "completion_tick": completion,
            "cold_tick": cold_tick,
            "reading_deadline": reading_deadline,
            "first_acceptance": min(int(acceptance[c]) for c in required),
        }

    def latest_sealed_index(self, cold_record_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT * FROM sealed_indexes WHERE cold_record_id=? ORDER BY version DESC LIMIT 1",
            (cold_record_id,),
        )
        if row is None:
            raise DrillError("no_sealed_index", f"原件 {cold_record_id} 没有封存索引", 404)
        return self._hydrate_index(row)

    def list_sealed_indexes(self, cold_record_id: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM sealed_indexes WHERE cold_record_id=? ORDER BY version",
            (cold_record_id,),
        )
        return [self._hydrate_index(r) for r in rows]

    @staticmethod
    def _hydrate_index(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["acceptance_snapshot"] = _loads(item["acceptance_snapshot"], {})
        item["errata_applied"] = _loads(item["errata_applied"], [])
        return item

    def set_cold_accessible(self, cold_record_id: str, accessible: bool,
                            *, at: int | None = None) -> dict[str, Any]:
        tick = self.now if at is None else at
        self.store.execute(
            "UPDATE cold_records SET cold_accessible=? WHERE id=?",
            (1 if accessible else 0, cold_record_id),
        )
        self.store.event(
            "cold_access_changed",
            {"cold_record_id": cold_record_id, "accessible": accessible},
            tick=tick,
        )
        return self.cold_record(cold_record_id)

    # ------------------------------------------------------------------
    # errata and effective schedule
    # ------------------------------------------------------------------

    def publish_errata(
        self,
        *,
        errata_id: str,
        cold_record_id: str,
        cabinet: str,
        corrected_tick: int,
        clock_version: str,
        reason: str = "",
        supersedes: str | None = None,
        at: int | None = None,
    ) -> dict[str, Any]:
        """Publish a correction to one cabinet's real acceptance point.

        Publication never touches an already-sealed index.
        """
        tick = self.now if at is None else at
        rec = self.cold_record(cold_record_id)
        cabinet = cabinet.upper()
        if cabinet not in rec["required_cabinets"]:
            raise DrillError("unknown_cabinet", f"原件不含柜 {cabinet}", 400)

        with self.store.transaction():
            if supersedes:
                self.store.execute(
                    "UPDATE errata SET active=0 WHERE id=?", (supersedes,)
                )
            self.store.execute(
                """
                INSERT INTO errata(
                  id, cold_record_id, voucher_id, cabinet, corrected_tick,
                  reason, published_tick, active, supersedes, clock_version
                ) VALUES(?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    errata_id, cold_record_id, rec["voucher_id"], cabinet,
                    int(corrected_tick), reason, tick, supersedes, clock_version,
                ),
            )
            self.store.event(
                "errata_published",
                {
                    "errata_id": errata_id,
                    "cold_record_id": cold_record_id,
                    "cabinet": cabinet,
                    "corrected_tick": int(corrected_tick),
                },
                tick=tick,
            )
        return {
            "errata": self._one("SELECT * FROM errata WHERE id=?", (errata_id,)),
            "effective_schedule": self.effective_schedule(cold_record_id),
        }

    def deactivate_errata(self, errata_id: str, *, at: int | None = None) -> dict[str, Any]:
        tick = self.now if at is None else at
        self.store.execute("UPDATE errata SET active=0 WHERE id=?", (errata_id,))
        self.store.event("errata_deactivated", {"errata_id": errata_id}, tick=tick)
        return {"errata_id": errata_id, "active": False}

    def effective_schedule(self, cold_record_id: str) -> dict[str, Any]:
        """Reconstruct completion from the sealed original acceptance facts
        plus the currently active errata.

        Crucially this reads the durable ``actual_acceptance`` stored with the
        cold record -- never the live station ``acceptances`` table, which an
        image rewind may have rewritten -- and never the live clock.  The
        current clock cannot rewrite the past.
        """
        rec = self.cold_record(cold_record_id)
        required = rec["required_cabinets"]
        base = dict(rec["actual_acceptance"])
        base_clock = self.latest_sealed_index(cold_record_id)["clock_version"]

        effective = dict(base)
        applied: list[str] = []
        clock_version = base_clock
        errata_rows = self._all(
            "SELECT * FROM errata WHERE cold_record_id=? AND active=1 ORDER BY id",
            (cold_record_id,),
        )
        for err in errata_rows:
            effective[err["cabinet"]] = int(err["corrected_tick"])
            applied.append(err["id"])
            clock_version = err["clock_version"]

        completion = self.completion_tick(effective, required)
        allow = int(rec["allow_beats"])
        cold_tick = completion
        reading_deadline = cold_tick + allow

        return {
            "cold_record_id": cold_record_id,
            "required_cabinets": required,
            "original_acceptance": base,
            "effective_acceptance": effective,
            "applied_errata": applied,
            "clock_version": clock_version,
            "completion_tick": completion,
            "first_acceptance_tick": min(int(effective[c]) for c in required),
            "cold_tick": cold_tick,
            "allow_beats": allow,
            "reading_deadline": reading_deadline,
        }

    # ------------------------------------------------------------------
    # adjudication
    # ------------------------------------------------------------------

    def adjudicate(
        self,
        cold_record_id: str,
        *,
        at: int | None = None,
        reading_order_id: str | None = None,
        sealed_index_id: str | None = None,
    ) -> dict[str, Any]:
        """Timeliness-desk adjudication: can this original be opened now?"""
        tick = self.now if at is None else at
        rec = self.cold_record(cold_record_id)
        sched = self.effective_schedule(cold_record_id)
        completion = sched["completion_tick"]
        cold_tick = sched["cold_tick"]
        deadline = sched["reading_deadline"]

        in_cold = tick >= cold_tick
        within = tick <= deadline
        accessible = bool(rec["cold_accessible"])
        viewable = in_cold and within and accessible
        if not accessible:
            reason = "cold_storage_closed"
        elif not in_cold:
            reason = "not_yet_in_cold"
        elif not within:
            reason = "reading_window_expired"
        else:
            reason = "viewable"

        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO adjudications(
                  reading_order_id, cold_record_id, sealed_index_id, tick,
                  effective_acceptance, completion_tick, cold_tick, reading_deadline,
                  in_cold, within_allowed_beats, cold_accessible, viewable, reason,
                  clock_version, reading_order_status
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    reading_order_id, cold_record_id, sealed_index_id, tick,
                    _dumps(sched["effective_acceptance"]), completion, cold_tick,
                    deadline, 1 if in_cold else 0, 1 if within else 0,
                    1 if accessible else 0, 1 if viewable else 0, reason,
                    sched["clock_version"],
                ),
            )
            self.store.event(
                "adjudicated",
                {"cold_record_id": cold_record_id, "viewable": viewable, "reason": reason},
                tick=tick,
            )

        return {
            "cold_record_id": cold_record_id,
            "tick": tick,
            "effective_schedule": sched,
            "completion_tick": completion,
            "cold_tick": cold_tick,
            "reading_deadline": deadline,
            "in_cold": in_cold,
            "within_allowed_beats": within,
            "cold_accessible": accessible,
            "viewable": viewable,
            "reason": reason,
        }

    # ------------------------------------------------------------------
    # reading orders and short slips
    # ------------------------------------------------------------------

    def create_reading_order(
        self,
        *,
        reader_id: str,
        cold_record_id: str,
        scope: list[str],
        real_order_id: str | None = None,
        order_id: str | None = None,
        at: int | None = None,
    ) -> dict[str, Any]:
        tick = self.now if at is None else at
        reader = self.reader(reader_id)
        rec = self.cold_record(cold_record_id)
        rid = order_id or f"RO-{uuid.uuid4().hex[:8].upper()}"

        permitted = set(rec["permissions"].get(reader_id, []))
        requested = [str(d) for d in scope]
        bad_scope = [d for d in requested if d not in permitted or d not in rec["directories"]]

        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO reading_orders(
                  id, reader_id, cold_record_id, real_order_id, requested_scope,
                  created_tick, status, note
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid, reader_id, cold_record_id, real_order_id,
                    _dumps(requested), tick,
                    "refused" if bad_scope else "open",
                    _dumps({"scope_not_permitted": bad_scope}) if bad_scope else "",
                ),
            )
            self.store.event(
                "reading_order_created",
                {"reading_order_id": rid, "reader_id": reader_id, "cold_record_id": cold_record_id},
                tick=tick,
            )
        return self.reading_order(rid)

    def reading_order(self, order_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM reading_orders WHERE id=?", (order_id,))
        if row is None:
            raise DrillError("unknown_reading_order", f"未知查阅请求: {order_id}", 404)
        item = dict(row)
        item["requested_scope"] = _loads(item["requested_scope"], [])
        item["slip"] = self._one("SELECT * FROM short_slips WHERE reading_order_id=?", (order_id,))
        if item["slip"]:
            item["slip"]["scope"] = _loads(item["slip"]["scope"], [])
        item["receipts"] = self._all(
            "SELECT * FROM reading_receipts WHERE reading_order_id=? ORDER BY fetched_tick, id",
            (order_id,),
        )
        item["owed_directories"] = self.owed_directories_for_order(order_id)
        return item

    def _check_reader_can_be_served(self, reader_id: str, rec: dict[str, Any]) -> None:
        if not self.reader(reader_id)["identity_verified"]:
            raise DrillError("identity_not_verified", "来访者身份未核验，不能开柜", 403)
        if self.is_revoked(reader_id, rec["id"]):
            raise DrillError(
                "reading_right_revoked",
                "该来访者当前查阅权已被撤回；柜中仍有档，但不得给他开",
                details={"reader_id": reader_id, "cold_record_id": rec["id"]},
            )

    def sign_short_slip(
        self,
        reading_order_id: str,
        *,
        at: int | None = None,
        sealed_index_id: str | None = None,
    ) -> dict[str, Any]:
        """Sign a short reading slip; freeze its validity window here."""
        tick = self.now if at is None else at
        order = self.reading_order(reading_order_id)
        if order["status"] == "refused":
            raise DrillError("scope_not_permitted", "请求的目录超出本人获准范围，不能签短单", 403)
        if order["slip"]:
            # An existing slip is never revived past its frozen window.
            if tick > int(order["slip"]["valid_through_tick"]):
                raise DrillError(
                    "reading_window_expired",
                    "该短查档单原有效期已过；回开不能让它重生",
                    details={"valid_through_tick": order["slip"]["valid_through_tick"], "tick": tick},
                )
            return order["slip"]

        rec = self.cold_record(order["cold_record_id"])
        self._check_reader_can_be_served(order["reader_id"], rec)

        if sealed_index_id:
            raw = self._one("SELECT * FROM sealed_indexes WHERE id=?", (sealed_index_id,))
            if raw is None:
                raise DrillError("no_sealed_index", f"没有封存索引: {sealed_index_id}", 404)
            index = self._hydrate_index(raw)
        else:
            index = self.latest_sealed_index(order["cold_record_id"])

        result = self.adjudicate(
            order["cold_record_id"], at=tick, reading_order_id=reading_order_id,
            sealed_index_id=index["id"],
        )
        if not result["viewable"]:
            self.store.execute(
                "UPDATE reading_orders SET status='refused', adjudication=? WHERE id=?",
                (result["reason"], reading_order_id),
            )
            raise DrillError(
                result["reason"],
                "记录校正后不在条款允阅的拍数内（或冷档不可开），不签新短单",
                details={
                    "tick": tick,
                    "completion_tick": result["completion_tick"],
                    "reading_deadline": result["reading_deadline"],
                    "reason": result["reason"],
                },
            )

        scope = list(order["requested_scope"])
        slip_id = f"SLIP-{reading_order_id}"
        valid_through = int(result["reading_deadline"])
        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO short_slips(
                  id, reading_order_id, reader_id, cold_record_id, sealed_index_id,
                  scope, signed_tick, valid_from_tick, valid_through_tick, status
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                (
                    slip_id, reading_order_id, order["reader_id"], order["cold_record_id"],
                    index["id"], _dumps(scope), tick, tick, valid_through,
                ),
            )
            self.store.execute(
                "UPDATE reading_orders SET status='slip_signed', sealed_index_id=?, short_slip_id=?, adjudication=? WHERE id=?",
                (index["id"], slip_id, result["reason"], reading_order_id),
            )
            self.store.event(
                "short_slip_signed",
                {
                    "short_slip_id": slip_id,
                    "valid_from_tick": tick,
                    "valid_through_tick": valid_through,
                    "sealed_index_id": index["id"],
                },
                tick=tick,
            )
        return self.reading_order(reading_order_id)["slip"]

    # ------------------------------------------------------------------
    # re-open after errata: chase the old index, sign a new version, open
    # ------------------------------------------------------------------

    def chase_and_sign_new_index(
        self,
        cold_record_id: str,
        *,
        at: int | None = None,
        timeliness_online: bool = True,
    ) -> dict[str, Any]:
        """Chase the sealed index out of the old archive and sign a new version.

        Requires the timeliness desk.  The new version snapshots the corrected
        effective acceptance; it never mutates older versions.
        """
        tick = self.now if at is None else at
        if not timeliness_online:
            raise DrillError(
                "timeliness_unreachable",
                "时效岗联络不上；旧索引追不出来，不能签新版本或开柜",
                details={"cold_record_id": cold_record_id, "tick": tick},
            )
        sched = self.effective_schedule(cold_record_id)
        latest = self.latest_sealed_index(cold_record_id)
        # Already up to date: no new version needed.
        active_ids = set(sched["applied_errata"])
        if set(latest["errata_applied"]) == active_ids and latest["acceptance_snapshot"] == sched["effective_acceptance"]:
            return {"sealed_index": latest, "signed_new_version": False}

        version = int(latest["version"]) + 1
        index_id = f"IDX-{cold_record_id}-v{version}"
        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO sealed_indexes(
                  id, cold_record_id, voucher_id, version, clock_version,
                  acceptance_snapshot, errata_applied, completion_tick, cold_tick,
                  allow_beats, reading_deadline, supersedes, sealed_tick
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    index_id, cold_record_id, latest["voucher_id"], version,
                    sched["clock_version"], _dumps(sched["effective_acceptance"]),
                    _dumps(sched["applied_errata"]), sched["completion_tick"],
                    sched["cold_tick"], sched["allow_beats"], sched["reading_deadline"],
                    latest["id"], tick,
                ),
            )
            self.store.event(
                "sealed_index_new_version",
                {
                    "cold_record_id": cold_record_id,
                    "sealed_index_id": index_id,
                    "version": version,
                    "completion_tick": sched["completion_tick"],
                    "reading_deadline": sched["reading_deadline"],
                    "chased_from": latest["id"],
                },
                tick=tick,
            )
        return {
            "sealed_index": self.latest_sealed_index(cold_record_id),
            "signed_new_version": True,
            "chased_from": latest["id"],
            "completion_tick": sched["completion_tick"],
            "reading_deadline": sched["reading_deadline"],
        }

    def reopen(
        self,
        reading_order_id: str,
        *,
        at: int | None = None,
        timeliness_online: bool = True,
    ) -> dict[str, Any]:
        """Process a (possibly new) reading request after errata.

        If the sealed index is stale relative to the active errata, first
        chase a new version -- but only while the timeliness desk is reachable.
        """
        tick = self.now if at is None else at
        order = self.reading_order(reading_order_id)
        rec = self.cold_record(order["cold_record_id"])

        if order["status"] == "refused":
            return {"reading_order": order, "viewable": False, "reason": "scope_not_permitted"}

        # Offline: cannot chase a stale index or sign a new slip.
        schedule = self.effective_schedule(rec["id"])
        latest = self.latest_sealed_index(rec["id"])
        stale = set(latest["errata_applied"]) != set(schedule["applied_errata"])
        if not timeliness_online:
            self.store.execute(
                "UPDATE reading_orders SET status='waiting', note=? WHERE id=?",
                (_dumps({"waiting": "timeliness_unreachable", "tick": tick}), reading_order_id),
            )
            return {
                "reading_order": self.reading_order(reading_order_id),
                "viewable": False,
                "reason": "timeliness_unreachable",
                "needs_new_index": stale,
            }

        if stale or order["slip"] is None:
            self.chase_and_sign_new_index(rec["id"], at=tick, timeliness_online=True)
        return self._finish_open(reading_order_id, tick)

    def _finish_open(self, reading_order_id: str, tick: int) -> dict[str, Any]:
        order = self.reading_order(reading_order_id)
        rec = self.cold_record(order["cold_record_id"])
        try:
            slip = self.sign_short_slip(reading_order_id, at=tick)
            return {"reading_order": self.reading_order(reading_order_id), "viewable": True,
                    "reason": "viewable", "slip": slip}
        except DrillError as exc:
            return {"reading_order": self.reading_order(reading_order_id), "viewable": False,
                    "reason": exc.code, "details": exc.details}

    # ------------------------------------------------------------------
    # serving from cold storage (one directory per trip)
    # ------------------------------------------------------------------

    def _slip(self, slip_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM short_slips WHERE id=?", (slip_id,))
        if row is None:
            raise DrillError("unknown_short_slip", f"未知短查档单: {slip_id}", 404)
        row["scope"] = _loads(row["scope"], [])
        return row

    def owed_directories_for_order(self, reading_order_id: str) -> list[str]:
        slip = self._one(
            "SELECT id, scope FROM short_slips WHERE reading_order_id=?", (reading_order_id,)
        )
        if not slip:
            return []
        scope = _loads(slip["scope"], [])
        served = {
            r["directory"]
            for r in self._all(
                "SELECT directory FROM reading_receipts WHERE short_slip_id=?", (slip["id"],)
            )
        }
        return [d for d in scope if d not in served]

    def owed_directories(self, slip_id: str) -> list[str]:
        slip = self._slip(slip_id)
        served = {r["directory"] for r in self._all(
            "SELECT directory FROM reading_receipts WHERE short_slip_id=?", (slip_id,))}
        return [d for d in slip["scope"] if d not in served]

    def _can_serve(self, slip: dict[str, Any], directory: str, tick: int) -> tuple[bool, str]:
        rec = self.cold_record(slip["cold_record_id"])
        if slip["status"] in ("used", "revoked"):
            return False, f"slip_{slip['status']}"
        if tick < int(slip["valid_from_tick"]):
            return False, "slip_not_yet_valid"
        if tick > int(slip["valid_through_tick"]):
            return False, "slip_expired"
        if not rec["cold_accessible"]:
            return False, "cold_storage_closed"
        if self.is_revoked(slip["reader_id"], rec["id"]):
            return False, "reading_right_revoked"
        permitted = set(rec["permissions"].get(slip["reader_id"], []))
        if directory not in slip["scope"] or directory not in permitted:
            return False, "directory_outside_scope"
        existing = self._one(
            "SELECT 1 FROM reading_receipts WHERE short_slip_id=? AND directory=?",
            (slip["id"], directory),
        )
        if existing:
            return False, "already_read"
        return True, "ok"

    def serve_directory(
        self,
        slip_id: str,
        directory: str,
        *,
        at: int | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        """One trip from cold storage returns exactly one directory."""
        tick = self.now if at is None else at
        slip = self._slip(slip_id)
        ok, reason = self._can_serve(slip, directory, tick)
        if not ok:
            if reason == "slip_expired":
                self.store.execute("UPDATE short_slips SET status='expired' WHERE id=?", (slip_id,))
            raise DrillError(reason, "该目录当前不可开柜返取", details={"short_slip_id": slip_id, "directory": directory})

        receipt_id = f"RR-{slip_id}-{directory}"
        with self.store.transaction():
            self.store.execute(
                """
                INSERT INTO reading_receipts(
                  id, reading_order_id, short_slip_id, reader_id, cold_record_id,
                  sealed_index_id, directory, requested_scope, fetched_tick, read_tick,
                  served_offline
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id, slip["reading_order_id"], slip_id, slip["reader_id"],
                    slip["cold_record_id"], slip["sealed_index_id"], directory,
                    _dumps(slip["scope"]), tick, tick, 1 if offline else 0,
                ),
            )
            owed = self.owed_directories(slip_id)
            if not owed:
                self.store.execute("UPDATE short_slips SET status='used' WHERE id=?", (slip_id,))
                self.store.execute(
                    "UPDATE reading_orders SET status='served' WHERE id=?", (slip["reading_order_id"],)
                )
            else:
                self.store.execute(
                    "UPDATE reading_orders SET status='partially_served' WHERE id=?",
                    (slip["reading_order_id"],),
                )
            self.store.event(
                "directory_read",
                {
                    "short_slip_id": slip_id,
                    "reader_id": slip["reader_id"],
                    "directory": directory,
                    "read_tick": tick,
                    "offline": offline,
                },
                tick=tick,
            )
        return {
            "ok": True,
            "reading_receipt": self._one("SELECT * FROM reading_receipts WHERE id=?", (receipt_id,)),
            "owed_directories": self.owed_directories(slip_id),
            "offline": offline,
        }

    def serve_batch(
        self,
        requests: list[dict[str, str]],
        *,
        at: int | None = None,
        trips: int = 1,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Serve several readers with a shared trip budget.

        ``trips`` counts cold-storage round trips; each returns one directory.
        Across two people only ``trips`` directories actually get read this
        beat; the rest stay owed.
        """
        tick = self.now if at is None else at
        budget = int(trips)
        served: list[dict[str, Any]] = []
        owed: list[dict[str, Any]] = []
        for req in requests:
            slip_id = req["short_slip_id"]
            directory = req["directory"]
            if budget <= 0:
                owed.append({
                    "short_slip_id": slip_id, "directory": directory,
                    "reason": "trip_budget_exhausted",
                    "reader_id": self._slip(slip_id)["reader_id"],
                })
                continue
            ok, reason = self._can_serve(self._slip(slip_id), directory, tick)
            if not ok:
                owed.append({"short_slip_id": slip_id, "directory": directory, "reason": reason})
                continue
            result = self.serve_directory(slip_id, directory, at=tick, offline=offline)
            served.append(result["reading_receipt"])
            budget -= 1
        return {
            "tick": tick,
            "trips": trips,
            "trip_used": trips - budget,
            "served": served,
            "owed": owed,
            "remaining_owed": [
                {"short_slip_id": s["id"], "owed_directories": self.owed_directories(s["id"])}
                for s in self._all("SELECT id FROM short_slips ORDER BY id")
                if self.owed_directories(s["id"])
            ],
        }

    # ------------------------------------------------------------------
    # audit
    # ------------------------------------------------------------------

    def reading_audit(self) -> dict[str, Any]:
        """For each reader: what was actually read, at which tick, and what is owed."""
        readers = self._all("SELECT * FROM readers ORDER BY id")
        slips = self._all("SELECT id FROM short_slips ORDER BY id")
        summary: list[dict[str, Any]] = []
        for reader in readers:
            receipts = self._all(
                "SELECT * FROM reading_receipts WHERE reader_id=? ORDER BY read_tick, id",
                (reader["id"],),
            )
            owed = []
            for sid in slips:
                slip = self._slip(sid["id"])
                if slip["reader_id"] != reader["id"]:
                    continue
                owed_dirs = self.owed_directories(sid["id"])
                if owed_dirs:
                    owed.append({
                        "short_slip_id": sid["id"],
                        "cold_record_id": slip["cold_record_id"],
                        "owed_directories": owed_dirs,
                        "valid_through_tick": slip["valid_through_tick"],
                        "status": slip["status"],
                    })
            summary.append({
                "reader_id": reader["id"],
                "name": reader["name"],
                "library": reader["library"],
                "read": [
                    {
                        "directory": r["directory"],
                        "cold_record_id": r["cold_record_id"],
                        "read_tick": r["read_tick"],
                        "offline": bool(r["served_offline"]),
                    }
                    for r in receipts
                ],
                "owed": owed,
            })
        return {"readers": summary}
