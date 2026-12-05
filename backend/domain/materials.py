"""Issue reprint stock from one shared embossed roll to as many batches as fit.

A shift hands in, for each crop batch, the test pieces it would accept as the
batch's placard and the length of stock each would need.  Every candidate is
screened against the calibration reads with the same ReliefF vote that guards
mounting; a batch receives stock only through a candidate that clears the
original 0.6 threshold, and never through more than one candidate.

The greenhouse wants as many batches as possible to get a placard, yet a print
that only just clears 0.6 can still be misread at a dark doorway.  The material
list therefore records every batch that has to wait, the test piece that was
picked, and why: pass vote, material length, whether a shorter passing piece
was chosen because the best one would not fit, and a ``door_check`` flag for a
borderline pass that must survive the on-site reads before it is mounted.

Two shifts may hand in requisitions at the same time.  Allocation locks the
roll and re-reads its remaining length under the lock, so the lengths of both
lists can never add up past what is left on the roll.  A batch is promised to
at most one live list: the request takes a per-batch advisory lock and checks
for an existing allocation, and the batches of one list are locked in code
order so two shifts naming the same batches cannot deadlock.

Cancelling refunds only stock that has not been cut yet.  The refund is a
single row per requisition, written under the requisition row lock and the
roll row lock, so a retry after a dropped connection returns the first refund
read-only instead of crediting the roll twice.
"""
from hashlib import sha256
import json

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import calibration_reads, designs, relieff

# The same 0.6 vote threshold that already guards physical mounting; a print
# must reach it, and one within BORDERLINE_MARGIN of it clears the bar only
# provisionally and needs the doorway read before the placard goes up.
THRESHOLD = .6
BORDERLINE_MARGIN = .1

Code = Field(pattern=r"^[A-Z0-9-]{3,30}$")


class Candidate(BaseModel):
    marker: str = Code
    length_mm: int = Field(gt=0, le=100_000)


class BatchRequest(BaseModel):
    batch: str = Field(pattern=r"^[A-Z0-9-]{3,30}$")
    candidates: list[Candidate] = Field(min_length=1, max_length=20)


class Create(BaseModel):
    registration: str = Code
    roll: str = Code
    batches: list[BatchRequest] = Field(min_length=1, max_length=50)


class Cut(BaseModel):
    length_mm: int = Field(gt=0, le=100_000)


class Roll(BaseModel):
    code: str = Code
    pattern: str = Field(min_length=2, max_length=100)
    total_mm: int = Field(gt=0, le=10_000_000)


# --------------------------------------------------------------------------- ids

def _advisory(conn, label):
    """Transaction-scoped advisory lock keyed by a stable 64-bit string hash."""
    key = int.from_bytes(sha256(label.encode()).digest()[:8], "big", signed=True)
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (key,))


def request_digest(body):
    return sha256(json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- rolls

def add_roll(conn, body):
    return conn.execute(
        "INSERT INTO material_rolls(code,pattern,total_mm,remaining_mm) "
        "VALUES(%s,%s,%s,%s) RETURNING *",
        (body.code, body.pattern, body.total_mm, body.total_mm),
    ).fetchone()


def rolls(conn):
    return conn.execute("SELECT * FROM material_rolls ORDER BY code").fetchall()


def _roll(conn, code):
    row = conn.execute("SELECT * FROM material_rolls WHERE code=%s", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "Embossed material roll not found")
    return row


# --------------------------------------------------------------------------- choices

def _ordered(candidates):
    """Passing pieces in preference order: vote, then shorter stock, then code."""
    return sorted(
        (c for c in candidates if c["eligible"]),
        key=lambda c: (-c["vote"], c["length_mm"], c["marker"]),
    )


def _pick(passing, remaining):
    """Pick the best passing piece that fits what is left on the roll.

    Returns ``(chosen, reason_code)`` or ``(None, "insufficient_material")``.
    If the best-voted piece does not fit, a shorter passing piece is chosen,
    which is the trade-off the material list has to explain.
    """
    if not passing:
        return None, "no_passing_candidate"
    best = passing[0]
    for item in passing:
        if item["length_mm"] <= remaining:
            return item, "best_vote" if item is best else "fits_remaining"
    return None, "insufficient_material"


def _door_margin(vote):
    return round(float(vote) - THRESHOLD, 6)


def _passing_note(item, chosen):
    margin = _door_margin(item["vote"])
    note = f"vote {item['vote']:.2f} clears {THRESHOLD:.2f} (margin {margin:+.2f})"
    if chosen and item["vote"] <= THRESHOLD + BORDERLINE_MARGIN:
        note += "; borderline pass, confirm at the door before mounting"
    return note


# --------------------------------------------------------------------------- create

def _prepare(conn, body, corpus):
    """Validate every listed batch and candidate, and freeze one screen each."""
    seen_batches, seen_markers, prepared = set(), set(), []
    for entry in body.batches:
        if entry.batch in seen_batches:
            raise DomainError(422, "A batch may be listed only once per material list")
        seen_batches.add(entry.batch)
        if conn.execute("SELECT * FROM crops WHERE batch=%s", (entry.batch,)).fetchone() is None:
            raise DomainError(404, f"Crop lot {entry.batch} is not registered")
        rows = []
        for wanted in entry.candidates:
            if wanted.marker in seen_markers:
                raise DomainError(422, "A test piece may appear only once per material list")
            seen_markers.add(wanted.marker)
            marker = designs.row(conn, wanted.marker)
            if marker["batch"] != entry.batch:
                raise DomainError(409, f"{wanted.marker} does not belong to batch {entry.batch}")
            if marker["state"] != "draft":
                raise DomainError(409, f"{wanted.marker} is not a draft test piece")
            result = relieff.screen(marker, corpus)
            screening = conn.execute(
                "INSERT INTO marker_screenings(marker,result) VALUES(%s,%s) RETURNING id",
                (marker["code"], Jsonb(result)),
            ).fetchone()["id"]
            rows.append({
                "marker": marker["code"],
                "length_mm": wanted.length_mm, "result": result,
                "vote": float(result["neighborhood_vote"]),
                "margin": _door_margin(result["neighborhood_vote"]),
                "eligible": bool(result["eligible"]), "screening": screening,
            })
        prepared.append({"batch": entry.batch, "candidates": rows})
    return prepared


def _in_use(conn, batch):
    return conn.execute(
        "SELECT * FROM batch_material_allocations WHERE batch=%s", (batch,),
    ).fetchone()


def create(conn, body, actor):
    digest = request_digest(body)
    # The registration is the retry key: two simultaneous submissions of the
    # same list are serialized here, and the loser sees the committed row.
    _advisory(conn, "material-registration:" + body.registration)
    prior = conn.execute(
        "SELECT * FROM material_requisitions WHERE registration=%s", (body.registration,),
    ).fetchone()
    if prior is not None:
        if prior["request_sha256"] != digest:
            raise DomainError(409, "Registration already used for a different material list")
        return detail(conn, prior["id"], replayed=True)

    # Take the material-batch advisory locks before any write.  A batch named
    # by two simultaneous lists is decided here, in code order on both sides,
    # so neither list is half-recorded when the other wins and neither can
    # deadlock waiting on the other's inserted rows.
    # The roll row is locked before the screens are inserted for the same
    # reason: two lists on one roll queue on the row lock instead of on the
    # unique index of the shared screening rows.
    roll = _roll(conn, body.roll)
    if roll["state"] != "open":
        raise DomainError(409, "The embossed roll is no longer open for requisitions")
    for code in sorted(entry.batch for entry in body.batches):
        _advisory(conn, "material-batch:" + code)
    locked = conn.execute(
        "SELECT * FROM material_rolls WHERE code=%s FOR UPDATE", (body.roll,),
    ).fetchone()
    remaining = int(locked["remaining_mm"])
    already_issued = int(locked["total_mm"]) - remaining

    requisition = conn.execute(
        "INSERT INTO material_requisitions(registration,request_sha256,roll,requested_by,issued_mm) "
        "VALUES(%s,%s,%s,%s,%s) RETURNING *",
        (body.registration, digest, body.roll, actor, 0),
    ).fetchone()

    # Screens are recorded before allocation, so a later re-read of the list
    # shows exactly which evidence each choice rested on.
    stick = _prepare(conn, body, calibration_reads.load(conn))
    blocked = {entry["batch"]: _in_use(conn, entry["batch"]) for entry in stick}

    chosen, skipped = {}, {}
    ready = [entry for entry in stick if blocked[entry["batch"]] is None
             and _ordered(entry["candidates"])]
    # Patches with the least stock go first so one long test piece cannot
    # starve two batches that would each fit in a shorter one.
    ready.sort(key=lambda entry: (
        _ordered(entry["candidates"])[0]["length_mm"],
        -_ordered(entry["candidates"])[0]["vote"],
        entry["batch"],
    ))

    for entry in ready:
        passing = _ordered(entry["candidates"])
        before = remaining
        item, why = _pick(passing, remaining)
        if item is None:
            skipped[entry["batch"]] = before
            continue
        chosen[entry["batch"]] = (item, why, before)
        remaining -= int(item["length_mm"])
    issued = sum(int(item["length_mm"]) for item, _, _ in chosen.values())

    conn.execute("UPDATE material_rolls SET remaining_mm=%s WHERE code=%s", (remaining, body.roll))
    conn.execute("UPDATE material_requisitions SET issued_mm=%s WHERE id=%s", (issued, requisition["id"]))

    for entry in stick:
        batch, occupied = entry["batch"], blocked[entry["batch"]]
        passing = _ordered(entry["candidates"])
        pick = chosen.get(batch)
        if occupied is not None:
            outcome = "waiting"
            reason_code = "batch_in_use"
            reason = (f"Batch already holds stock from requisition {occupied['requisition']} "
                      f"({occupied['marker']}, {occupied['length_mm']} mm)")
        elif pick is None:
            outcome = "waiting"
            reason_code = "insufficient_material" if passing else "below_threshold"
            if passing:
                smallest = min(item["length_mm"] for item in passing)
                reason = (f"No passing piece fits the {skipped.get(batch, remaining)} mm left "
                          f"when this batch's turn came (shortest passing piece needs {smallest} mm); "
                          f"{already_issued} mm of this roll was already issued to earlier lists")
            else:
                best = max(entry["candidates"], key=lambda c: (c["vote"], -c["length_mm"], c["marker"]))
                reason = (f"No test piece clears the original {THRESHOLD:.2f} threshold; "
                          f"best is {best['marker']} at {best['vote']:.2f}")
        else:
            item, why, before = pick
            outcome = "selected"
            reason_code = why
            if why == "best_vote":
                reason = f"Selected {item['marker']}: {_passing_note(item, True)}"
            else:
                best = passing[0]
                reason = (f"Selected {item['marker']}: best {best['marker']} ({best['vote']:.2f}) "
                          f"needs {best['length_mm']} mm, more than the {before} mm then left; "
                          f"{_passing_note(item, True)}")
            conn.execute(
                "INSERT INTO batch_material_allocations(batch,requisition,marker,length_mm) "
                "VALUES(%s,%s,%s,%s)",
                (batch, requisition["id"], item["marker"], item["length_mm"]),
            )

        conn.execute(
            "INSERT INTO requisition_lines(requisition,batch,outcome,marker,length_mm,vote,margin,"
            "door_check,reason_code,reason,screening) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (requisition["id"], batch, outcome,
             pick[0]["marker"] if pick else None,
             pick[0]["length_mm"] if pick else None,
             pick[0]["vote"] if pick else (passing[0]["vote"] if passing else
                                           max(entry["candidates"], key=lambda c: c["vote"])["vote"]),
             pick[0]["margin"] if pick else (passing[0]["margin"] if passing else
                                             max(entry["candidates"], key=lambda c: c["vote"])["margin"]),
             bool(pick and pick[0]["vote"] <= THRESHOLD + BORDERLINE_MARGIN),
             reason_code, reason, pick[0]["screening"] if pick else None),
        )

        for cand in entry["candidates"]:
            if pick and cand["marker"] == pick[0]["marker"]:
                code_, note = "chosen", reason
            elif not cand["eligible"]:
                code_, note = "below_threshold", f"Vote {cand['vote']:.2f} is below {THRESHOLD:.2f}"
            elif occupied is not None:
                code_, note = "batch_in_use", "Batch already holds stock under another requisition"
            elif pick is None:
                code_, note = reason_code, reason
            elif pick[1] == "fits_remaining" and cand["length_mm"] > pick[2]:
                # The better-voted piece was skipped because it did not fit.
                code_, note = "did_not_fit", (
                    f"Vote {cand['vote']:.2f} is higher but {cand['length_mm']} mm "
                    f"exceeded the {pick[2]} mm then left on the roll"
                )
            elif cand["length_mm"] > pick[0]["length_mm"]:
                code_, note = "lower_vote_and_longer", (
                    f"Vote {cand['vote']:.2f} at {cand['length_mm']} mm loses to "
                    f"{pick[0]['marker']} at {pick[0]['vote']:.2f} and {pick[0]['length_mm']} mm"
                )
            else:
                code_, note = "lower_vote", (
                    f"Vote {cand['vote']:.2f} is below the selected {pick[0]['vote']:.2f}"
                )
            conn.execute(
                "INSERT INTO requisition_candidates(requisition,batch,marker,length_mm,vote,margin,"
                "eligible,chosen,reason_code,reason,screening) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (requisition["id"], batch, cand["marker"], cand["length_mm"], cand["vote"],
                 cand["margin"], cand["eligible"],
                 bool(pick and cand["marker"] == pick[0]["marker"]), code_, note, cand["screening"]),
            )
    return detail(conn, requisition["id"], replayed=False)


# --------------------------------------------------------------------------- cuts

def add_cut(conn, ident, body, actor):
    requisition = _requisition(conn, ident, lock=True)
    if requisition["state"] != "issued":
        raise DomainError(409, "A cancelled requisition no longer accepts cut stock")
    already = conn.execute(
        "SELECT COALESCE(SUM(length_mm),0) AS total FROM requisition_cuts WHERE requisition=%s",
        (ident,),
    ).fetchone()["total"]
    if int(already) + body.length_mm > int(requisition["issued_mm"]):
        raise DomainError(409, f"Cut length exceeds the {requisition['issued_mm']} mm issued")
    conn.execute(
        "INSERT INTO requisition_cuts(requisition,length_mm,recorded_by) VALUES(%s,%s,%s)",
        (ident, body.length_mm, actor),
    )
    return detail(conn, ident)


# --------------------------------------------------------------------------- cancel

def cancel(conn, ident, actor):
    """Refund only uncut stock; a retry returns the first refund untouched."""
    requisition = _requisition(conn, ident, lock=True)
    existing = conn.execute(
        "SELECT * FROM requisition_cancellations WHERE requisition=%s", (ident,),
    ).fetchone()
    if existing is not None:
        return detail(conn, ident, replayed=True)
    if requisition["state"] != "issued":
        raise DomainError(409, "Requisition is not open for cancellation")
    cut = int(conn.execute(
        "SELECT COALESCE(SUM(length_mm),0) AS total FROM requisition_cuts WHERE requisition=%s",
        (ident,),
    ).fetchone()["total"])
    refund = int(requisition["issued_mm"]) - cut
    if refund < 0:
        raise DomainError(409, "Cut length exceeds issued material")

    # Lock the roll after the requisition, never the other way round, so
    # simultaneous cancellations cannot deadlock; the credit lands once.
    conn.execute("SELECT * FROM material_rolls WHERE code=%s FOR UPDATE", (requisition["roll"],))
    conn.execute("UPDATE material_rolls SET remaining_mm=remaining_mm+%s WHERE code=%s",
                 (refund, requisition["roll"]))
    conn.execute(
        "UPDATE material_requisitions SET state='cancelled', refunded_mm=%s, cancelled_at=now() "
        "WHERE id=%s", (refund, ident),
    )
    conn.execute("DELETE FROM batch_material_allocations WHERE requisition=%s", (ident,))
    conn.execute(
        "INSERT INTO requisition_cancellations(requisition,cut_mm,refunded_mm,cancelled_by) "
        "VALUES(%s,%s,%s,%s)", (ident, cut, refund, actor),
    )
    return detail(conn, ident, replayed=False)


# --------------------------------------------------------------------------- reads

def _requisition(conn, ident, *, lock=False):
    row = conn.execute(
        "SELECT * FROM material_requisitions WHERE id=%s" + (" FOR UPDATE" if lock else ""), (ident,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Material requisition not found")
    return row


def detail(conn, ident, replayed=False):
    requisition = _requisition(conn, ident)
    roll = conn.execute("SELECT * FROM material_rolls WHERE code=%s", (requisition["roll"],)).fetchone()
    lines = conn.execute(
        "SELECT * FROM requisition_lines WHERE requisition=%s ORDER BY batch", (ident,),
    ).fetchall()
    candidates = conn.execute(
        "SELECT * FROM requisition_candidates WHERE requisition=%s ORDER BY batch, marker", (ident,),
    ).fetchall()
    cuts = conn.execute(
        "SELECT id, length_mm, recorded_by, recorded_at FROM requisition_cuts "
        "WHERE requisition=%s ORDER BY id", (ident,),
    ).fetchall()
    cancellation = conn.execute(
        "SELECT * FROM requisition_cancellations WHERE requisition=%s", (ident,),
    ).fetchone()
    wait = [line["batch"] for line in lines if line["outcome"] == "waiting"]
    picked = [line["batch"] for line in lines if line["outcome"] == "selected"]
    return {
        "requisition": requisition,
        "roll": roll,
        "lines": lines,
        "candidates": candidates,
        "cuts": cuts,
        "cancellation": cancellation,
        "summary": {"selected": len(picked), "waiting": len(wait),
                    "waiting_batches": wait, "issued_mm": requisition["issued_mm"]},
        "replayed": replayed,
    }
