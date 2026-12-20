import os
import time
from datetime import date, timedelta
from typing import Dict, Any, List, Optional, Tuple, Literal
from playwright.sync_api import Page

from src.logger import logger
from services.buddy_list_collector import BuddyListCollector, BuddyCollectionResult, BuddyInfo
from services.my_blog_recent_posts import MyBlogRecentPostService
from services.reaction_participant_collector import ReactionParticipantCollector
from services.comment_participant_collector import CommentParticipantCollector
from services.engagement_audit_store import EngagementAuditStore
from services.buddy_request_collector import BuddyRequestCollector


class EngagementAuditService:
    """
    내 블로그 전체 이웃 기준 감사 및 무반응 이웃 감사 서비스 (V13.1)
    - 이웃별 관리에 직접 필요한 최소 항목만 집계하고 CSV 하나로 저장
    - 비이웃 반응자는 집계 및 저장하지 않고 즉시 스킵
    """

    @classmethod
    def is_grace_period(cls, added_date_str: str, days: int = 2) -> bool:
        """한국 달력 날짜 기준으로 추가일과 그 이후 N일을 유예한다."""
        if not added_date_str:
            return False
        clean = added_date_str.strip().rstrip(".")
        parts = clean.split(".")
        if len(parts) != 3:
            return False

        try:
            y = int(parts[0])
            m = int(parts[1])
            d = int(parts[2])
            if y < 100:
                y += 2000

            added_day = date(y, m, d)
            today = date.today()
            return added_day <= today <= added_day + timedelta(days=days)
        except Exception:
            return False

    # 그룹 기준 강조 판정 임계값
    HIGHLIGHT_LIKE_BLUE_MIN = 5       # 일반 그룹: 공감 글 수가 이 값 이상이면 파랑
    HIGHLIGHT_COMMENT_BLUE_MIN = 3    # 일반 그룹: 총댓글 수가 이 값 이상이면 파랑
    HIGHLIGHT_LIKE_GROUP_RED_MAX = 5  # 좋아요 그룹: 공감 글 수가 이 값 이하이면 빨강
    EXCLUDED_GROUP_KEYWORD = "사기꾼"
    LIKE_GROUP_KEYWORD = "좋아요"

    @classmethod
    def classify_highlight(
        cls,
        group_name: str,
        like_count: int,
        comment_entry_count: int,
        scan_complete: bool,
        is_recent_buddy: bool = False,
    ) -> Tuple[str, str]:
        """그룹별 강조 (색상, 라벨)을 반환한다. 색상은 blue/red/빈 문자열.

        - 사기꾼 그룹: 판정 없음
        - 좋아요 그룹: 공감이 기준 이하이면 red (수집이 완전하고 신규 이웃이 아닐 때만)
        - 그 외 그룹: 공감 또는 댓글이 기준 이상이면 blue (부분 수집이어도 최소 수 충족이면 유효)
        """
        group = (group_name or "").strip()
        if cls.EXCLUDED_GROUP_KEYWORD in group:
            return "", ""
        if cls.LIKE_GROUP_KEYWORD in group:
            if scan_complete and not is_recent_buddy and like_count <= cls.HIGHLIGHT_LIKE_GROUP_RED_MAX:
                return "red", f"좋아요 부족({like_count}회)"
            return "", ""
        if like_count >= cls.HIGHLIGHT_LIKE_BLUE_MIN or comment_entry_count >= cls.HIGHLIGHT_COMMENT_BLUE_MIN:
            return "blue", f"우수 반응(공감 {like_count}회/댓글 {comment_entry_count}개)"
        return "", ""

    @classmethod
    def run_audit(
        cls,
        page: Page,
        my_blog_id: str,
        recent_post_count: int = 5,
        stop_event: Optional[Any] = None,
        output_dir: Optional[str] = None,
        target_scope: str = "buddies",
    ) -> Dict[str, Any]:
        """
        내 블로그 전체 이웃 기준 감사 실행
        """
        b_id = my_blog_id.strip() if my_blog_id else ""
        if target_scope not in ("buddies", "applicants", "all"):
            return {"success": False, "error": "invalid_audit_scope"}
        applicants = target_scope == "applicants"
        combined = target_scope == "all"
        comments_only = applicants
        if not b_id:
            logger.log("❌ [AUDIT] 블로그 ID가 지정되지 않았습니다.", "ERROR")
            return {"success": False, "error": "empty_blog_id"}

        target_label = "기존 이웃 및 서로이웃 신청자" if combined else "서로이웃 신청자" if applicants else "기존 이웃"
        logger.log(f"[AUDIT] '{b_id}' {target_label} 반응 조회 시작...")

        # [Step 1] 전체 이웃 목록 전수 수집
        collector = BuddyRequestCollector.collect_received if applicants else BuddyListCollector.collect_all_buddies
        buddy_result: BuddyCollectionResult = collector(
            page=page,
            blog_id=b_id,
            stop_event=stop_event
        )
        request_result = None
        existing_state = buddy_result.state
        existing_members = dict(buddy_result.buddies) if combined else {}
        if combined and not (stop_event and stop_event.is_set()):
            request_result = BuddyRequestCollector.collect_received(page=page, blog_id=b_id, stop_event=stop_event)

        if stop_event and stop_event.is_set():
            return {"success": False, "error": "stop_requested"}

        if combined:
            members = {**request_result.buddies, **existing_members}
            buddy_result = BuddyCollectionResult(
                members,
                "complete" if buddy_result.state == request_result.state == "complete" else "partial" if members else "failed",
                None, len(members), buddy_result.pages_visited + request_result.pages_visited, [],
            )
        empty_requests = (applicants or combined) and buddy_result.state == "complete" and not buddy_result.buddies
        if buddy_result.state == "failed" or (not buddy_result.buddies and not empty_requests):
            logger.log("❌ [AUDIT] 이웃 목록 수집에 실패하여 감사를 중단합니다.", "ERROR")
            return {"success": False, "error": "buddy_collection_failed"}

        all_buddies = buddy_result.buddies
        logger.log(f"📌 [AUDIT] 베이스라인 이웃: 총 {len(all_buddies)}명 (수집 상태: {buddy_result.state})")

        # [Step 2] 최근 일반 공개 포스트 최대 N개 목록 조회
        posts = [] if empty_requests else MyBlogRecentPostService.fetch_recent_posts(
            page=page,
            blog_id=b_id,
            max_count=recent_post_count,
            stop_event=stop_event
        )

        if not posts and not empty_requests:
            logger.log("⚠️ [AUDIT] 최근 공개 글을 찾지 못했습니다.", "WARNING")
            return {"success": False, "error": "no_recent_posts_found"}

        all_post_scans_complete = (buddy_result.state == "complete")
        checked_time_str = time.strftime("%Y-%m-%d %H:%M:%S")
        scope_str = f"최근 {len(posts)}개 글"

        # Master Buddy Table 초기화
        master_buddies_map: Dict[str, Dict[str, Any]] = {}
        for b_id_key, b_info in all_buddies.items():
            feed_state = getattr(b_info, "news_feed_state", "확인 불가")
            if applicants:
                feed_state = "미조회"
            if feed_state == "확인 불가" and hasattr(b_info, "new_posts_setting"):
                s_val = str(getattr(b_info, "new_posts_setting", "") or "").strip().upper()
                if s_val in {"ON", "OFF"}:
                    feed_state = s_val
            master_buddies_map[b_id_key] = {
                "blog_id": b_id_key,
                "nickname": b_info.nickname,
                "blog_title": b_info.blog_title,
                "blog_url": f"https://m.blog.naver.com/{b_id_key}",
                "group_name": b_info.group_name,
                "buddy_type": b_info.buddy_type,
                "added_date": b_info.added_date,
                "requested_date": getattr(b_info, "requested_date", None) or "",
                "last_post_date": b_info.last_post_date or "",
                "news_feed_state": feed_state,
                "new_posts_setting": feed_state,
                "새글소식": feed_state,
                "like_count": 0,
                "comment_count": 0,
                "comment_entry_count": 0,
                "engaged_post_count": 0,
                "observation_scope": scope_str,
                "checked_at": checked_time_str,
                "liked_only": False,
                "commented_only": False,
                "both_like_and_comment": False,
                "no_reaction": True,
                "is_recent_buddy": not applicants and cls.is_grace_period(b_info.added_date, days=2),
                "reaction_category": "확인 불가",
                "highlight": "",
                "highlight_label": "",
                "scan_complete": True
            }

        post_scans = []
        comment_scans_complete = True
        # [Step 3] 최근 N개 포스트별 반응자 수집 및 Master Join
        for idx, p in enumerate(posts, 1):
            if stop_event and stop_event.is_set():
                all_post_scans_complete = False
                comment_scans_complete = False
                break

            log_no = p["log_no"]
            title = p["title"]
            logger.log(f"📌 [{idx}/{len(posts)}] '{title[:30]}...' (LogNo: {log_no}) 반응자 분석 중...")

            # 3-1. 공감 참여자
            likers, liker_state = [], "complete"
            if not comments_only:
                likers, liker_state, _ = ReactionParticipantCollector.collect(
                    page=page,
                    blog_id=b_id,
                    log_no=log_no,
                    stop_event=stop_event
                )
            if stop_event and stop_event.is_set():
                all_post_scans_complete = False
                comment_scans_complete = False
                break

            # 3-2. 댓글 작성자
            commenters, commenter_state, displayed_comments = CommentParticipantCollector.collect(
                page=page,
                blog_id=b_id,
                log_no=log_no,
                stop_event=stop_event
            )
            if stop_event and stop_event.is_set():
                all_post_scans_complete = False
                comment_scans_complete = False

            if commenter_state != "complete":
                comment_scans_complete = False

            if liker_state != "complete" or commenter_state != "complete":
                all_post_scans_complete = False
            matched_entries = sum(c["comment_entry_count"] for c in commenters)
            post_scans.append({
                "log_no": log_no,
                "comment_state": commenter_state,
                "comment_displayed": displayed_comments,
                "identified_comment_entries": matched_entries,
            })
            logger.log(
                f"[AUDIT][POST_COMMENTS] post={b_id}:{log_no} state={commenter_state} "
                f"displayed={displayed_comments} identifiedEntries={matched_entries}",
                "INFO" if commenter_state == "complete" else "WARNING",
            )

            post_liker_ids = {l["blog_id"]: l for l in likers}
            post_commenter_ids = {c["blog_id"]: c for c in commenters}
            post_all_reactors = set(post_liker_ids.keys()) | set(post_commenter_ids.keys())

            # 이웃 반응 집계 (비이웃은 즉시 스킵)
            for r_id in post_all_reactors:
                if r_id not in master_buddies_map:
                    continue

                has_like = r_id in post_liker_ids
                has_comment = r_id in post_commenter_ids
                cmt_entries = post_commenter_ids[r_id]["comment_entry_count"] if has_comment else 0

                mb = master_buddies_map[r_id]
                if has_like:
                    mb["like_count"] += 1
                if has_comment:
                    mb["comment_count"] += 1
                    mb["comment_entry_count"] += cmt_entries
                mb["engaged_post_count"] += 1

        # [Step 4] Master Table Flag 계산 및 무반응자 추출
        if stop_event and stop_event.is_set():
            all_post_scans_complete = False
            comment_scans_complete = False
        comment_scans_complete = comment_scans_complete and len(post_scans) == len(posts)
        applicant_comments_complete = comment_scans_complete and (
            request_result.state == "complete" if combined else buddy_result.state == "complete"
        )
        master_rows: List[Dict[str, Any]] = []
        unresponsive_rows: List[Dict[str, Any]] = []

        for b_id_key, row in master_buddies_map.items():
            l_cnt = row["like_count"]
            c_cnt = row["comment_count"]
            engaged = row["engaged_post_count"]

            row["liked_only"] = (l_cnt > 0 and c_cnt == 0)
            row["commented_only"] = (c_cnt > 0 and l_cnt == 0)
            row["both_like_and_comment"] = (l_cnt > 0 and c_cnt > 0)
            row["scan_complete"] = all_post_scans_complete

            if engaged > 0:
                row["no_reaction"] = False
                c_entry_cnt = row.get("comment_entry_count", 0)
                if l_cnt >= 3 or c_cnt >= 3 or c_entry_cnt >= 3:
                    row["reaction_category"] = "우수 반응(3회이상)"
                else:
                    row["reaction_category"] = "반응 확인"
            elif all_post_scans_complete:
                row["no_reaction"] = True
                row["reaction_category"] = "무반응"
            else:
                row["no_reaction"] = None
                row["reaction_category"] = "확인 불가"

            if not applicants:
                row["highlight"], row["highlight_label"] = cls.classify_highlight(
                    row.get("group_name", ""), l_cnt, row.get("comment_entry_count", 0),
                    all_post_scans_complete, bool(row.get("is_recent_buddy")),
                )

            master_rows.append(row)
            if row["no_reaction"] is True:
                unresponsive_rows.append(row)

        # 정렬: 
        # Master: 1) engaged_post_count desc, 2) group_name, 3) nickname
        master_rows.sort(key=lambda x: (x["engaged_post_count"], x["comment_count"], x["like_count"]), reverse=True)
        # Unresponsive: 1) group_name, 2) added_date desc
        unresponsive_rows.sort(key=lambda x: (x["group_name"], x["added_date"]), reverse=True)

        # [Step 5] 통계 산출
        total_buddies = len(master_rows)
        unresponsive_count = len(unresponsive_rows)
        reacted_buddies_count = sum(1 for r in master_rows if r["engaged_post_count"] > 0)
        both_count = sum(1 for r in master_rows if r["both_like_and_comment"])
        liked_only_count = sum(1 for r in master_rows if r["liked_only"])
        commented_only_count = sum(1 for r in master_rows if r["commented_only"])
        grace_count = sum(1 for r in unresponsive_rows if r["is_recent_buddy"])
        real_unresponsive_count = unresponsive_count - grace_count

        news_feed_on_count = sum(1 for r in master_rows if r.get("news_feed_state") == "ON")
        news_feed_off_count = sum(1 for r in master_rows if r.get("news_feed_state") == "OFF")
        news_feed_unknown_count = 0 if applicants else sum(1 for r in master_rows if r.get("news_feed_state") not in ("ON", "OFF"))

        active_buddies_count = sum(1 for r in master_rows if r.get("reaction_category") == "우수 반응(3회이상)")
        audit_state: Literal["complete", "partial", "failed"] = "complete" if all_post_scans_complete else "partial"

        report = {
            "generated_at": checked_time_str,
            "blog_id": b_id,
            "target_scope": target_scope,
            "comments_only": comments_only,
            "request_collection_state": request_result.state if request_result else None,
            "applicant_comment_state": "complete" if applicant_comments_complete else "partial",
            "existing_collection_state": existing_state,
            "existing_buddies_count": len(existing_members) if combined else 0,
            "total_applicants_count": len(request_result.buddies) if combined else total_buddies if applicants else 0,
            "collection_state": buddy_result.state,
            "audit_state": audit_state,
            "recent_post_count": len(posts),
            "total_buddies_count": total_buddies,
            "expected_buddies_count": buddy_result.expected_total,
            "reacted_buddies_count": reacted_buddies_count,
            "active_buddies_count": active_buddies_count,
            "unresponsive_buddies_count": unresponsive_count,
            "grace_period_buddies_count": grace_count,
            "real_unresponsive_count": real_unresponsive_count,
            "both_like_and_comment_count": both_count,
            "liked_only_count": liked_only_count,
            "commented_only_count": commented_only_count,
            "news_feed_on_count": news_feed_on_count,
            "news_feed_off_count": news_feed_off_count,
            "news_feed_unknown_count": news_feed_unknown_count,
            "master_buddies": master_rows,
            "post_scans": post_scans,
            "unresponsive_buddies": unresponsive_rows,
        }

        # [Step 6] 이웃별 누적 집계 CSV 하나만 원자적으로 저장
        if combined:
            summary_paths = []
            sheet_reports = []
            for scope, members in (("buddies", existing_members), ("applicants", request_result.buddies)):
                rows = [dict(row) for row in master_rows if row["blog_id"] in members]
                if scope == "applicants":
                    for row in rows:
                        row["requested_date"] = members[row["blog_id"]].requested_date or ""
                        row["highlight"], row["highlight_label"] = "", ""
                        row["scan_complete"] = applicant_comments_complete
                    rows.sort(key=lambda row: row["comment_entry_count"], reverse=True)
                subset = {**report, "target_scope": scope, "master_buddies": rows}
                sheet_reports.append(subset)
                summary_paths.append(EngagementAuditStore.save_summary(subset, output_dir=output_dir, include_xlsx=False))
            summary_csv = summary_paths[0]
            workbook_path = EngagementAuditStore.save_workbook(sheet_reports, output_dir=output_dir)
        else:
            summary_csv = EngagementAuditStore.save_summary(report, output_dir=output_dir)
            summary_paths = [summary_csv]
            workbook_path = EngagementAuditStore.xlsx_path_for(summary_csv)
            if not os.path.exists(workbook_path):
                workbook_path = None

        logger.log(f"==================================================")
        logger.log(f"[AUDIT] {target_label} {total_buddies}명 반응 조회 완료 (상태: {audit_state.upper()})")
        if not applicants:
            logger.log(f"   새글소식(내 수신 설정): ON {news_feed_on_count}명 / OFF {news_feed_off_count}명 (확인불가: {news_feed_unknown_count}명)")
        if comments_only:
            logger.log(f"   신청자 댓글 확인: {reacted_buddies_count}명 / 댓글 없음 확인: {unresponsive_count}명 (공감 조회 안 함)")
        else:
            logger.log(f"   ❤️ 최근 글에 반응한 이웃: {reacted_buddies_count}명 (우수 반응 3회 이상: {active_buddies_count}명, 공감+댓글 모두: {both_count}명, 공감만: {liked_only_count}명, 댓글만: {commented_only_count}명)")
        logger.log(f"   🚫 최근 글 무반응 이웃: {unresponsive_count}명 (추가일 기준 참고: {grace_count}명 / 확인된 무반응: {real_unresponsive_count}명)")
        blue_count = sum(1 for r in master_rows if r.get("highlight") == "blue")
        red_count = sum(1 for r in master_rows if r.get("highlight") == "red")
        if not applicants:
            logger.log(f"   그룹 판정: 파랑(우수 반응) {blue_count}명 / 빨강(좋아요 그룹 공감 부족) {red_count}명")
        summary_xlsx_paths = [workbook_path] if workbook_path else []
        logger.log(f"   이웃별 누적 반응 CSV: {summary_csv}")
        if summary_xlsx_paths:
            logger.log(f"   색상 표시 엑셀: {', '.join(summary_xlsx_paths)}")

        return {
            "success": True,
            "audit_state": audit_state,
            "report": report,
            "summary_csv_path": summary_csv,
            "summary_csv_paths": summary_paths,
            "summary_xlsx_paths": summary_xlsx_paths,
            "workbook_path": workbook_path,
        }
