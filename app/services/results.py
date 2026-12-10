"""
app/services/results.py

Shared result-computation logic for the admin Finalize Term / Class Result
Overview / Student Result screens (Phase 5) and the parent portal (Phase 6).
Nothing in this file is route-specific — both app/api/routes.py and (later)
app/portal/routes.py import from here rather than duplicating any of this.
"""

from datetime import datetime

from app.models import (
    db,
    ClassSubject,
    Student,
    Score,
    GradingScale,
    SchoolConfig,
    StudentTermResult,
    Term,
)


# ---------------------------------------------------------------------------
# 3.1 / 3.2 — eligible subjects / students for a class arm
# ---------------------------------------------------------------------------

def get_required_subjects(arm):
    return ClassSubject.query.filter_by(class_arm_id=arm.id).all()


def get_eligible_students(arm):
    return (
        Student.query.filter_by(class_arm_id=arm.id, is_active=True)
        .order_by(Student.full_name)
        .all()
    )


# ---------------------------------------------------------------------------
# 3.3 — per-student completeness
# ---------------------------------------------------------------------------

def is_student_complete(student, required_subjects, term, sess):
    scored_subject_ids = {
        s.subject_id
        for s in Score.query.filter_by(
            student_id=student.id, term_id=term.id, session_id=sess.id
        ).all()
    }
    required_subject_ids = {cs.subject_id for cs in required_subjects}
    return required_subject_ids.issubset(scored_subject_ids)


# ---------------------------------------------------------------------------
# Bulk loaders — one query per class instead of one (or more) per student.
# The per-student versions above caused N+1 query storms that pushed the
# Finalize Term page past gunicorn's 30s worker timeout on Railway.
# ---------------------------------------------------------------------------

def get_scores_by_student(student_ids, term, sess):
    """{student_id: {subject_id: Score}} for every student in one query."""
    out = {sid: {} for sid in student_ids}
    if not student_ids:
        return out
    rows = Score.query.filter(
        Score.student_id.in_(student_ids),
        Score.term_id == term.id,
        Score.session_id == sess.id,
    ).all()
    for sc in rows:
        out.setdefault(sc.student_id, {})[sc.subject_id] = sc
    return out


def get_results_by_student(student_ids, term, sess, status=None):
    """{student_id: StudentTermResult} in one query."""
    if not student_ids or term is None:
        return {}
    q = StudentTermResult.query.filter(
        StudentTermResult.student_id.in_(student_ids),
        StudentTermResult.term_id == term.id,
        StudentTermResult.session_id == sess.id,
    )
    if status:
        q = q.filter(StudentTermResult.status == status)
    return {r.student_id: r for r in q.all()}


def make_grade_lookup():
    """Loads the grading scale once; returns score -> GradingScale row or
    None, matching GradingScale.get_grade (highest min_score <= score)."""
    bands = GradingScale.query.order_by(GradingScale.min_score.desc()).all()

    def lookup(score):
        for band in bands:
            if band.min_score <= score:
                return band
        return None
    return lookup


# ---------------------------------------------------------------------------
# 3.4 — computing one student's totals
# ---------------------------------------------------------------------------

def compute_student_totals(student, required_subjects, term, sess):
    total = 0.0
    for cs in required_subjects:
        score = Score.query.filter_by(
            student_id=student.id,
            subject_id=cs.subject_id,
            term_id=term.id,
            session_id=sess.id,
        ).first()
        total += score.subject_total if score else 0.0  # missing = 0
    average = round(total / len(required_subjects), 1) if required_subjects else 0.0
    grade_row = GradingScale.get_grade(average)
    return round(total, 1), average, (grade_row.grade if grade_row else None)


# ---------------------------------------------------------------------------
# 3.5 — competition ranking ("1224")
# ---------------------------------------------------------------------------

def assign_positions(results):
    """results: list of (student, total) already sorted desc by total."""
    positions = []
    prev_total = None
    prev_position = 0
    for i, (student, total) in enumerate(results, start=1):
        if total != prev_total:
            prev_position = i
        positions.append((student, prev_position))
        prev_total = total
    return positions


# ---------------------------------------------------------------------------
# 3.6 — finalizing a class arm (the write path)
# ---------------------------------------------------------------------------

def _get_finalized_result(student_id, term, sess):
    """Returns the finalized StudentTermResult for this student/term/session,
    or None if that term doesn't exist yet or was never finalized. Used by
    third-term finalization to gather terms 1 and 2 for the session
    cumulative — a missing/unfinalized term is excluded, not treated as 0."""
    if term is None:
        return None
    return StudentTermResult.query.filter_by(
        student_id=student_id, term_id=term.id, session_id=sess.id, status="finalized"
    ).first()


def finalize_class_arm(arm, term, sess):
    """Caller must have already verified required_subjects and students are
    both non-empty. Idempotent / re-runnable — recomputes from current Score
    rows and overwrites any existing StudentTermResult rows.

    Third-term behaviour (term.order == 3): the StudentTermResult row
    written for this term stores the *whole-session* cumulative — first +
    second + third term combined — in cumulative_total/cumulative_average,
    with class_position ranked on that session-wide average, not just this
    term's own figures. Terms 1 and 2 are unaffected: they keep storing
    (and ranking on) that term's own total/average, exactly as before.
    A student missing a finalized term 1 or 2 result has that term simply
    excluded from the session average rather than counted as 0 — the
    average is over whichever terms actually exist.
    """
    required_subjects = get_required_subjects(arm)
    students = get_eligible_students(arm)
    student_ids = [st.id for st in students]

    # Load everything up front: a few queries per class, not per student.
    grade_of = make_grade_lookup()
    scores_by_student = get_scores_by_student(student_ids, term, sess)
    existing_results = get_results_by_student(student_ids, term, sess)

    computed = []
    for student in students:
        scores = scores_by_student.get(student.id, {})
        total = 0.0
        for cs in required_subjects:
            sc = scores.get(cs.subject_id)
            total += sc.subject_total if sc else 0.0  # missing = 0
        total = round(total, 1)
        average = round(total / len(required_subjects), 1) if required_subjects else 0.0
        grade_row = grade_of(average)
        computed.append((student, total, average, grade_row.grade if grade_row else None))

    def _write(student, cum_total, cum_average, grade, position):
        result = existing_results.get(student.id)
        if not result:
            result = StudentTermResult(student_id=student.id, term_id=term.id, session_id=sess.id)
            db.session.add(result)
        result.class_arm_id = arm.id
        result.cumulative_total = cum_total
        result.cumulative_average = cum_average
        result.overall_grade = grade
        result.class_position = position
        result.status = "finalized"
        result.finalized_at = datetime.utcnow()

    if term.order == 3:
        term1 = Term.query.filter_by(session_id=sess.id, order=1).first()
        term2 = Term.query.filter_by(session_id=sess.id, order=2).first()
        prior1_by_student = get_results_by_student(student_ids, term1, sess, status="finalized")
        prior2_by_student = get_results_by_student(student_ids, term2, sess, status="finalized")

        session_rows = []  # (student, session_total, session_average, session_grade)
        for student, total, average, grade in computed:
            available_totals = []
            available_averages = []
            for prior in (prior1_by_student.get(student.id), prior2_by_student.get(student.id)):
                if prior:
                    available_totals.append(prior.cumulative_total)
                    available_averages.append(prior.cumulative_average)

            # This term's own just-computed figures always count.
            available_totals.append(total)
            available_averages.append(average)

            session_total = round(sum(available_totals), 1)
            session_average = round(sum(available_averages) / len(available_averages), 1)
            session_grade_row = grade_of(session_average)
            session_rows.append((
                student, session_total, session_average,
                session_grade_row.grade if session_grade_row else None,
            ))

        session_rows.sort(key=lambda row: row[2], reverse=True)  # rank by session average
        ranked = assign_positions([(row[0], row[2]) for row in session_rows])
        position_by_student = {st.id: pos for st, pos in ranked}

        for student, session_total, session_average, session_grade in session_rows:
            _write(student, session_total, session_average, session_grade,
                   position_by_student[student.id])

        db.session.commit()
        return computed

    computed.sort(key=lambda row: row[1], reverse=True)
    ranked = assign_positions([(row[0], row[1]) for row in computed])
    position_by_student = {st.id: pos for st, pos in ranked}

    for student, total, average, grade in computed:
        _write(student, total, average, grade, position_by_student[student.id])

    db.session.commit()
    return computed


def refresh_finalized_class_arm_snapshots(class_arm_id, term, sess):
    """Refresh existing finalized snapshots for one class/term/session.

    Exact class_arm_id matches are authoritative, including inactive students
    whose historical results belong to this class. For legacy rows whose
    class_arm_id is NULL, infer membership only when the referenced student
    currently belongs to this class arm and is active (the same safe fallback
    used by the batch-result selection path).

    This function never creates result rows, assigns a class association,
    changes finalization metadata or commits. The caller owns the transaction.
    """
    if term is None or sess is None:
        raise ValueError("A term and session are required to refresh finalized results.")
    if class_arm_id is None:
        raise ValueError("A class arm is required to refresh finalized results.")

    # First collect snapshots with an explicit historical class association.
    snapshots_by_id = {
        result.id: result
        for result in (
            StudentTermResult.query
            .filter_by(
                class_arm_id=class_arm_id,
                term_id=term.id,
                session_id=sess.id,
                status="finalized",
            )
            .order_by(StudentTermResult.id)
            .with_for_update()
            .all()
        )
    }

    # Legacy fallback: a NULL class_arm_id is attributable to this class only
    # when its student is currently active in this exact class arm. Do not
    # mutate the NULL association; it remains NULL after refresh.
    legacy_snapshots = (
        StudentTermResult.query
        .join(Student, StudentTermResult.student_id == Student.id)
        .filter(
            StudentTermResult.class_arm_id.is_(None),
            StudentTermResult.term_id == term.id,
            StudentTermResult.session_id == sess.id,
            StudentTermResult.status == "finalized",
            Student.class_arm_id == class_arm_id,
            Student.is_active.is_(True),
        )
        .order_by(StudentTermResult.id)
        .with_for_update()
        .all()
    )
    for result in legacy_snapshots:
        snapshots_by_id[result.id] = result

    snapshots = sorted(snapshots_by_id.values(), key=lambda result: result.id)
    if not snapshots:
        # No finalized snapshot exists for this class/term/session. This is a
        # normal case: teacher score entry must not finalize draft results.
        return 0

    student_ids = list(dict.fromkeys(result.student_id for result in snapshots))
    # Preserve the same database ordering used by get_eligible_students() in
    # finalize_class_arm(); subsequent metric sorting is stable for tied ranks.
    students = (
        Student.query.filter(Student.id.in_(student_ids))
        .order_by(Student.full_name)
        .all()
    )
    found_student_ids = {student.id for student in students}
    missing_student_ids = sorted(set(student_ids) - found_student_ids)
    if missing_student_ids:
        raise ValueError(
            "Finalized results reference missing students: "
            + ", ".join(str(student_id) for student_id in missing_student_ids)
        )

    # Both explicit and safely inferred legacy snapshots are for this class arm,
    # so use this class arm's current required-subject definition, as the
    # existing finalization function does.
    required_subjects = get_required_subjects_by_class_arm_id(class_arm_id)
    if not required_subjects:
        raise ValueError(
            "The finalized class has no required subjects; "
            "snapshots were not refreshed."
        )

    scores_by_student = get_scores_by_student(student_ids, term, sess)
    grade_of = make_grade_lookup()

    # Match finalize_class_arm(): missing required-subject scores count as zero;
    # totals and averages are rounded to one decimal place.
    term_values = {}
    for student_id in student_ids:
        scores = scores_by_student.get(student_id, {})
        total = sum(
            scores[cs.subject_id].subject_total
            if cs.subject_id in scores else 0.0
            for cs in required_subjects
        )
        total = round(total, 1)
        average = round(total / len(required_subjects), 1)
        grade_row = grade_of(average)
        term_values[student_id] = {
            "total": total,
            "average": average,
            "grade": grade_row.grade if grade_row else None,
        }

    # Third-term snapshots store the whole-session cumulative. Reuse the
    # existing finalization rule: only prior finalized terms count; missing
    # prior terms are excluded rather than treated as zero.
    if term.order == 3:
        term1 = Term.query.filter_by(session_id=sess.id, order=1).first()
        term2 = Term.query.filter_by(session_id=sess.id, order=2).first()
        prior1 = get_results_by_student(student_ids, term1, sess, status="finalized")
        prior2 = get_results_by_student(student_ids, term2, sess, status="finalized")

        snapshot_by_student = {result.student_id: result for result in snapshots}
        rank_values = []
        for student in students:
            result = snapshot_by_student[student.id]
            current = term_values[student.id]
            prior_results = (prior1.get(result.student_id), prior2.get(result.student_id))
            available_totals = [
                prior.cumulative_total for prior in prior_results if prior is not None
            ]
            available_averages = [
                prior.cumulative_average for prior in prior_results if prior is not None
            ]
            available_totals.append(current["total"])
            available_averages.append(current["average"])

            cumulative_total = round(sum(available_totals), 1)
            cumulative_average = round(
                sum(available_averages) / len(available_averages), 1
            )
            grade_row = grade_of(cumulative_average)
            rank_values.append((
                result,
                student,
                cumulative_total,
                cumulative_average,
                grade_row.grade if grade_row else None,
            ))

        # Students are already in the same database full_name order as
        # get_eligible_students(); stable sorting preserves that tie order.
        rank_values.sort(key=lambda row: row[3], reverse=True)
        ranked = assign_positions([(row[1], row[3]) for row in rank_values])
        positions = {student.id: position for student, position in ranked}

        for result, _student, total, average, grade in rank_values:
            result.cumulative_total = total
            result.cumulative_average = average
            result.overall_grade = grade
            result.class_position = positions[result.student_id]
    else:
        snapshot_by_student = {result.student_id: result for result in snapshots}
        rank_values = []
        for student in students:
            result = snapshot_by_student[student.id]
            values = term_values[student.id]
            rank_values.append((
                result, student, values["total"], values["average"], values["grade"]
            ))

        # Students are already in the same database full_name order as
        # get_eligible_students(); stable sorting preserves that tie order.
        rank_values.sort(key=lambda row: row[2], reverse=True)
        ranked = assign_positions([(row[1], row[2]) for row in rank_values])
        positions = {student.id: position for student, position in ranked}

        for result, _student, total, average, grade in rank_values:
            result.cumulative_total = total
            result.cumulative_average = average
            result.overall_grade = grade
            result.class_position = positions[result.student_id]

    # Preserve class_arm_id (including NULL legacy values), remarks, status and
    # finalized_at. Only calculated snapshot fields and positions are refreshed.
    db.session.flush()
    return len(snapshots)


def get_required_subjects_by_class_arm_id(class_arm_id):
    """Load the required subjects attached to a class arm."""
    return ClassSubject.query.filter_by(class_arm_id=class_arm_id).all()


# ---------------------------------------------------------------------------
# §6 — shared context builder for the result document (admin + portal)
# ---------------------------------------------------------------------------

def build_result_context(result):
    """Returns the Jinja context shared by admin/student_result.html,
    portal/result_view.html, and portal/result_print.html — all three
    render `shared/_result_document.html` off of this exact shape."""
    student = result.student
    # Use the class the result was finalized in, so a promoted student's old
    # report cards keep their original class, subjects and class size.
    class_arm = result.class_arm or student.class_arm
    term = result.term
    sess = result.session

    config = SchoolConfig.query.first()
    ca_max = config.ca_max_score if config else 40
    exam_max = config.exam_max_score if config else 60

    if result.class_arm_id:
        class_size = StudentTermResult.query.filter_by(
            class_arm_id=class_arm.id, term_id=term.id, session_id=sess.id, status="finalized"
        ).count()
    else:
        class_size = Student.query.filter_by(class_arm_id=class_arm.id, is_active=True).count()

    required_subjects = get_required_subjects(class_arm)
    # Sort by subject name for stable, human-friendly ordering.
    required_subjects = sorted(required_subjects, key=lambda cs: cs.subject.name)

    subject_rows = []
    for cs in required_subjects:
        score = Score.query.filter_by(
            student_id=student.id,
            subject_id=cs.subject_id,
            term_id=term.id,
            session_id=sess.id,
        ).first()
        if score:
            subject_rows.append({
                "subject_name": cs.subject.name,
                "ca1": score.ca1,
                "ca2": score.ca2,
                "ca3": score.ca3,
                "ca_total": score.ca_total,
                "exam_score": score.exam_score,
                "subject_total": score.subject_total,
                "grade": score.subject_grade,
                "remark": score.subject_remark,
            })
        else:
            subject_rows.append({
                "subject_name": cs.subject.name,
                "ca1": None,
                "ca2": None,
                "ca3": None,
                "ca_total": None,
                "exam_score": None,
                "subject_total": None,
                "grade": None,
                "remark": None,
            })

    return {
        "student": student,
        "class_arm": class_arm,
        "term": term,
        "session": sess,
        "result": result,
        "class_size": class_size,
        "subject_rows": subject_rows,
        "ca_max": ca_max,
        "exam_max": exam_max,
    }
