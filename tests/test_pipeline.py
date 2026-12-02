"""네트워크 없이 파이프라인 전체(호출→파싱→정규화→매칭)를 검증한다."""
import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest
import requests

from g2b_watch.cli import (
    DEFAULT_LOOKBACK_DAYS,
    MONDAY_LOOKBACK_DAYS,
    lookback_days,
    schedule_slot,
)
from g2b_watch.config import DateParams, Source, Variant, load_keywords, load_sources
from g2b_watch.g2b_client import G2BClient, G2BError, normalize_service_key
from g2b_watch.enrich import Enrichment
from g2b_watch.matcher import match
from g2b_watch.normalize import KST, to_record

SOURCES = load_sources()
KEYWORDS = load_keywords()

# 테스트에서는 호출 간 대기를 없앤다 (ApiSettings 는 frozen 이라 replace 로 새로 만든다)
FAST_API = replace(SOURCES.api, sleep_between_calls_sec=0.0, backoff_sec=0.0)

WINDOW = (datetime(2026, 9, 1), datetime(2026, 9, 2))


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"HTTP {self.status_code}")


class FakeSession:
    """지정한 path 만 정상 응답하고 나머지는 오류 envelope 를 주는 가짜 세션."""

    def __init__(self, live_path, items, total=None):
        self.live_path = live_path
        self.items = items
        self.total = len(items) if total is None else total
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if not url.endswith(self.live_path):
            return FakeResponse(
                "<OpenAPI_ServiceResponse><cmmMsgHeader>"
                "<returnAuthMsg>NO_OPENAPI_SERVICE_ERROR</returnAuthMsg>"
                "<returnReasonCode>12</returnReasonCode>"
                "</cmmMsgHeader></OpenAPI_ServiceResponse>",
                200,
            )
        rows = int(params.get("numOfRows", 100))
        page = int(params.get("pageNo", 1))
        chunk = self.items[(page - 1) * rows : page * rows]
        return FakeResponse(
            json.dumps(
                {
                    "response": {
                        "header": {"resultCode": "00", "resultMsg": "정상"},
                        "body": {
                            "items": chunk,
                            "totalCount": self.total,
                            "pageNo": page,
                            "numOfRows": rows,
                        },
                    }
                },
                ensure_ascii=False,
            )
        )


def _source(source_id):
    return next(s for s in SOURCES.sources if s.id == source_id)


# --- 인증키 정규화 -------------------------------------------------------------


def test_encoding_key_is_decoded():
    """포털의 Encoding 키를 넣어도 이중 인코딩되지 않도록 디코딩된다."""
    assert normalize_service_key("abc%2Bdef%2Fghi%3D%3D") == "abc+def/ghi=="


def test_decoding_key_passes_through():
    assert normalize_service_key("abc+def/ghi==") == "abc+def/ghi=="
    assert normalize_service_key("  spaced+key==  ") == "spaced+key=="


def test_empty_key_is_rejected():
    with pytest.raises(G2BError):
        G2BClient("", FAST_API)


# --- 요청 조립 (문서 명세와 일치하는지) ----------------------------------------


def test_request_matches_documented_spec():
    source = _source("bid_thng")
    assert source.variants[0].path == "getBidPblancListInfoThngPPSSrch"

    session = FakeSession(source.variants[0].path, [])
    client = G2BClient("KEY%2B1", FAST_API, session=session)
    list(client.fetch(source, *WINDOW, keyword="BEMS"))

    url, params = session.calls[-1]
    assert url == f"{FAST_API.base}/getBidPblancListInfoThngPPSSrch"
    assert params["ServiceKey"] == "KEY+1"      # 대문자 S, 디코딩된 키
    assert params["type"] == "json"
    assert params["inqryDiv"] == "1"            # 1 = 공고게시일시
    assert params["inqryBgnDt"] == "202609010000"   # YYYYMMDDHHMM
    assert params["inqryEndDt"] == "202609020000"
    assert params["bidNtceNm"] == "BEMS"        # 공고명 부분일치
    assert "serviceKey" not in params


def test_servc_source_uses_servc_operation():
    assert _source("bid_servc").variants[0].path == "getBidPblancListInfoServcPPSSrch"


def test_prestd_source_is_disabled_until_spec_arrives():
    """사전규격은 별도 서비스라 명세를 받기 전까지 비활성이어야 한다."""
    assert not _source("prestd").enabled
    assert [s.id for s in SOURCES.enabled_sources()] == ["bid_thng", "bid_servc"]


# --- variant 탐색 --------------------------------------------------------------


def _multi_variant_source():
    """후보가 여러 개인 상황을 재현하기 위한 합성 소스."""
    dp = DateParams(begin="inqryBgnDt", end="inqryEndDt", fmt="%Y%m%d%H%M")
    return Source(
        id="synthetic",
        label="용역",
        kind="bid",
        enabled=True,
        keyword_param="bidNtceNm",
        fixed_params={"inqryDiv": "1"},
        variants=(
            Variant(path="deadOne", date_params=dp),
            Variant(path="deadTwo", date_params=dp),
            Variant(path="getBidPblancListInfoServcPPSSrch", date_params=dp),
        ),
    )


def test_resolve_skips_dead_variants_and_picks_live_one():
    source = _multi_variant_source()
    live = source.variants[2].path
    session = FakeSession(live, [{"bidNtceNo": "1", "bidNtceOrd": "000", "bidNtceNm": "x"}])
    client = G2BClient("KEY", FAST_API, session=session)

    assert client.resolve(source, *WINDOW).path == live
    # 두 번째 호출은 캐시를 써서 추가 probe 를 하지 않는다
    before = len(session.calls)
    client.resolve(source, *WINDOW)
    assert len(session.calls) == before


def test_resolve_raises_when_every_variant_fails():
    source = _source("bid_thng")
    session = FakeSession("정상경로없음", [])
    client = G2BClient("KEY", FAST_API, session=session)
    with pytest.raises(G2BError) as err:
        client.resolve(source, *WINDOW)
    assert "사용 가능한 오퍼레이션을 찾지 못했습니다" in str(err.value)


def test_fetch_paginates_until_total_count():
    source = _source("bid_servc")
    items = [
        {"bidNtceNo": str(i), "bidNtceOrd": "000", "bidNtceNm": f"공고{i}"} for i in range(250)
    ]
    session = FakeSession(source.variants[0].path, items)
    client = G2BClient("KEY", FAST_API, session=session)
    assert len(list(client.fetch(source, *WINDOW))) == 250


def test_source_can_override_the_page_ceiling():
    """보조 조회처럼 결과가 많은 소스는 자체 상한을 쓸 수 있어야 한다."""
    source = _source("bid_servc")
    items = [
        {"bidNtceNo": str(i), "bidNtceOrd": "000", "bidNtceNm": f"공고{i}"} for i in range(1500)
    ]
    api = replace(FAST_API, max_pages=3)  # 기본 상한이면 300건에서 잘린다

    session = FakeSession(source.variants[0].path, items)
    capped = G2BClient("KEY", api, session=session)
    assert len(list(capped.fetch(source, *WINDOW))) == 300
    assert source.id in capped.truncated

    session = FakeSession(source.variants[0].path, items)
    lifted = G2BClient("KEY", api, session=session)
    assert len(list(lifted.fetch(replace(source, max_pages=20), *WINDOW))) == 1500
    assert lifted.truncated == set()


# --- 보조 조회(참가가능지역·면허제한) -------------------------------------------


def _aux_client(items, *, max_pages):
    """보조 오퍼레이션 두 개 중 지역 쪽만 살아 있는 클라이언트."""
    from g2b_watch.enrich import REGION_SOURCE

    session = FakeSession(REGION_SOURCE.variants[0].path, items)
    api = replace(FAST_API, aux_max_pages=max_pages)
    return G2BClient("KEY", api, session=session)


def test_enrichment_joins_region_rows_by_notice_key():
    from g2b_watch.enrich import fetch_enrichment

    items = [
        {"bidNtceNo": "A1", "bidNtceOrd": "000", "prtcptPsblRgnNm": "부산광역시"},
        {"bidNtceNo": "A1", "bidNtceOrd": "000", "prtcptPsblRgnNm": "울산광역시"},
    ]
    client = _aux_client(items, max_pages=100)
    enr = fetch_enrichment(client, *WINDOW, want_licenses=False)

    assert enr.allowed_regions(("A1", "000")) == ("부산광역시", "울산광역시")
    assert enr.region_fetched is True


def test_truncated_aux_sweep_is_not_reported_as_complete():
    """상한에 걸려 잘린 조회표를 '제한 없음'으로 읽으면 판정이 틀린다."""
    from g2b_watch.enrich import fetch_enrichment

    items = [
        {"bidNtceNo": str(i), "bidNtceOrd": "000", "prtcptPsblRgnNm": "부산광역시"}
        for i in range(500)
    ]
    client = _aux_client(items, max_pages=2)  # 100건씩 2페이지 = 200건에서 잘린다
    enr = fetch_enrichment(client, *WINDOW, want_licenses=False)

    assert len(enr.regions) == 200
    assert enr.region_fetched is False, "잘린 결과를 완전한 것으로 표시하면 안 된다"


# --- end-to-end ----------------------------------------------------------------


def test_end_to_end_filtering_with_documented_payload():
    """문서의 실제 응답 필드명을 그대로 쓴 페이로드에서 관련 공고만 남는지."""
    source = _source("bid_servc")
    items = [
        {
            "bidNtceNo": "R25BK00934017",
            "bidNtceOrd": "000",
            "bidNtceNm": "본관 BEMS 구축 용역",
            "ntceKindNm": "등록공고",
            "dminsttNm": "한국생산기술연구원",
            "ntceInsttNm": "조달청",
            "cntrctCnclsMthdNm": "협상에의한계약",
            "bidNtceDt": "2025-07-01 07:54:07",
            "bidClseDt": "2025-07-14 10:00:00",
            "opengDt": "2025-07-14 11:00:00",
            "presmptPrce": "450000000",
            "refNo": "P81202500407",
            "bidNtceDtlUrl": "https://www.g2b.go.kr/link/PNPE027_01/single/?bidPbancNo=R25BK00934017",
            # 개인정보 필드는 응답에 있어도 레코드로 옮기지 않아야 한다
            "ntceInsttOfclNm": "홍길동",
            "ntceInsttOfclTelNo": "051-000-0000",
            "ntceInsttOfclEmailAdrs": "someone@example.org",
        },
        {"bidNtceNo": "A2", "bidNtceOrd": "000", "bidNtceNm": "구내식당 급식 위탁운영"},
        {"bidNtceNo": "A3", "bidNtceOrd": "000", "bidNtceNm": "AI 기반 통합관제 플랫폼"},
        {"bidNtceNo": "A4", "bidNtceOrd": "000", "bidNtceNm": "홍보용 기념품 제작"},
    ]
    session = FakeSession(source.variants[0].path, items)
    client = G2BClient("KEY", FAST_API, session=session)

    kept = []
    for raw in client.fetch(source, *WINDOW):
        rec = to_record(raw, source_id=source.id, kind=source.kind, label=source.label)
        assert rec is not None
        result = match((rec.title, rec.demand_org), KEYWORDS)
        if result.matched:
            rec.axes, rec.score = result.axes, result.score
            kept.append(rec)

    assert [r.key for r in kept] == ["R25BK00934017-000", "A3-000"]

    bems = kept[0]
    assert bems.price == 450000000
    assert bems.demand_org == "한국생산기술연구원"
    assert bems.contract_method == "협상에의한계약"
    assert bems.close_dt.startswith("2025-07-14T10:00:00")
    assert bems.opening_dt.startswith("2025-07-14T11:00:00")
    assert bems.ref_no == "P81202500407"
    assert "BEMS" in bems.axes

    # 개인정보가 레코드 어느 필드에도 실리지 않았는지
    leaked = {k: v for k, v in vars(bems).items() if k != "raw"}
    assert "홍길동" not in json.dumps(leaked, ensure_ascii=False, default=str)
    assert "someone@example.org" not in json.dumps(leaked, ensure_ascii=False, default=str)

    assert set(kept[1].axes) >= {"AI", "통합관제"}


# --- 스킴 폴백 (조달청 서비스는 명세상 SSL 미지원) -----------------------------


class SchemeSession:
    """https 는 연결 타임아웃, http 만 응답하는 세션 — 실제 관측된 상황."""

    def __init__(self, dead_scheme="https"):
        self.dead_scheme = dead_scheme
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        if url.startswith(f"{self.dead_scheme}://"):
            raise requests.ConnectionError("connect timeout")
        return FakeResponse(
            json.dumps(
                {
                    "response": {
                        "header": {"resultCode": "00"},
                        "body": {"items": [{"bidNtceNo": "1", "bidNtceOrd": "000",
                                            "bidNtceNm": "BEMS 구축"}], "totalCount": 1},
                    }
                },
                ensure_ascii=False,
            )
        )


def test_base_url_is_http_because_service_has_no_ssl():
    """명세서 '전송 레벨 암호화: 없음' + 운영 URL 이 http 다."""
    assert SOURCES.api.base.startswith("http://")
    assert SOURCES.api.scheme_fallback is True


def test_https_connect_failure_falls_back_to_http():
    source = _source("bid_thng")
    session = SchemeSession(dead_scheme="https")
    api = replace(FAST_API, base=FAST_API.base.replace("http://", "https://"), retries=2)
    client = G2BClient("KEY", api, session=session)

    got = list(client.fetch(source, *WINDOW))
    assert len(got) == 1
    assert [u.split("://")[0] for u in session.calls][:2] == ["https", "http"]


def test_dead_scheme_is_not_retried_within_a_run():
    """한 번 연결 실패한 스킴은 같은 실행에서 다시 시도하지 않는다."""
    source = _source("bid_thng")
    session = SchemeSession(dead_scheme="https")
    api = replace(FAST_API, base=FAST_API.base.replace("http://", "https://"), retries=2)
    client = G2BClient("KEY", api, session=session)

    list(client.fetch(source, *WINDOW))
    list(client.fetch(source, *WINDOW))
    assert client._dead_schemes == {"https"}
    assert sum(1 for u in session.calls if u.startswith("https://")) == 1


def test_all_schemes_dead_fails_fast_without_further_attempts():
    """모든 스킴이 연결 불가면 재시도를 반복하지 않고 즉시 포기한다."""
    source = _source("bid_thng")

    class AllDead:
        def __init__(self):
            self.calls = 0

        def get(self, url, params=None, timeout=None):
            self.calls += 1
            raise requests.ConnectionError("connect timeout")

    session = AllDead()
    api = replace(FAST_API, retries=3)
    client = G2BClient("KEY", api, session=session)

    with pytest.raises(G2BError) as err:
        list(client.fetch(source, *WINDOW))

    # http, https 각 1회씩만 시도하고 끝나야 한다 (재시도 3회 × 2스킴 = 6회가 아니라)
    assert session.calls == 2
    assert "사용 가능한 스킴이 없습니다" in str(err.value)


# --- 결과 JSON 저장 -------------------------------------------------------------


def _sample_record():
    return to_record(
        {"bidNtceNo": "A1", "bidNtceOrd": "000", "bidNtceNm": "본관 BEMS 구축 용역"},
        source_id="bid_servc",
        kind="bid",
        label="용역",
    )


def test_json_out_creates_missing_directories(tmp_path):
    """워크플로가 넘기는 out/result.json 처럼 없는 디렉터리도 만들어야 한다."""
    from g2b_watch.cli import dump_json

    target = tmp_path / "out" / "result.json"
    assert dump_json(target, [_sample_record()]) is True

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved[0]["title"] == "본관 BEMS 구축 용역"
    assert "raw" not in saved[0]


def test_json_out_failure_does_not_abort_the_run(tmp_path):
    """진단 파일을 못 써도 수집 결과 적재까지 막아서는 안 된다."""
    from g2b_watch.cli import dump_json

    blocker = tmp_path / "out"
    blocker.write_text("디렉터리 자리를 파일이 차지하고 있다", encoding="utf-8")

    assert dump_json(blocker / "result.json", [_sample_record()]) is False


# --- 전부 실패한 수집을 성공으로 넘기지 않는다 ---------------------------------


def _dead_client():
    """모든 요청이 오류 envelope 를 주는 클라이언트(서버에 닿지 못하는 상황)."""
    session = FakeSession("존재하지않는오퍼레이션", [])
    return G2BClient("KEY", replace(FAST_API, retries=1), session=session)


def test_all_keyword_queries_failing_is_not_an_empty_result():
    """조회가 전부 실패한 실행이 '신규 0건 · 성공'으로 끝나면 안 된다.

    2026-09-07 스케줄 실행에서 실제로 그렇게 끝났다. 모든 키워드가
    '사용 가능한 스킴이 없습니다' 로 실패했는데 종료코드는 0 이었다.
    """
    from g2b_watch.cli import _collect_raw

    source = _source("bid_servc")
    fetched = _collect_raw(_dead_client(), source, KEYWORDS, *WINDOW, "keyword")

    assert fetched.items == []
    assert fetched.attempted > 0
    assert fetched.failed == fetched.attempted
    assert fetched.all_failed is True
    assert fetched.partly_failed is False


def test_successful_fetch_is_not_flagged_as_failed():
    from g2b_watch.cli import _collect_raw

    source = _source("bid_servc")
    items = [{"bidNtceNo": "A1", "bidNtceOrd": "000", "bidNtceNm": "본관 BEMS 구축 용역"}]
    session = FakeSession(source.variants[0].path, items)
    client = G2BClient("KEY", FAST_API, session=session)

    fetched = _collect_raw(client, source, KEYWORDS, *WINDOW, "keyword")

    assert fetched.all_failed is False
    assert fetched.partly_failed is False
    assert fetched.items, "키워드 검색이 성공했으면 결과가 있어야 한다"


# --- 정기 수집 조회창이 달력에 구멍을 남기지 않는지 -----------------------------
#
# 실제로 있었던 문제: 스케줄은 월~금(KST)만 도는데 조회창은 늘 2일이라
# 금요일 아침 이후 게시된 공고가 어느 실행에도 잡히지 않았다. 워크플로의 cron 을
# 직접 읽어 검증하므로, 스케줄이나 조회 기간 중 하나만 바뀌어도 여기서 걸린다.

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/collect.yml"

# GitHub 스케줄은 정시에 발화하지 않는다. 이 저장소에서 실측된 지연은 **31~739분**이다
# (cron 23:00 UTC 기준, 가장 늦었던 날은 2026-12-01 의 11:19 UTC = 20:19 KST). 110분 →
# 300분 → 420분 → 600분으로 올려 왔고 그때마다 더 늦게 발화하는 날이 나왔으므로, 실측
# 최댓값을 상한으로 믿지 않는다. 그래서 **흡수 가능한 지연의 이론적 최댓값**을 넣고
# 검증한다 — 하루에서 1분 빠지는 1,439분이다. 지연이 정확히 24시간이 되면 그 실행은
# 다음 날 정시 실행과 구별되지 않아(슬롯이 다음 날로 넘어간다) 어떤 창 설계로도 못
# 덮는다. 그 아래 지연은 전부 흡수된다.
#
# 이 값을 600 → 1,440 으로 올리자 테스트가 실제 구멍을 잡아냈다: `lookback_days` 가
# 조회 기간을 «실행 시각»의 요일로 정하고 있어서, 월요일 발화가 자정을 넘기면 창이
# 4일 → 2일로 줄고 금요일 업무시간 공고가 빠졌다. 슬롯 기준으로 고쳤다
# (`schedule_slot`), 그래서 이제 하루 안의 어떤 지연도 흡수된다.
MAX_SCHEDULE_DELAY = timedelta(minutes=1439)


def _cron_firings(weeks: int = 3) -> list[datetime]:
    """collect.yml 의 cron 표현식대로 UTC 발화 시각을 만든다."""
    import yaml

    spec = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 은 따옴표 없는 on 을 불리언 True 로 읽는다.
    triggers = spec.get("on", spec.get(True))
    crons = [entry["cron"] for entry in triggers["schedule"]]
    assert len(crons) == 1, f"cron 이 여럿이면 이 테스트를 고쳐야 한다: {crons}"
    minute, hour, dom, month, dow = crons[0].split()
    assert dom == "*" and month == "*", f"날짜 지정 cron 은 지원하지 않는다: {crons[0]}"

    wanted = set()
    for part in dow.split(","):
        if "-" in part:
            lo, hi = (int(x) for x in part.split("-"))
            wanted.update(range(lo, hi + 1))
        else:
            wanted.add(int(part))
    # cron 의 요일은 0=일요일, datetime.weekday() 는 0=월요일
    wanted_py = {(d - 1) % 7 for d in wanted}

    start = datetime(2026, 1, 4, tzinfo=timezone.utc)  # 일요일
    return [
        moment
        for offset in range(weeks * 7)
        for moment in [
            (start + timedelta(days=offset)).replace(hour=int(hour), minute=int(minute))
        ]
        if moment.weekday() in wanted_py
    ]


def test_monday_looks_back_further_than_the_other_weekdays():
    monday = datetime(2026, 9, 14, 8, 0, tzinfo=KST)
    assert monday.weekday() == 0
    assert lookback_days(monday) == MONDAY_LOOKBACK_DAYS
    for offset in range(1, 7):
        other = monday + timedelta(days=offset)
        assert lookback_days(other) == DEFAULT_LOOKBACK_DAYS, other.strftime("%a")


def test_monday_run_that_slips_past_midnight_still_looks_back_four_days():
    """월요일 발화가 자정을 넘겨도 조회창은 4일이어야 한다.

    실행 시각의 요일로 창을 정하면 화요일 00:40 KST 에 돈 월요일 실행이 «화요일»로
    읽혀 창이 2일로 줄고, 금요일 업무시간 공고가 어느 실행에도 잡히지 않는다.
    실측 지연이 739분까지 올라왔으므로(자정까지 221분 남음) 가정이 아니다.
    """
    monday_slot = datetime(2026, 9, 14, 8, 0, tzinfo=KST)
    assert monday_slot.weekday() == 0

    for delay in (timedelta(0), timedelta(minutes=739), timedelta(hours=16, minutes=40)):
        fired = monday_slot + delay
        assert schedule_slot(fired) == monday_slot, fired.strftime("%a %H:%M")
        assert lookback_days(fired) == MONDAY_LOOKBACK_DAYS, fired.strftime("%a %H:%M")

    # 다음 슬롯(화요일 08:00)에 들어서면 다시 2일이다.
    next_slot = monday_slot + timedelta(days=1)
    assert schedule_slot(next_slot) == next_slot
    assert lookback_days(next_slot) == DEFAULT_LOOKBACK_DAYS


def test_scheduled_windows_cover_every_hour_including_friday():
    """연속한 두 실행의 조회창이 반드시 겹쳐야 한다 — 최악의 지연 조합에서도."""
    firings = _cron_firings()
    assert firings, "cron 을 못 읽었다"

    previous = None
    for firing in firings:
        # 최악의 조합: 직전 실행은 지연 없이(창이 가장 일찍 끝남), 이번 실행은
        # 최대로 늦게 발화(창이 가장 늦게 시작함).
        latest = (firing + MAX_SCHEDULE_DELAY).astimezone(KST)
        begin = latest - timedelta(days=lookback_days(latest))
        if previous is not None:
            earliest_previous_end = previous.astimezone(KST)
            assert begin <= earliest_previous_end, (
                f"{latest:%a %m-%d %H:%M} 실행의 조회창이 {begin:%a %m-%d %H:%M} 부터라 "
                f"직전 실행이 끝난 {earliest_previous_end:%a %m-%d %H:%M} 이후에 게시된 "
                "공고가 어느 실행에도 잡히지 않는다"
            )
        previous = firing


def test_a_flat_two_day_window_would_miss_friday():
    """구멍을 실제로 잡아내는 테스트인지 확인한다(고정 2일이면 실패해야 한다)."""
    firings = _cron_firings(weeks=2)
    uncovered = []
    previous = None
    for firing in firings:
        latest = (firing + MAX_SCHEDULE_DELAY).astimezone(KST)
        begin = latest - timedelta(days=DEFAULT_LOOKBACK_DAYS)
        if previous is not None:
            previous_end = previous.astimezone(KST)
            if begin > previous_end:
                uncovered.append(previous_end)  # 이 시점부터 다음 창까지가 빈다
        previous = firing
    assert uncovered, "조회 기간을 고정하면 금요일 구멍이 생겨야 정상이다"
    # 빠지는 구간은 늘 금요일 아침 실행이 끝난 직후부터 시작한다
    assert all(start.weekday() == 4 for start in uncovered), [
        s.strftime("%a %H:%M") for s in uncovered
    ]


def test_window_span_matches_the_requested_days():
    """실행 요약이 찍는 «N일» 이 실제 조회창 길이와 어긋나지 않아야 한다.

    수집량이 평소보다 적을 때 창이 좁았는지 공고가 적었는지를 이 숫자로 가른다.
    """
    from g2b_watch.cli import _window

    for days in (DEFAULT_LOOKBACK_DAYS, MONDAY_LOOKBACK_DAYS):
        begin, end = _window(days)
        span = (end - begin).total_seconds() / 86400
        assert f"{span:.0f}" == str(days), (begin, end, days)


# --- 조회가 '일부' 실패한 수집도 조용히 넘어가지 않는다 -------------------------
#
# 2026-10-06 재실행이 60초 만에 끝나고 아티팩트가 3,916B(평일 정상 8~18KB)였는데
# 초록으로 끝났다. 전부 실패면 종료코드 1 이 뜨므로 '일부 실패' 였던 것으로 보이는데,
# 그때 코드는 WARNING 한 줄만 남겼다. 그 줄은 GitHub Actions 로그가 뒤에서부터
# 잘려 읽히지 않는 경우가 많아, 사실상 아무 신호도 없는 셈이었다.


def test_half_or_fewer_failures_stay_a_warning():
    """키워드 한둘이 흔들리는 건 흔한 일이라 그 자체로 실패 처리하지 않는다."""
    from g2b_watch.cli import INCOMPLETE_FETCH_RATIO

    # 절반 '이하' 는 경고에 머문다 — 임계값은 초과(>) 비교여야 한다.
    assert not (0.5 > INCOMPLETE_FETCH_RATIO)
    assert 0.6 > INCOMPLETE_FETCH_RATIO


def test_mostly_failed_fetch_counts_as_incomplete():
    """절반 넘게 못 받았으면 '수집됐다' 고 볼 수 없다."""
    from g2b_watch.cli import INCOMPLETE_FETCH_RATIO, SourceFetch

    mostly_failed = SourceFetch(items=[{"bidNtceNo": "A1"}], attempted=25, failed=24)
    assert mostly_failed.partly_failed, "전부 실패가 아니라 일부 실패로 잡혀야 한다"
    assert not mostly_failed.all_failed
    ratio = mostly_failed.failed / mostly_failed.attempted
    assert ratio > INCOMPLETE_FETCH_RATIO, (
        f"{mostly_failed.failed}/{mostly_failed.attempted} 는 불완전으로 봐야 한다"
    )


def test_a_couple_of_flaky_keywords_do_not_fail_the_run():
    """25건 중 2건 실패처럼 흔한 흔들림은 초록을 유지해야 한다."""
    from g2b_watch.cli import INCOMPLETE_FETCH_RATIO, SourceFetch

    flaky = SourceFetch(items=[{"bidNtceNo": "A1"}], attempted=25, failed=2)
    assert flaky.partly_failed
    assert not (flaky.failed / flaky.attempted > INCOMPLETE_FETCH_RATIO)


def test_mostly_failed_run_exits_nonzero(monkeypatch, capsys, tmp_path):
    """절반 넘게 실패한 수집은 종료코드 1 로 끝나고 요약에도 찍혀야 한다.

    경고 로그만으로는 부족하다 — GitHub Actions 로그는 뒤에서부터 잘려
    그 줄까지 닿지 않는 경우가 많다. CI 색과 요약은 항상 읽힌다.
    """
    import g2b_watch.cli as cli

    def fake_collect_raw(client, source, kw, begin, end, mode):
        # 25건 중 24건 실패 — 한 건만 건졌다.
        return cli.SourceFetch(
            items=[{
                "bidNtceNo": f"X{source.id}",
                "bidNtceOrd": "000",
                "bidNtceNm": "본관 BEMS 구축 용역",
            }],
            attempted=25,
            failed=24,
        )

    monkeypatch.setattr(cli, "_collect_raw", fake_collect_raw)
    monkeypatch.setattr(cli, "fetch_enrichment", lambda *a, **k: Enrichment())
    monkeypatch.setenv("G2B_SERVICE_KEY", "KEY")

    args = cli.build_parser().parse_args(
        ["collect", "--no-notion", "--json-out", str(tmp_path / "r.json")]
    )
    code = args.func(args)

    out = capsys.readouterr().out
    assert code == 1, f"불완전한 수집인데 종료코드가 {code} 다"
    assert "조회 일부 실패" in out, out
    assert "48/50" in out, out  # 두 소스 × 24/25


def test_flaky_run_still_exits_zero(monkeypatch, capsys, tmp_path):
    """키워드 몇 건만 흔들린 실행은 초록을 유지해야 한다(과잉 경보 방지)."""
    import g2b_watch.cli as cli

    def fake_collect_raw(client, source, kw, begin, end, mode):
        return cli.SourceFetch(
            items=[{
                "bidNtceNo": f"X{source.id}",
                "bidNtceOrd": "000",
                "bidNtceNm": "본관 BEMS 구축 용역",
            }],
            attempted=25,
            failed=2,
        )

    monkeypatch.setattr(cli, "_collect_raw", fake_collect_raw)
    monkeypatch.setattr(cli, "fetch_enrichment", lambda *a, **k: Enrichment())
    monkeypatch.setenv("G2B_SERVICE_KEY", "KEY")

    args = cli.build_parser().parse_args(
        ["collect", "--no-notion", "--json-out", str(tmp_path / "r.json")]
    )
    code = args.func(args)

    out = capsys.readouterr().out
    assert code == 0, f"흔한 흔들림인데 종료코드가 {code} 다"
    assert "⚠ 조회 일부 실패" in out, out
