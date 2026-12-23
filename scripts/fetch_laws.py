#!/usr/bin/env python3
"""개인정보보호위원회 공개 게시판의 최신 보도자료·고시·안내서 목록을 수집해
data/laws.json 의 feed 에 병합한다.

- 파이썬 표준 라이브러리만 사용한다.
- 수집에 실패해도 기존 data/laws.json 을 그대로 두고 정상 종료(exit 0)한다.
- 'items'(직접 정리한 핵심 법령 카드)는 건드리지 않는다.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_URL = "https://pipc.go.kr"
BOARDS = [
    {"bbs_id": "BS074", "name": "보도자료"},
    {"bbs_id": "BS216", "name": "고시·훈령"},
    {"bbs_id": "BS217", "name": "안내서"},
]
BOARD_ORDER = {b["bbs_id"]: i for i, b in enumerate(BOARDS)}
MAX_PER_BOARD = 15
MAX_FEED = 48
TIMEOUT_SEC = 20
KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "laws.json"


def now_kst() -> datetime:
    return datetime.now(KST)


def clean_text(fragment: str) -> str:
    """HTML 조각에서 태그를 제거하고 공백을 정리한다."""
    fragment = re.sub(
        r'<span[^>]*class="[^"]*new[^"]*"[^>]*>.*?</span>',
        " ",
        fragment,
        flags=re.S | re.I,
    )
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    fragment = html.unescape(fragment)
    return re.sub(r"\s+", " ", fragment).strip()


def fetch_html(bbs_id: str) -> str:
    url = f"{BASE_URL}/np/cop/bbs/selectBoardList.do?bbsId={bbs_id}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; privacy-check-board/1.0)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "ko-KR,ko;q=0.9",
        },
    )
    last_error: Exception | None = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset, errors="replace")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_error = exc
    raise RuntimeError(str(last_error)) if last_error else RuntimeError("fetch failed")


def parse_rows(page: str, bbs_id: str, board_name: str) -> list[dict]:
    rows: list[dict] = []
    for block in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
        if "boardTitle" not in block:
            continue
        anchor = re.search(
            r'<a\s+href="([^"]*selectBoardArticle\.do[^"]*)"[^>]*>(.*?)</a>',
            block,
            flags=re.S | re.I,
        )
        if not anchor:
            continue
        href = html.unescape(anchor.group(1))
        href = re.sub(r";jsessionid=[^?&]*", "", href)
        title = clean_text(anchor.group(2))
        if not title:
            continue

        cells = re.findall(r"<td[^>]*>(.*?)</td>", block, flags=re.S | re.I)
        anchor_idx = next((i for i, c in enumerate(cells) if "selectBoardArticle" in c), None)
        dept = ""
        date = ""
        if anchor_idx is not None:
            if anchor_idx + 1 < len(cells):
                dept = clean_text(cells[anchor_idx + 1])
            for cell in cells[anchor_idx + 1 :]:
                text = clean_text(cell)
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                    date = text
                    break

        ntt_match = re.search(r"nttId=(\d+)", href)
        ntt_id = ntt_match.group(1) if ntt_match else ""
        url = href if href.startswith("http") else BASE_URL + href
        rows.append(
            {
                "id": f"{bbs_id}-{ntt_id}" if ntt_id else f"{bbs_id}-{abs(hash(title)) % 10**8}",
                "board": board_name,
                "board_id": bbs_id,
                "title": title,
                "dept": dept,
                "date": date,
                "url": url,
            }
        )
    return rows


def dedupe_key(item: dict) -> str:
    return re.sub(r"\s+", "", str(item.get("title", ""))).lower()


def merge_feed(existing: list[dict], fetched: list[dict]) -> tuple[list[dict], int]:
    """새 항목을 앞에 두고 제목 기준으로 중복을 제거한다."""
    merged: list[dict] = []
    seen: set[str] = set()
    added = 0
    existing_keys = {dedupe_key(item) for item in existing}

    for item in fetched:
        key = dedupe_key(item)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(item)
        if key not in existing_keys:
            added += 1

    for item in existing:
        key = dedupe_key(item)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(item)

    def sort_key(item: dict):
        return (
            str(item.get("date", "")),
            -BOARD_ORDER.get(item.get("board_id", ""), 99),
        )

    merged.sort(key=sort_key, reverse=True)

    # 게시판별 상한 적용
    counts: dict[str, int] = {}
    result: list[dict] = []
    for item in merged:
        board_id = item.get("board_id", "")
        counts[board_id] = counts.get(board_id, 0) + 1
        if counts[board_id] <= MAX_PER_BOARD:
            result.append(item)
    return result[:MAX_FEED], added


def main() -> int:
    parser = argparse.ArgumentParser(description="개인정보보호위원회 게시판 최신 소식 수집")
    parser.add_argument("--dry-run", action="store_true", help="파일을 저장하지 않고 결과만 출력")
    args = parser.parse_args()

    try:
        data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("feed", []), list):
            raise ValueError("unexpected laws.json structure")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 기존 데이터를 읽지 못해 건너뜁니다: {exc}")
        return 0

    data.setdefault("feed", [])
    data.setdefault("meta", {})
    data["meta"].setdefault("auto_update", {})

    fetched: list[dict] = []
    sources: dict[str, dict] = {}
    failures = 0
    for board in BOARDS:
        bbs_id = board["bbs_id"]
        try:
            page = fetch_html(bbs_id)
            rows = parse_rows(page, bbs_id, board["name"])
            if not rows:
                raise RuntimeError("no rows parsed")
            fetched.extend(rows)
            sources[bbs_id] = {
                "name": board["name"],
                "fetched": len(rows),
                "error": None,
            }
            print(f"[ok] {board['name']} ({bbs_id}): {len(rows)}건")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            sources[bbs_id] = {"name": board["name"], "fetched": 0, "error": str(exc)[:200]}
            print(f"[warn] {board['name']} ({bbs_id}) 수집 실패: {exc}")

    run_at = now_kst().isoformat(timespec="seconds")

    if failures == len(BOARDS):
        print("[warn] 모든 출처 수집에 실패했습니다. 기존 데이터를 유지합니다.")
        return 0

    new_feed, added = merge_feed(data["feed"], fetched)
    changed = new_feed != data["feed"]
    status = "ok" if failures == 0 else "partial"

    data["feed"] = new_feed
    data["meta"]["auto_update"] = {
        "last_run": run_at,
        "status": status,
        "sources": sources,
        "added_last_run": added,
    }
    if changed:
        data["meta"]["data_updated_at"] = run_at

    print(f"[info] 신규 {added}건 / 전체 {len(new_feed)}건 / 변경={changed} / 상태={status}")

    if args.dry_run:
        print(json.dumps(data["meta"]["auto_update"], ensure_ascii=False, indent=2))
        return 0

    if changed:
        DATA_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[ok] {DATA_PATH} 저장 완료")
    else:
        print("[info] 변경사항이 없어 파일을 수정하지 않았습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
