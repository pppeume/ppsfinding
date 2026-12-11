"""CLI 엔트리포인트: probe(엔드포인트 진단) / collect(수집·적재)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .company import load_company, load_rules
from .config import REPO_ROOT
from .config import KeywordConfig, Source, load_keywords, load_sources
from .enrich import Enrichment, fetch_enrichment
from .g2b_client import ApiPage, G2BClient, G2BError
from .matcher import match
from .normalize import KST, Record, to_record
from .notion_sink import NotionSink
from .qualification import evaluate
from .scoring import score as score_record

log = logging.getLogger("g2b_watch")


def load_dotenv(path: Path | None = None) -> list[str]:
    """저장소 루트의 .env 를 읽어 환경변수로 넣는다(이미 설정된 값은 덮지 않는다).

    로컬·사내 PC 에서 돌릴 때 매번 export 하지 않아도 되게 하기 위한 것.
    GitHub Actions 에서는 .env 가 없으므로 아무 일도 하지 않는다.
    """
    env_path = path or (REPO_ROOT / ".env")
    if not env_path.exists():
        return []

    loaded: list[str] = []
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def dump_json(path: str | Path, records: list[Record]) -> bool:
    """결과를 JSON 파일로 남긴다. 실패해도 예외를 올리지 않고 False 를 준다.

    `--json-out out/result.json` 처럼 아직 없는 디렉터리를 가리킬 수 있으므로 먼저 만든다.
    이건 진단용 산출물이라, 여기서 넘어진다고 이미 수집·판정을 마친 결과를
    Notion 에 못 올리는 일이 있어서는 안 된다.
    """
    out_path = Path(path)
    payload = [{k: v for k, v in vars(rec).items() if k != "raw"} for rec in records]
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        log.error("JSON 저장 실패(수집 결과는 그대로 적재합니다): %s", exc)
        return False
    log.info("JSON 저장: %s", out_path)
    return True


def _setup_logging(verbose: bool) -> None:
    # CI 로그에서 print 출력이 logging 뒤로 밀리지 않도록 라인 버퍼링으로 바꾼다
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:  # pragma: no cover - 아주 오래된 파이썬
        pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )


def _window(days: int) -> tuple[datetime, datetime]:
    end = datetime.now(KST)
    return end - timedelta(days=days), end


# 정기 수집 스케줄은 월~금(KST) 아침에만 돈다(.github/workflows/collect.yml, cron "0 23 * * 0-4").
# 조회창이 늘 2일이면 금요일 아침 이후 게시된 공고는 **어느 실행에도 잡히지 않는다.**
#   금요일 실행 → [수 08:00, 금 08:00]
#   월요일 실행 → [토 08:00, 월 08:00]   ← 금 08:00~토 08:00 이 비어 있다
# 금요일 업무시간에 올라온 공고가 매주 통째로 빠지는 구멍이라, 월요일만 창을 넓혀 덮는다.
# 조회가 '일부' 실패한 실행을 언제 실패로 볼지. 키워드 한둘이 흔들리는 건 흔한
# 일이라 초록으로 두지만, 절반 넘게 못 받았다면 그날 수집은 사실상 빠진 것이다.
# 그런 실행이 초록으로 끝나면 로그를 열어 보기 전까지 아무도 모른다 — 실제로
# GitHub Actions 로그는 뒤에서부터 잘려 경고 줄까지 닿지 않는 경우가 많다.
INCOMPLETE_FETCH_RATIO = 0.5

DEFAULT_LOOKBACK_DAYS = 2
# 3일이 아니라 4일인 이유: GitHub 스케줄은 수십 분에서 열두 시간까지 늦게 발화해
# 창의 양끝이 흔들린다. 3일이면 경계가 금요일 실행의 시작점에 딱 붙어, 지연 조합에
# 따라 다시 틈이 생긴다.
MONDAY_LOOKBACK_DAYS = 4

# 정기 실행의 설계 시각(KST). cron `0 23 * * 0-4` 가 가리키는 바로 그 시각이다.
SCHEDULE_SLOT_HOUR = 8


def schedule_slot(now: datetime | None = None) -> datetime:
    """이 실행이 원래 맡은 «발화 슬롯»(KST). 지연 크기와 무관하게 정해진다.

    정기 실행은 08:00 KST 슬롯을 맡지만 실제 발화는 한참 뒤일 수 있다(실측 최장
    739분 = 2026-12-01 의 20:19 KST). 그래서 «지금 몇 시냐»가 아니라 «직전 08:00 KST
    가 언제냐»로 슬롯을 정한다. 발화가 자정을 넘겨 다음 날로 넘어가도 슬롯은 원래
    날짜에 그대로 남는다.
    """
    now = (now or datetime.now(KST)).astimezone(KST)
    slot = now.replace(hour=SCHEDULE_SLOT_HOUR, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    return slot


def lookback_days(now: datetime | None = None) -> int:
    """정기 수집이 볼 조회 기간(일). 월요일 슬롯만 넓힌다.

    겹치는 구간은 Notion 의 공고번호로 중복 제거되므로 재적재되지 않는다.
    늘어난 이틀이 토·일이라 실제 공고량은 평일 2일 창과 비슷하고, 보조 조회
    (전국 공고 일괄 스캔)의 페이지 상한에도 여유가 그대로 남는다.

    **요일은 실행 시각이 아니라 슬롯에서 읽는다.** 실행 시각으로 읽으면, 월요일
    발화가 자정을 넘겨 화요일 00:40 KST 에 돌 때 «화요일 실행»이 되어 창이 2일로
    줄고 — 금요일 업무시간 공고가 통째로 빠진다. 4일 창을 둔 이유가 바로 그 구멍을
    막는 것이었으므로, 지연이 커질수록 그 보호가 사라지는 구조였다. 실측 지연이
    739분까지 올라온 지금(자정 넘김까지 221분 남았다) 이건 가정이 아니다.
    """
    return (
        MONDAY_LOOKBACK_DAYS
        if schedule_slot(now).weekday() == 0
        else DEFAULT_LOOKBACK_DAYS
    )


def cmd_lookback_days(args: argparse.Namespace) -> int:
    """워크플로가 --days 에 넣을 값을 계산해 준다."""
    print(lookback_days())
    return 0


# --- probe -------------------------------------------------------------------


def _tcp_check(host: str, port: int, timeout: float = 8.0) -> str:
    """TCP 연결만 확인한다. 인증·경로 문제와 네트워크 차단을 구분하기 위한 진단."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return "열림"
    except socket.timeout:
        return "타임아웃 (방화벽/미개방 가능성)"
    except OSError as exc:
        return f"실패 ({exc.__class__.__name__}: {exc})"


def _print_connectivity(base: str) -> None:
    host = urlparse(base).hostname or base
    print(f"네트워크 진단 — {host}")
    for port, label in ((80, "http"), (443, "https")):
        print(f"  {label:<5} :{port}  {_tcp_check(host, port)}")
    print()


def cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_sources(args.sources)
    _print_connectivity(cfg.api.base)
    client = G2BClient(os.environ.get("G2B_SERVICE_KEY", ""), cfg.api)
    begin, end = _window(args.days)

    print(f"조회 기간: {begin:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M} (KST)\n")
    any_ok = False
    for source in cfg.enabled_sources():
        print(f"[{source.id}] {source.label}")
        for variant, outcome in client.probe(source, begin, end):
            if isinstance(outcome, ApiPage):
                mark = "OK  " if outcome.ok else "FAIL"
                detail = f"code={outcome.result_code} total={outcome.total_count} msg={outcome.result_msg}"
                if outcome.ok:
                    any_ok = True
                    if args.dump and outcome.items:
                        detail += "\n       응답 키: " + ", ".join(sorted(outcome.items[0]))
            else:
                mark, detail = "FAIL", outcome.replace("\n", " ")
            print(f"  {mark}  {variant.label}\n       {detail}")
        print()

    if not any_ok:
        print("정상 응답한 오퍼레이션이 하나도 없습니다. 인증키와 config/sources.yaml 을 확인하세요.")
        return 1
    return 0


# --- collect -----------------------------------------------------------------


@dataclass
class SourceFetch:
    """소스 하나의 수집 결과. '0건'과 '전부 실패'를 구분하기 위한 것.

    키워드 조회는 하나쯤 실패해도 나머지로 진행하는 게 맞지만, **전부** 실패한 것을
    빈 결과로 넘기면 서버에 닿지도 못한 실행이 '신규 0건 · 성공'으로 끝난다.
    실제로 그런 실행이 있었다(2026-09-07 스케줄). 그래서 시도/실패 수를 남긴다.
    """

    items: list[dict[str, Any]]
    attempted: int = 0
    failed: int = 0

    @property
    def all_failed(self) -> bool:
        return self.attempted > 0 and self.failed == self.attempted

    @property
    def partly_failed(self) -> bool:
        return 0 < self.failed < self.attempted


def _collect_raw(
    client: G2BClient, source: Source, keywords: KeywordConfig, begin, end, mode: str
) -> SourceFetch:
    """소스 하나에서 원시 아이템을 모은다(키워드별 호출 또는 전체 스캔)."""
    if mode == "full":
        items = list(client.fetch(source, begin, end))
        log.info("[%s] 전체 스캔 %s건", source.id, len(items))
        return SourceFetch(items=items, attempted=1)

    result = SourceFetch(items=[])
    for term in keywords.all_search_terms():
        result.attempted += 1
        try:
            items = list(client.fetch(source, begin, end, keyword=term))
        except G2BError as exc:
            result.failed += 1
            log.error("[%s] 키워드 '%s' 조회 실패: %s", source.id, term, exc)
            continue
        if items:
            log.info("[%s] '%s' → %s건", source.id, term, len(items))
        result.items.extend(items)
    return result


def cmd_collect(args: argparse.Namespace) -> int:
    sources_cfg = load_sources(args.sources)
    keywords = load_keywords(args.keywords)
    if args.min_score is not None:
        keywords = KeywordConfig(
            min_score=args.min_score,
            min_axes=keywords.min_axes,
            exclude_global=keywords.exclude_global,
            axes=keywords.axes,
        )

    begin, end = _window(args.days)
    log.info("조회 기간 %s ~ %s (KST), mode=%s", begin.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M"), args.mode)

    client = G2BClient(os.environ.get("G2B_SERVICE_KEY", ""), sources_cfg.api)

    records: dict[str, Record] = {}
    stats = {"fetched": 0, "parsed": 0, "matched": 0}
    failed_sources: list[str] = []
    # 부분 실패 집계. 요약에 찍고, 비중이 크면 종료코드에도 반영한다.
    partial: list[str] = []
    attempted_total = 0
    failed_total = 0

    for source in sources_cfg.enabled_sources():
        try:
            fetched = _collect_raw(client, source, keywords, begin, end, args.mode)
        except G2BError as exc:
            log.error("[%s] 수집 실패 — 이 소스는 건너뜁니다\n%s", source.id, exc)
            failed_sources.append(source.id)
            continue

        if fetched.all_failed:
            # 조회를 하나도 성공하지 못했다. 이걸 '0건'으로 넘기면 서버에 닿지 못한
            # 실행이 성공으로 끝난다. 실패로 기록해 종료코드에 반영한다.
            log.error(
                "[%s] 조회 %s건이 모두 실패했습니다 — 서버에 닿지 못했습니다",
                source.id,
                fetched.attempted,
            )
            failed_sources.append(source.id)
            continue
        attempted_total += fetched.attempted
        failed_total += fetched.failed
        if fetched.partly_failed:
            log.warning(
                "[%s] 조회 %s건 중 %s건 실패 — 결과가 일부 빠졌을 수 있습니다",
                source.id,
                fetched.attempted,
                fetched.failed,
            )
            partial.append(f"{source.id} {fetched.failed}/{fetched.attempted}")

        raw_items = fetched.items
        stats["fetched"] += len(raw_items)
        for item in raw_items:
            rec = to_record(item, source_id=source.id, kind=source.kind, label=source.label)
            if rec is None:
                continue
            stats["parsed"] += 1
            if rec.key in records:
                continue
            result = match((rec.title, rec.demand_org), keywords)
            if not result.matched:
                log.debug("제외 %s | %s | %s", rec.key, rec.title, result.reason)
                continue
            rec.axes = result.axes
            rec.score = result.score
            records[rec.key] = rec
            stats["matched"] += 1

    # --- 참가자격 판정 + 수주검토 점수 ---------------------------------
    company = load_company(args.company)
    rules = load_rules(args.rules)
    if not company.is_configured:
        log.warning(
            "config/company.yaml 이 아직 자리표시자입니다 — 참가자격 판정을 신뢰하지 마세요 "
            "(회사명/보유면허 미입력)"
        )

    enrichment = Enrichment()
    if records and not args.no_enrich:
        enrichment = fetch_enrichment(client, begin, end)

    for rec in records.values():
        rec.allowed_regions = enrichment.allowed_regions(rec.notice_key)
        rec.required_licenses = enrichment.required_licenses(rec.notice_key)
        q = evaluate(rec, company, rules)
        rec.verdict = q.verdict
        rec.restriction_codes = q.codes
        rec.restriction_reasons = q.reasons
        rec.opportunity_score, rec.score_breakdown = score_record(rec, company, rules)

    ordered = sorted(
        records.values(),
        key=lambda r: (-r.opportunity_score, -r.score, r.notice_dt or ""),
    )
    if args.min_opportunity is not None:
        ordered = [r for r in ordered if r.opportunity_score >= args.min_opportunity]
    if args.limit:
        ordered = ordered[: args.limit]

    by_verdict: dict[str, int] = {}
    for rec in ordered:
        by_verdict[rec.verdict] = by_verdict.get(rec.verdict, 0) + 1

    # 전체 조회 중 실패 비중. 절반을 넘으면 '수집됐다'고 보기 어렵다.
    badly_incomplete = (
        attempted_total > 0 and failed_total / attempted_total > INCOMPLETE_FETCH_RATIO
    )

    if failed_sources:
        print(f"\n❌ 수집 실패 소스: {', '.join(failed_sources)} — 아래 숫자는 나머지 소스만의 결과입니다")
    if partial:
        mark = "❌" if badly_incomplete else "⚠"
        print(f"\n{mark} 조회 일부 실패: {', '.join(partial)} "
              f"(전체 {failed_total}/{attempted_total}) — 그만큼 공고가 빠졌습니다")
    # 조회창을 요약에도 다시 찍는다. 실행 첫머리에도 찍지만, 로그를 뒤에서부터
    # 잘라 보는 경우(GitHub Actions 로그 조회는 반환량 상한이 있다) 거기까지
    # 못 거슬러 올라간다. 수집량이 평소보다 적을 때 «창이 좁았나, 공고가 적었나»
    # 를 가르는 게 이 한 줄이라, 끝에서도 읽히게 둔다.
    span_days = (end - begin).total_seconds() / 86400
    print(f"\n조회 기간: {begin:%m-%d %H:%M} ~ {end:%m-%d %H:%M} (KST, {span_days:.0f}일)")
    print(f"원시 {stats['fetched']}건 → 파싱 {stats['parsed']}건 → 키워드 매칭 {stats['matched']}건 → 적재대상 {len(ordered)}건")
    print("  판정: " + " / ".join(f"{k} {v}건" for k, v in by_verdict.items()) if by_verdict else "  판정: 없음")
    print(f"  영업 우선검토({rules.review_threshold}점 이상): "
          f"{sum(1 for r in ordered if r.opportunity_score >= rules.review_threshold)}건")
    incomplete = [
        label
        for label, ok in (("참가가능지역", enrichment.region_fetched),
                          ("면허제한", enrichment.license_fetched))
        if not ok
    ]
    if incomplete and records and not args.no_enrich:
        print(f"  ⚠ 보조정보 불완전({', '.join(incomplete)}) — 해당 제한 판정은 신뢰하지 마세요")
    print()
    for rec in ordered:
        price = f"{rec.price:,}원" if rec.price else "-"
        codes = ",".join(rec.restriction_codes) or "-"
        print(
            f"  {rec.opportunity_score:>3}점 [{rec.verdict}] {rec.business_type} | "
            f"{rec.title[:50]} | {rec.demand_org} | {price} | {','.join(rec.axes)} | {codes}"
        )

    if args.json_out:
        dump_json(args.json_out, ordered)

    if args.no_notion:
        log.info("--no-notion 지정 — Notion 적재를 건너뜁니다")
        return 1 if (failed_sources or badly_incomplete) else 0

    sink = NotionSink(
        token=os.environ.get("NOTION_TOKEN", ""),
        database_id=os.environ.get("NOTION_DATABASE_ID", ""),
        dry_run=args.dry_run,
    )
    created, skipped = sink.create_missing(ordered, lookback_days=args.dedup_days)
    print(f"Notion 적재: 신규 {created}건 / 중복 건너뜀 {skipped}건")

    if failed_sources:
        log.error("수집에 실패한 소스: %s", ", ".join(failed_sources))
        return 1
    if badly_incomplete:
        log.error(
            "조회 %s건 중 %s건 실패 — 절반 넘게 못 받았습니다. 그날 수집은 불완전합니다",
            attempted_total,
            failed_total,
        )
        return 1
    return 0


# --- 파서 --------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="g2b_watch", description="나라장터 입찰공고 키워드 모니터링")
    parser.add_argument("--sources", default=None, help="sources.yaml 경로")
    parser.add_argument("--keywords", default=None, help="keywords.yaml 경로")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="오퍼레이션 후보를 하나씩 호출해 살아있는 조합을 찾는다")
    p_probe.add_argument("--days", type=int, default=1)
    p_probe.add_argument("--dump", action="store_true", help="정상 응답의 필드 키 목록을 출력")
    p_probe.set_defaults(func=cmd_probe)

    p_days = sub.add_parser("lookback-days",
                            help="정기 수집이 쓸 조회 기간(일)을 출력한다(월요일은 주말 공백을 덮어 넓다)")
    p_days.set_defaults(func=cmd_lookback_days)

    p_collect = sub.add_parser("collect", help="수집 → 필터 → Notion 적재")
    p_collect.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS,
                           help="조회 기간(일). 실행 누락 대비 중첩 권장")
    p_collect.add_argument("--mode", choices=["keyword", "full"], default="keyword",
                           help="keyword: 검색어별 호출 / full: 기간 전체 스캔 후 로컬 필터")
    p_collect.add_argument("--dedup-days", type=int, default=14, help="중복 판정에 볼 Notion 최근 적재 기간")
    p_collect.add_argument("--min-score", type=int, default=None, help="keywords.yaml 의 min_score 를 덮어쓴다")
    p_collect.add_argument("--limit", type=int, default=None, help="적재 상한(수주검토 점수 높은 순)")
    p_collect.add_argument("--company", default=None, help="company.yaml 경로")
    p_collect.add_argument("--rules", default=None, help="rules.yaml 경로")
    p_collect.add_argument("--min-opportunity", type=int, default=None,
                           help="이 수주검토 점수 미만은 적재하지 않는다")
    p_collect.add_argument("--no-enrich", action="store_true",
                           help="참가가능지역·면허제한 보조 조회를 건너뛴다(호출 수 절약)")
    p_collect.add_argument("--dry-run", action="store_true", help="Notion 에 쓰지 않고 로그만")
    p_collect.add_argument("--no-notion", action="store_true", help="Notion 단계를 아예 건너뛴다")
    p_collect.add_argument("--json-out", default=None, help="결과를 JSON 파일로도 저장")
    p_collect.set_defaults(func=cmd_collect)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    loaded = load_dotenv()
    if loaded:
        log.info(".env 에서 %s 를 읽었습니다", ", ".join(loaded))
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001 - CLI 경계에서 한 번만 잡는다
        log.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
