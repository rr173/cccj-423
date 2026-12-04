"""Command line for grading, errata, review rounds and result publication.

Run ``python -m carto.grading_cli --help`` for the full command list.  The data
root is shared with ``carto.distribution`` so the same room handout ledger that
confirms issuance is used to decide whose paper may be graded.

Typical session::

    python -m carto.grading_cli --root ./distdata questions --spec 'Q1:5,Q2:3,Q3:2'
    python -m carto.grading_cli --root ./distdata sheet \
        --roll-no P-A-001 --answers '{"Q1":"7","Q2":"8","Q3":null}'
    python -m carto.grading_cli --root ./distdata rule \
        --issue-no PRINT-2026-A --edition v0 --mappings '{"Q1":{"7":5,"8":2}}'
    python -m carto.grading_cli --root ./distdata score --roll-no P-A-001
    python -m carto.grading_cli --root ./distdata review request \
        --roll-no P-A-001 --question Q1
    python -m carto.grading_cli --root ./distdata review decide \
        --round-id RVW-... --score 4 --by teacher
    python -m carto.grading_cli --root ./distdata rule correct \
        --issue-no PRINT-2026-A --edition v0 --mappings '{"Q1":{"7":1}}'
    python -m carto.grading_cli --root ./distdata publish \
        --publication-no PUB-2026-A-1 --rolls P-A-001,P-A-002
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .distribution.errors import DistributionError
from .grading import GradingService

Sources = dict[str, Any]


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _json_arg(raw: str | None, *, default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON argument: {exc}") from exc


def _csv(raw: str | None) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def _open(args: argparse.Namespace) -> GradingService:
    return GradingService(Path(args.root) / "academy")


# --------------------------------------------------------------- questions


def _cmd_questions(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        spec = []
        for item in _csv(args.spec):
            if ":" in item:
                question_no, full_score = item.split(":", 1)
                spec.append({"question_no": question_no, "full_score": int(full_score)})
            else:
                spec.append({"question_no": item, "full_score": 0})
        _print_json(grading.register_questions(spec))
        return 0
    finally:
        grading.close()


def _cmd_questions_list(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.questions())
        return 0
    finally:
        grading.close()


# ------------------------------------------------------------------ sheets


def _cmd_sheet_register(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        result = grading.register_answer_sheet(
            roll_no=args.roll_no,
            answers=_json_arg(args.answers, default={}),
            caller_ref=args.caller_ref,
        )
        _print_json(result)
        return 0
    finally:
        grading.close()


def _cmd_sheet_show(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.answer_sheet(args.roll_no))
        return 0
    finally:
        grading.close()


# ------------------------------------------------------------------- rules


def _cmd_rule_create(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.create_rule(
                issue_no=args.issue_no,
                map_edition_id=args.edition,
                full_scores=_json_arg(args.full_scores),
                mappings=_json_arg(args.mappings),
                note=args.note or "",
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_rule_correct(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.correct_rule(
                issue_no=args.issue_no,
                map_edition_id=args.edition,
                full_scores=_json_arg(args.full_scores),
                mappings=_json_arg(args.mappings),
                note=args.note or "",
                author=args.author or "academic-affairs",
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_rule_show(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.rule_view(args.rule_id))
        return 0
    finally:
        grading.close()


def _cmd_rule_current(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.active_rule(args.issue_no, args.edition))
        return 0
    finally:
        grading.close()


def _cmd_rule_history(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.rules_for(args.issue_no, args.edition))
        return 0
    finally:
        grading.close()


def _cmd_errata(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.errata_for(args.issue_no, args.edition))
        return 0
    finally:
        grading.close()


# ----------------------------------------------------------------- reviews


def _cmd_review_request(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.request_review(
                roll_no=args.roll_no, question_no=args.question,
                requested_by=args.by or "teacher",
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_review_reopen(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        previous = grading.review_view(args.round_id)
        _print_json(
            grading.reopen_review(
                roll_no=previous["roll_no"],
                question_no=previous["question_no"],
                requested_by=args.by or "teacher",
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_review_decide(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.decide_review(
                round_id=args.round_id, score=args.score,
                decided_by=args.by, note=args.note or "",
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_review_show(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.review_view(args.round_id))
        return 0
    finally:
        grading.close()


def _cmd_review_list(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.reviews_for(args.roll_no))
        return 0
    finally:
        grading.close()


# ------------------------------------------------------------------ scores


def _cmd_score(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.grade_sheet(args.roll_no))
        return 0
    finally:
        grading.close()


def _cmd_confirmed(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json({"roll_no": args.roll_no, "confirmed_issuance": grading.academy.confirmed_issuance(args.roll_no)})
        return 0
    finally:
        grading.close()


# ------------------------------------------------------------- publication


def _cmd_batch_prepare(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.prepare_batch(
                rolls=_csv(args.rolls),
                publication_no=args.publication_no,
                batch_id=args.batch_id,
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_batch_show(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.batch_view(args.batch_id))
        return 0
    finally:
        grading.close()


def _cmd_publish(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(
            grading.publish_batch(
                publication_no=args.publication_no,
                rolls=_csv(args.rolls) or None,
                batch_id=args.batch_id,
                require_stable=not args.allow_changed_basis,
            )
        )
        return 0
    finally:
        grading.close()


def _cmd_publication_show(args: argparse.Namespace) -> int:
    grading = _open(args)
    try:
        _print_json(grading.publication_view(args.publication_no))
        return 0
    finally:
        grading.close()


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carto-grading",
        description="Grading, erratum, review and formal result publication",
    )
    parser.add_argument("--root", default="./distdata", help="distribution/grading data root")
    sub = parser.add_subparsers(dest="group", required=True)

    p = sub.add_parser("questions", help="register the fixed question catalog (Q1:5,Q2:3)")
    p.add_argument("--spec", required=True, help="comma separated QUESTION:FULL_SCORE")
    p.set_defaults(func=_cmd_questions)
    p = sub.add_parser("questions-list", help="list the question catalog")
    p.set_defaults(func=_cmd_questions_list)

    sheet = sub.add_parser("sheet", help="answer sheet commands")
    ssub = sheet.add_subparsers(dest="command", required=True)
    p = ssub.add_parser("register", help="register the original answer sheet of a roll")
    p.add_argument("--roll-no", required=True)
    p.add_argument("--answers", required=True, help='JSON, e.g. {"Q1":"7","Q2":null}')
    p.add_argument("--caller-ref")
    p.set_defaults(func=_cmd_sheet_register)
    p = ssub.add_parser("show", help="show the registered original answer sheet")
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_sheet_show)

    rule = sub.add_parser("rule", help="scoring rule commands")
    rsub = rule.add_subparsers(dest="command", required=True)
    p = rsub.add_parser("create", help="create the initial rule for issue+map edition")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition", required=True, help="pinned map edition id")
    p.add_argument("--full-scores", help="JSON full scores (catalog without scores only)")
    p.add_argument("--mappings", help='JSON, e.g. {"Q1":{"7":5,"8":2},"Q2":"9"}')
    p.add_argument("--note", default="")
    p.set_defaults(func=_cmd_rule_create)
    p = rsub.add_parser("correct", help="correct full scores / cell→points; keeps old rule")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition", required=True)
    p.add_argument("--full-scores")
    p.add_argument("--mappings")
    p.add_argument("--note", default="")
    p.add_argument("--author", default="academic-affairs")
    p.set_defaults(func=_cmd_rule_correct)
    p = rsub.add_parser("show", help="show a rule by rule id (including old versions)")
    p.add_argument("--rule-id", required=True)
    p.set_defaults(func=_cmd_rule_show)
    p = rsub.add_parser("current", help="show the active rule for issue+edition")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition", required=True)
    p.set_defaults(func=_cmd_rule_current)
    p = rsub.add_parser("history", help="all rule versions for issue+edition")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition", required=True)
    p.set_defaults(func=_cmd_rule_history)
    p = rsub.add_parser("errata", help="immutable erratum records")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition", required=True)
    p.set_defaults(func=_cmd_errata)

    review = sub.add_parser("review", help="teacher review rounds")
    vsub = review.add_subparsers(dest="command", required=True)
    p = vsub.add_parser("request", help="open a review round for one question of a sheet")
    p.add_argument("--roll-no", required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--by", default="teacher")
    p.set_defaults(func=_cmd_review_request)
    p = vsub.add_parser("decide", help="adjudicate the actual score of a pending round")
    p.add_argument("--round-id", required=True)
    p.add_argument("--score", required=True, type=int)
    p.add_argument("--by", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=_cmd_review_decide)
    p = vsub.add_parser("reopen", help="reopen a round voided by an erratum")
    p.add_argument("--round-id", required=True)
    p.add_argument("--by", default="teacher")
    p.set_defaults(func=_cmd_review_reopen)
    p = vsub.add_parser("show", help="show a review round")
    p.add_argument("--round-id", required=True)
    p.set_defaults(func=_cmd_review_show)
    p = vsub.add_parser("list", help="all review rounds of a roll")
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_review_list)

    p = sub.add_parser("score", help="visible itemised score preview of one roll")
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_score)
    p = sub.add_parser("confirmed", help="confirmed issuance for a roll (grading gate)")
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_confirmed)

    batch = sub.add_parser("batch", help="prepare a publication batch incrementally")
    bsub = batch.add_subparsers(dest="command", required=True)
    p = bsub.add_parser("prepare", help="create/extend a preparation batch")
    p.add_argument("--publication-no", required=True)
    p.add_argument("--rolls", required=True, help="comma separated roll numbers")
    p.add_argument("--batch-id")
    p.set_defaults(func=_cmd_batch_prepare)
    p = bsub.add_parser("show", help="show a preparation batch")
    p.add_argument("--batch-id", required=True)
    p.set_defaults(func=_cmd_batch_show)

    p = sub.add_parser("publish", help="publish a batch as an immutable result")
    p.add_argument("--publication-no", required=True)
    p.add_argument("--rolls", help="required for a brand new batch")
    p.add_argument("--batch-id")
    p.add_argument(
        "--allow-changed-basis",
        action="store_true",
        help="use the current basis consistently instead of refusing when it changed",
    )
    p.set_defaults(func=_cmd_publish)
    p = sub.add_parser("publication", help="look up a published result by publication no")
    p.add_argument("--publication-no", required=True)
    p.set_defaults(func=_cmd_publication_show)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (DistributionError, ValueError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
