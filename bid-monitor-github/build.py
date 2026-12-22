"""
나라장터 API → docs/index.html 생성 (GitHub Actions 가 매일 실행)
- 이전 index.html 에 담긴 공고를 읽어와서, 최근 며칠치만 새로 받아 합친다 (증분 수집)
- 수집이 0건이면 빈 페이지를 올리지 않고 실패 처리 (이전 페이지 유지)
"""
import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def now_kst() -> datetime:
    return datetime.now(KST).replace(tzinfo=None)
from pathlib import Path

from bidmon.config import load_config, ROOT
from bidmon.filters import tag_institutions, categorize
from bidmon.collectors import G2BCollector, G2BPrespecCollector, LHCollector, LHBoardCollector, SeoulCleanupCollector, BusanDynamiceCollector, SHBoardCollector, GHBoardCollector

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("build")

DOCS = ROOT / "docs"
INDEX = DOCS / "index.html"
SEEN = DOCS / "seen.json"
DATAF = DOCS / "data.json"
DETAILF = DOCS / "detail.json"      # 첨부·공고문 추출 등 상세 창에서만 쓰는 무거운 칸 — 목록 로딩과 분리
DETAIL_KEYS = ("files", "info", "info_diag", "info_tried")
STATIC = ROOT / "bidmon" / "static"      # sw.js, manifest, 아이콘 → docs/ 로 복사
KEEP = ["key", "notice_no", "title", "institution", "demand_institution", "notice_date", "close_date",
        "estimated_price", "budget", "award_method", "notice_kind", "url", "tags", "category", "prespec_no", "service_div",
        "files", "info", "info_tried", "info_diag"]


from bidmon import secure

META = DOCS / "meta.json"
ACCESS_FILE = ROOT / "bidmon" / "access.json"      # 관리자가 화면에서 등록한 부서 (RSA 공개키로 봉인된 부서키)


def dept_keys():
    """잠금에 쓸 부서 키 모음: .env ACCESS_PASSWORDS + 화면에서 등록한 bidmon/access.json"""
    priv = secure.private_key_from_env()
    d = secure.depts_from_passwords(secure.passwords_from_env())
    d.update(secure.depts_from_access_file(ACCESS_FILE, priv))
    return d, priv


PREV_ACCESS: dict = {}


def _merge_detail(prev: dict) -> None:
    """detail.json(첨부·공고문 추출 칸)을 이전 행에 되붙임 — 분리 저장된 뒤에도 재수집 때 잃지 않도록"""
    if not DETAILF.exists():
        return
    try:
        obj = json.loads(DETAILF.read_text(encoding="utf-8"))
        if secure.is_encrypted(obj):
            depts, _ = dept_keys()
            data_obj = json.loads(DATAF.read_text(encoding="utf-8"))
            obj = secure.decrypt({**obj, "access": data_obj.get("access")}, None, {}, depts) if depts else {}
        for k, d in (obj.get("detail") or {}).items():
            if k in prev:
                for f, v in d.items():
                    prev[k].setdefault(f, v)
    except Exception as e:
        log.warning("detail.json 읽기 실패(첨부·추출 정보는 다시 수집됨): %s", e)


def load_previous() -> dict[str, dict]:
    """이전 data.json (없으면 옛 index.html 안의 DATA) 을 key→row 로 복원. 잠긴(암호화) 파일이면 ACCESS_PASSWORDS 로 품"""
    if DATAF.exists():
        try:
            obj = json.loads(DATAF.read_text(encoding="utf-8"))
            if secure.is_encrypted(obj):
                PREV_ACCESS.update(obj.get("access") or {})
                try:                                           # meta.json 쪽이 더 최신일 수 있음 (관리자 화면의 즉시 적용)
                    PREV_ACCESS.update((json.loads(META.read_text(encoding="utf-8")) if META.exists() else {}).get("access") or {})
                except Exception:
                    pass
                depts, _ = dept_keys()
                if not depts:
                    log.error("이전 data.json 이 잠겨 있는데 부서 키(.env ACCESS_PASSWORDS / ACCESS_PRIVATE_KEY)가 없어 풀 수 없습니다 → 전체 재수집으로 진행")
                    obj = []
                else:
                    obj = secure.decrypt(obj, None, {}, depts)
            rows = obj if isinstance(obj, list) else obj.get("data", [])
            if rows:
                prev = {r["key"]: r for r in rows if r.get("key")}
                _merge_detail(prev)
                return prev
        except (json.JSONDecodeError, RuntimeError) as e:
            log.error("이전 data.json 읽기 실패: %s", e)
    if not INDEX.exists():
        return {}
    m = re.search(r"const DATA=(\[.*?\]);\n", INDEX.read_text(encoding="utf-8"), re.S)
    if not m:
        return {}
    try:
        rows = json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}
    return {r["key"]: r for r in rows if r.get("key")}



INFO_VER = 3          # 공고문 추출 규칙 버전 — 올리면 최근 공고의 info 를 다시 추출


def enrich_info(prev: dict, cfg: dict, today: str) -> None:
    """관심 키워드에 맞는 최근 공고의 첨부 공고문을 내려받아 상세(요약·세부일정·심사위원·대지·연면적)를 추출 → row["info"]
    매 수집마다 최대 BIDMON_INFO_MAX(기본 25)건만 처리해 시간이 늘지 않게 함. 실패한 공고는 info_tried 에 날짜를 적어 3일 뒤 재시도"""
    from bidmon.attach import info_with_diag
    from bidmon.filters import apply_keyword_filter
    from bidmon.models import Notice
    import requests
    limit = int(os.getenv("BIDMON_INFO_MAX", "25") or 25)
    inc, exc = cfg["filters"].get("include_keywords") or [], cfg["filters"].get("exclude_keywords") or []
    recent = (now_kst() - timedelta(days=12)).strftime("%Y-%m-%d")
    retry = (now_kst() - timedelta(days=3)).strftime("%Y-%m-%d")
    todo = []
    for r in prev.values():
        if not r.get("files") or (r.get("first_seen") or "") < recent:
            continue
        if r.get("info"):
            try:                      # 추출 규칙이 바뀐 뒤(INFO_VER) 만든 것이 아니면 다시 추출
                if json.loads(r["info"]).get("v") == INFO_VER:
                    continue
            except Exception:
                pass
            r["info_tried"] = ""
        if (r.get("info_tried") or "") > retry:
            continue
        n = Notice(source="x", notice_no="x", title=r.get("title") or "")
        apply_keyword_filter(n, inc, exc)
        if n.matched:
            todo.append(r)
    todo.sort(key=lambda r: r.get("notice_date") or "", reverse=True)
    if not todo:
        return
    sess = requests.Session()
    sess.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) bidmon/1.0"
    done = 0
    for r in todo[:limit]:
        try:
            files = json.loads(r["files"])
            info, diag = info_with_diag(sess, files)
        except Exception as e:
            log.debug("info 추출 실패 %s: %s", r.get("key"), e)
            info, diag = {}, [f"오류({type(e).__name__})"]
        r["info_tried"] = today
        r["info_diag"] = " · ".join(diag)[:400]
        if info:
            info["v"] = INFO_VER
            if not r.get("close_date") and info.get("deadline"):
                r["close_date"] = info["deadline"]
            info.pop("deadline", None)
            r["info"] = json.dumps(info, ensure_ascii=False)
            done += 1
    log.info("공고문 상세 추출: 대상 %d건 중 %d건 처리, %d건 성공", len(todo), min(len(todo), limit), done)


def main():
    cfg = load_config()
    keep_days = int(cfg.get("lookback_days", 30))
    prev = load_previous()
    days = int(cfg.get("incremental_days", 3)) if prev else keep_days
    if os.getenv("BIDMON_DAYS"):          # full_refresh.bat 등에서 일시적으로 수집 범위를 넓힐 때
        days = int(os.getenv("BIDMON_DAYS"))
    log.info("이전 공고 %d건, 이번 수집 범위 최근 %d일", len(prev), days)
    # 상세(첨부 공고문) 조회를 생략할 공고: 이미 마감일을 알거나, 처음 본 지 10일이 지나 더 찾아도 없을 공고
    _retry_from = (now_kst() - timedelta(days=10)).strftime("%Y-%m-%d")
    known = {k for k, v in prev.items() if v.get("close_date") or (v.get("first_seen") or "") < _retry_from}

    collectors = [G2BCollector(cfg["g2b"])]
    if (cfg.get("g2b_prespec") or {}).get("enabled"):
        collectors.append(G2BPrespecCollector({**cfg["g2b"], **cfg["g2b_prespec"]}))
    lh_cfg = cfg.get("lh") or {}
    if lh_cfg.get("enabled", True):          # config.yaml 에 lh 항목이 없어도 기본 켜짐
        lh = LHCollector(lh_cfg)
        lh.known = known                     # 이미 페이지에 있는 공고는 상세 조회 생략
        collectors.append(lh)
    lb_cfg = cfg.get("lh_board") or {}
    if lb_cfg.get("enabled", True):          # LH 홈페이지 공모·공고 게시판 (설계공모 등)
        lb = LHBoardCollector(lb_cfg)
        lb.known = known
        collectors.append(lb)
    sc_cfg = cfg.get("seoul_cleanup") or {}
    if sc_cfg.get("enabled", True):          # 서울 정비사업 정보몽땅 조합입찰공고
        sc = SeoulCleanupCollector(sc_cfg)
        sc.known = known
        collectors.append(sc)
    bd_cfg = cfg.get("busan_dynamice") or {}
    if bd_cfg.get("enabled", True):          # 부산 정비사업 통합홈페이지 조합입찰공고
        bd = BusanDynamiceCollector(bd_cfg)
        bd.known = known
        collectors.append(bd)
    for C, key in ((SHBoardCollector, "sh_board"), (GHBoardCollector, "gh_board")):   # SH 현상설계 / GH 공모 게시판
        c_cfg = cfg.get(key) or {}
        if c_cfg.get("enabled", True):
            c = C(c_cfg); c.known = known; collectors.append(c)
    notices = []
    for c in collectors:
        notices += c.safe_collect(days)
    if not notices:
        log.error("수집 결과 0건 — API 오류 또는 호출 한도 초과 가능. 이전 페이지를 유지합니다.")
        sys.exit(1)

    seen = json.loads(SEEN.read_text(encoding="utf-8")) if SEEN.exists() else {}
    today = now_kst().strftime("%Y-%m-%d")
    for n in notices:
        tag_institutions(n, cfg["institutions"])
        categorize(n)
        d = {k: getattr(n, k, "") for k in KEEP}
        old = prev.get(n.key) or {}
        for k in ("notice_date", "close_date", "estimated_price", "budget", "demand_institution", "prespec_no", "service_div",
                  "files", "info", "info_tried", "info_diag"):
            if not d.get(k) and old.get(k):  # 이번에 비어 있으면 이전 값 유지 (LH 상세 생략 시)
                d[k] = old[k]
        d["first_seen"] = seen.setdefault(n.key, today)
        prev[n.key] = d          # 새 정보로 덮어씀 (변경공고 반영)

    enrich_info(prev, cfg, today)

    cutoff = (now_kst() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    today_s = now_kst().strftime("%Y-%m-%d")
    # 최근 N일 공고 + (공고일이 오래됐어도) 아직 마감 전인 공고는 유지 (공고~개찰 한 달 넘는 용역 누락 방지)
    data = [r for r in prev.values()
            if (r.get("notice_date") or "") >= cutoff or (r.get("close_date") or "")[:10] >= today_s]
    for r in data:
        r.setdefault("first_seen", seen.get(r["key"], today))
    data.sort(key=lambda r: r["notice_date"] or "", reverse=True)
    seen = {k: v for k, v in seen.items() if v >= (now_kst() - timedelta(days=60)).strftime("%Y-%m-%d")}

    kw = {"include": cfg["filters"].get("include_keywords") or [], "exclude": cfg["filters"].get("exclude_keywords") or []}
    # config.yaml 에서 filters 앞부분(주석·기타 설정)을 그대로 보존 → 관리자 모드에서 파일 재생성 시 사용
    raw = (ROOT / "config.yaml").read_text(encoding="utf-8")
    head = raw.split("filters:")[0] if "filters:" in raw else ""
    admin_hash = os.getenv("ADMIN_PW_HASH", "").strip() or hashlib.sha256(
        (cfg.get("admin_password") or "sps-admin").encode()).hexdigest()
    now = now_kst()
    tpl = (ROOT / "bidmon" / "page.html").read_text(encoding="utf-8")
    meta = {
        "built": now.strftime("%Y-%m-%dT%H:%M:%S"), "date": now.strftime("%Y-%m-%d %H:%M"),
        "ver": now.strftime("%Y%m%d%H%M"), "total": len(data), "kw": kw, "config_head": head,
        "admin_hash": admin_hash, "github_repo": cfg.get("github_repo", ""),
        "github_config_path": cfg.get("github_config_path", ""),
        "admin_token_enc": str(cfg.get("admin_token_enc", "") or ""),
    }
    if "__DATAVER__" in tpl or "__DATA__" in tpl:      # 옛 템플릿 호환
        html = (tpl.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                .replace("__DATAVER__", meta["ver"]).replace("__KW__", json.dumps(kw, ensure_ascii=False))
                .replace("__CFGHEAD__", json.dumps(head, ensure_ascii=False)).replace("__ADMIN_HASH__", admin_hash)
                .replace("__GH_REPO__", meta["github_repo"]).replace("__GH_PATH__", meta["github_config_path"])
                .replace("__TOKEN_ENC__", meta["admin_token_enc"]).replace("__DATE__", meta["date"]).replace("__NOW__", meta["built"]))
    else:
        html = tpl                                       # 새 템플릿: 그대로 복사 (설정은 meta.json 에서 읽음)
    DOCS.mkdir(exist_ok=True)
    INDEX.write_text(html, encoding="utf-8")
    depts, priv = dept_keys()
    if priv:                                             # 관리자 화면의 [부서 관리]가 쓸 공개키
        meta["access_pub"] = secure.public_key_b64(priv)
    if depts and cfg.get("admin_password"):              # 관리자는 부서 없이 관리자 비밀번호만으로 로그인 (숨은 부서 "관리자")
        depts = {**depts, **secure.depts_from_passwords({"관리자": str(cfg["admin_password"])})}
        meta["admin_dept"] = "관리자"
    if depts:
        # 부서별 비밀번호 잠금: 공고·키워드·관리자 설정은 암호문으로, meta 에는 공개해도 되는 것만
        secret_keys = ("kw", "config_head", "admin_hash", "github_repo", "github_config_path", "admin_token_enc")
        payload = {"data": data, **{k: meta[k] for k in secret_keys}}
        # 부서 상태(관심 공고·부서 키워드)를 저장소 docs/state/<부서>.json 에 쓰기 위한 토큰도 부서 비밀번호로 감싸 둠
        tok = os.getenv("GITHUB_TOKEN", "").strip() or os.getenv("GH_TOKEN", "").strip()
        m_tok = re.search(r"(github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})", tok)   # .env 따옴표 누락 등으로 다른 내용이 섞여도 토큰만
        if tok and not m_tok:
            log.warning("GITHUB_TOKEN 값이 토큰 모양이 아닙니다 (.env 확인) — 부서 상태 저장이 동작하지 않을 수 있음")
        tok = m_tok.group(1) if m_tok else tok
        state_key = secure.state_key_from_previous(PREV_ACCESS, priv)
        if not state_key:   # 개인키로 못 풀면 부서/관리자 비밀번호로 2차 복구 (PC·Actions 어느 쪽에서 빌드해도 같은 키 유지)
            state_key = secure.state_key_from_keys(PREV_ACCESS, {**secure.passwords_from_env(),
                                                   **({"관리자": str(cfg["admin_password"])} if cfg.get("admin_password") else {})}, depts)
            if state_key:
                log.info("부서 상태 키를 이전 배포의 부서 키에서 복원")
        if not state_key:
            import secrets as _s
            state_key = _s.token_bytes(32)
            if PREV_ACCESS.get("keys"):
                log.warning("이전 부서 상태 키를 복원하지 못해 새로 만듭니다 (ACCESS_PRIVATE_KEY 확인) — 부서 관심공고·키워드가 초기화될 수 있음")
        # 목록용(data.json)과 상세용(detail.json) 분리: 첫 화면은 가벼운 쪽만 내려받고, 상세는 처음 열 때 한 번 받음
        light = [{k: v for k, v in r.items() if k not in DETAIL_KEYS} for r in data]
        heavy = {r["key"]: {k: r[k] for k in DETAIL_KEYS if r.get(k)} for r in data if any(r.get(k) for k in DETAIL_KEYS)}
        payload["data"] = light
        access, blob = secure.encrypt(payload, depts, {"tok": tok}, state_key=state_key, priv=priv)
        dk = blob.pop("_dk", None)
        if dk and hasattr(secure, "encrypt_more"):
            DETAILF.write_text(json.dumps(secure.encrypt_more({"detail": heavy}, dk), separators=(",", ":")), encoding="utf-8")
        else:                                            # secure.py 가 옛 버전이면 분리하지 않고 예전처럼 한 파일로
            log.warning("bidmon/secure.py 가 옛 버전이라 상세 분리를 건너뜀 — secure.py 도 함께 올려 주세요")
            payload["data"] = data
            access, blob = secure.encrypt(payload, depts, {"tok": tok}, state_key=state_key, priv=priv)
            blob.pop("_dk", None)
            if DETAILF.exists(): DETAILF.unlink()
        if not tok:
            log.warning("GITHUB_TOKEN 이 없어 부서별 관심 공고·키워드 공유 저장은 꺼집니다 (기기별 저장만 동작)")
        meta = {k: v for k, v in meta.items() if k not in secret_keys}
        meta.update({"locked": True, "depts": list(depts.keys()), "access": access})
        DATAF.write_text(json.dumps(blob, separators=(",", ":")), encoding="utf-8")
        log.info("부서별 잠금 적용: %s", ", ".join(depts.keys()))
    else:
        light = [{k: v for k, v in r.items() if k not in DETAIL_KEYS} for r in data]
        heavy = {r["key"]: {k: r[k] for k in DETAIL_KEYS if r.get(k)} for r in data if any(r.get(k) for k in DETAIL_KEYS)}
        DATAF.write_text(json.dumps(light, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        DETAILF.write_text(json.dumps({"detail": heavy}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    meta["detail"] = DETAILF.exists()
    meta["size_kb"] = DATAF.stat().st_size // 1024
    meta["detail_kb"] = DETAILF.stat().st_size // 1024 if DETAILF.exists() else 0
    META.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    if STATIC.exists():
        import shutil
        for f in STATIC.iterdir():
            if f.is_file():
                shutil.copy2(f, DOCS / f.name)
    SEEN.write_text(json.dumps(seen, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log.info("index.html + data.json 생성: 신규 수집 %d건, 페이지 총 %d건, data %.1f MB + detail %.1f MB", len(notices), len(data), DATAF.stat().st_size / 1e6, DETAILF.stat().st_size / 1e6 if DETAILF.exists() else 0)


if __name__ == "__main__":
    main()
