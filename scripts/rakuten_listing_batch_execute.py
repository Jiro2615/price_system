"""Prepare listings concurrently, then execute the approved results serially."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from scripts.rakuten_listing_batch_dry_run import MAX_ASINS, load_asins, parse_bypass_rules, parse_minimum_rakuten_shops
from scripts.listing.amazon_bridge import fetch_amazon_result
from scripts.listing.batch_local_data import BatchLocalData, LazyAmazonPages
from scripts.listing.batch_shutdown import finish_item, report_error, run_listing_cli, settle
from scripts.listing.chatwork_hold import ListingTabHold
from scripts.listing.mock_execute_service import build_mock_execute_result
from scripts.listing.models import sanitize_for_output, to_jsonable
from scripts.listing.preflight_service import build_preflight_result
from scripts.listing.prepare_service import (
    PrepareListingRequest,
    precheck_keepa_before_amazon,
    precheck_local_listing_exclusion,
    prepare_listing,
)
from scripts.listing.real_execute_service import RealExecuteRequest, build_real_execute_result
from scripts.listing.cabinet_rotation import CachedCabinetUploadFolderResolver
from scripts.listing.listing_db_sync import ListingDbSyncRequest, sync_listing_result_to_db, sync_listing_content_result_to_db
from scripts.listing.real_readiness_service import build_real_readiness_result
from scripts.listing.write_coordination import LISTING_WRITE_PROTOCOL_VERSION, run_with_listing_write_slot
from scripts.listing.delete_priority import (
    LISTING_DELETE_PROTOCOL_VERSION, listing_item_turn, ordered_prepared_items,
)
from scripts.listing.forced_word_policy import HOLD_STATUSES, restored_observations, screen_forced_words, persist_company_brand_exclusion
from scripts.listing.forced_word_classification_db import read_active_words
from scripts.listing.listing_master_db import load_company_brand_ng
from scripts.db_config import connect_db
from scripts.price_check_one_asin_db import create_amazon_page


BASE_DIR = Path(__file__).resolve().parents[1]
API_SPEC = BASE_DIR / "reference" / "rakuten_api" / "rakuten_listing_api_spec.json"
KEEPA_PRECHECK_MIN_INTERVAL_SECONDS = 3.1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asin-file", type=Path, required=True)
    parser.add_argument("--require-amazon-category-policy", action="store_true", help="共有カテゴリ除外に対応する出品PCが必要です")
    parser.add_argument("--require-game-delivery-policy", action="store_true", help="ゲーム本体のオンライン納品除外に対応する出品PCが必要です")
    parser.add_argument("--store", required=True)
    parser.add_argument("--master-dir", type=Path, default=Path("reference/legacy_listing"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--page-timeout", type=int, default=15000)
    parser.add_argument("--max-execute", type=int, default=MAX_ASINS)
    parser.add_argument(
        "--prepare-workers",
        type=int,
        default=2,
        help="Amazon/Keepa を使う出品判定の並列数 (1-4)。RMS 実出品は常に 1 件ずつです。",
    )
    parser.add_argument("--allow-missing-master", action="store_true")
    parser.add_argument("--ignore-rules", default="", help="条件無視ASIN出品で許可するルール（カンマ区切り）")
    parser.add_argument("--require-minimum-same-jan-listings", action="store_true")
    parser.add_argument("--minimum-rakuten-shops", type=parse_minimum_rakuten_shops, default=5)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--approved", action="store_true")
    parser.add_argument("--confirm-real-api", action="store_true")
    parser.add_argument("--allow-live-transport", action="store_true")
    parser.add_argument("--update-existing", action="store_true", help="既出品のタイトル・説明・画像だけを最新化する")
    parser.add_argument("--block-forbidden-company-brands", action="store_true")
    parser.add_argument("--ignore-cached-company-brand-ng", action="store_true",
                        help="条件無視出品で会社・ブランド除外を明示的にOFFにした場合、蓄積済みNGも適用しない")
    parser.add_argument("--review-uncertain-words", action="store_true")
    parser.add_argument("--require-shared-word-classifications", action="store_true",
                        help="DB分類編集対応版の必須引数。旧出品ワーカーでは実行前に拒否します。")
    parser.add_argument("--approved-word-review-source", default="")
    parser.add_argument("--approved-word-review-token", default="")
    return parser.parse_args()


def save_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(to_jsonable(sanitize_for_output(payload)), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def revalidate_prepared_listing(args, asin, dry):
    amazon_result = dry.get("amazon_result")
    keepa_result = dry.get("keepa_result")
    if amazon_result is None or keepa_result is None:
        raise ValueError("Missing acquired observations for final listing revalidation")
    request = PrepareListingRequest(
        asin=asin, store_code=args.store, master_dir=args.master_dir, dry_run=True,
        allow_missing_master=args.allow_missing_master, page_timeout_ms=args.page_timeout,
        update_existing=args.update_existing, bypass_rules=args.bypass_rules,
        require_minimum_same_jan_listings=args.require_minimum_same_jan_listings,
        minimum_rakuten_shops=getattr(args, "minimum_rakuten_shops", 5),
        management_number=str(dry.get("management_number") or ""),
        forced_company_brand_block=getattr(args, "block_forbidden_company_brands", False),
        ignore_cached_company_brand_ng=getattr(args, "ignore_cached_company_brand_ng", False),
        forced_word_review_mode=getattr(args, "review_uncertain_words", False),
        approved_forced_word_review_token=getattr(args, "approved_word_tokens", {}).get(asin, ""),
    )
    return prepare_listing(
        request, amazon_fetcher=lambda _asin, _timeout: amazon_result,
        keepa_fetcher=lambda _asin: keepa_result,
    )


def load_review_caches(source_id: str, store: str, asins: list[str], expected_token: str) -> dict[str, dict]:
    if not source_id:
        return {}
    if len(asins) != 1 or not expected_token:
        raise ValueError("要確認語の承認は1商品ずつ行ってください")
    with connect_db(options="-c default_transaction_read_only=on") as conn, conn.cursor() as cur:
        cur.execute("""SELECT r.asin,r.result_json,j.store_code,j.payload_json->'parameters'
            FROM listing_run_item_results r JOIN job_runs j ON j.run_id=r.run_id
            WHERE r.run_id=%s AND r.asin=ANY(%s) AND j.job_type IN ('listing_bulk_execute','listing_forced_word_execute','listing_forced_word_db_execute')""", (source_id, asins))
        rows = cur.fetchall()
    result = {}
    for asin, item, source_store, params in rows:
        cache = item.get("forced_word_review_cache") or {}
        review = item.get("forced_word_review") or {}
        if (str(source_store).casefold() != store.casefold() or cache.get("asin") != asin
                or str(cache.get("store_code", "")).casefold() != store.casefold()
                or review.get("state") != "word_review_pending" or not params.get("forced_word_review_mode")
                or review.get("review_token") != expected_token or cache.get("review_token") != expected_token):
            raise ValueError("要確認語の保存結果・店舗・ASINが一致しません")
        result[asin] = cache
    if set(result) != set(asins):
        raise ValueError("要確認語の保存済み商品情報がありません。元のASINを再判定してください")
    return result


async def run_batch(args: argparse.Namespace, asins: list[str]) -> int:
    if not (args.execute and args.approved and args.confirm_real_api and args.allow_live_transport):
        raise ValueError("--execute --approved --confirm-real-api --allow-live-transport are required")
    if len(asins) > min(MAX_ASINS, args.max_execute):
        raise ValueError(f"execution batch exceeds max-execute={args.max_execute}")
    if not 1 <= args.prepare_workers <= 4:
        raise ValueError("prepare-workers must be between 1 and 4")
    args.bypass_rules = parse_bypass_rules(args.ignore_rules)
    args.minimum_rakuten_shops = parse_minimum_rakuten_shops(getattr(args, "minimum_rakuten_shops", 5))
    review_caches = load_review_caches(getattr(args, "approved_word_review_source", ""), args.store, asins,
                                     getattr(args, "approved_word_review_token", ""))
    args.approved_word_tokens = {asin: cache["review_token"] for asin, cache in review_caches.items()}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    results_path = args.output_dir / "results.jsonl"
    local_data = BatchLocalData(args.store, args.master_dir, asins, args.allow_missing_master)
    completed = 0
    priority_refresh = args.update_existing and len(asins) == 1
    def refresh_stage(stage, **details):
        if priority_refresh:
            print("LISTING_REFRESH_STAGE " + json.dumps({"stage": stage, **details}, ensure_ascii=False), flush=True)

    # Only emitted by a process which uses the shared write slot below. Old
    # already-running workers never advertise this, so agents keep them serial.
    print(f"LISTING_WRITE_PROTOCOL {LISTING_WRITE_PROTOCOL_VERSION}", flush=True)
    refresh_stage("preparing")
    prepare_pages = LazyAmazonPages(create_amazon_page, args.prepare_workers)
    auth_hold = ListingTabHold(args.store, active=not args.update_existing)
    managed_run_id = os.environ.get('WEB_ORCHESTRATOR_MANAGED_RUN_ID', '').strip()
    preparation_allowed = asyncio.Event()
    preparation_allowed.set()
    loop = asyncio.get_running_loop()
    preparations = []

    def start_preparing(coro):
        task = asyncio.create_task(coro)
        preparations.append(task)
        return task

    def delete_stage(stage, blocker):
        loop.call_soon_threadsafe(preparation_allowed.clear if stage == 'waiting' else preparation_allowed.set)
        print('LISTING_DELETE_STAGE ' + json.dumps(
            {'stage': stage, 'waiting_for': blocker}, ensure_ascii=False), flush=True)

    @asynccontextmanager
    async def item_turn(asin):
        if not managed_run_id:
            yield False
            return
        slot = listing_item_turn(args.store, managed_run_id, asin, on_stage=delete_stage)
        deleted = await asyncio.to_thread(slot.__enter__)
        try:
            yield deleted
        finally:
            await asyncio.to_thread(slot.__exit__, None, None, None)

    if managed_run_id:
        # Only a running child with the item/result boundary below may allow
        # QNAP deletion to coexist with this otherwise-serial listing job.
        print(f'LISTING_DELETE_PROTOCOL {LISTING_DELETE_PROTOCOL_VERSION}', flush=True)

    # 最速の経路は、ローカル判定・Keepa・Amazon・RMSを独立させること。
    # Keepa は契約トークンを守るため1本・一定間隔、Amazonはページごとに
    # 並列、RMS/Cabinetへの更新だけを必ず直列にする。
    local_precheck_workers = min(4, max(2, args.prepare_workers * 2))
    pipeline_buffer_size = max(50, args.prepare_workers * 10)
    outstanding_items = asyncio.Semaphore(pipeline_buffer_size)
    prepared_queue: asyncio.Queue[tuple[int, str, dict[str, object]] | None] = asyncio.Queue(
        maxsize=pipeline_buffer_size
    )
    local_input_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue(maxsize=pipeline_buffer_size)
    keepa_candidate_queue: asyncio.Queue[tuple[int, str, PrepareListingRequest] | None] = asyncio.Queue(
        maxsize=pipeline_buffer_size
    )
    amazon_candidate_queue: asyncio.Queue[tuple[int, str, PrepareListingRequest, object] | None] = asyncio.Queue(
        maxsize=pipeline_buffer_size
    )

    async def prepare_amazon_candidate(
        index: int,
        asin: str,
        request: PrepareListingRequest,
        keepa_result: object,
        amazon_page,
        tab_number: int,
    ) -> dict[str, object]:
        """Use one visible tab for a Keepa-approved candidate."""
        try:
            await auth_hold.wait()  # Page creation may have yielded since the worker last checked.
            print(
                f"LISTING_PREPARE_TAB_START tab={tab_number}/{args.prepare_workers} "
                f"index={index} asin={asin}",
                flush=True,
            )
            amazon_result = await fetch_amazon_result(
                asin,
                page_timeout_ms=args.page_timeout,
                page=amazon_page,
            )
            auth_hold.observe(asin, amazon_result)
            dry = await asyncio.to_thread(
                prepare_listing,
                request,
                amazon_fetcher=lambda _asin, _timeout: amazon_result,
                keepa_fetcher=lambda _asin: keepa_result,
                batch_local_data=local_data,
            )
            print(
                f"LISTING_PREPARE_TAB_DONE tab={tab_number}/{args.prepare_workers} "
                f"index={index} asin={asin}",
                flush=True,
            )
            return dry
        except Exception as exc:
            return {"asin": asin, "final_status": "system_error", "error": str(exc)}

    async def feed_local_prechecks() -> None:
        for index, asin in enumerate(asins, start=1):
            await outstanding_items.acquire()
            await preparation_allowed.wait()
            await local_input_queue.put((index, asin))
        for _ in range(local_precheck_workers):
            await local_input_queue.put(None)

    async def run_local_precheck_worker(worker_number: int) -> None:
        while True:
            item = await local_input_queue.get()
            if item is None:
                return
            index, asin = item
            await preparation_allowed.wait()
            request = PrepareListingRequest(
                asin=asin,
                store_code=args.store,
                master_dir=args.master_dir,
                dry_run=True,
                allow_missing_master=args.allow_missing_master,
                page_timeout_ms=args.page_timeout,
                update_existing=args.update_existing,
                bypass_rules=args.bypass_rules,
                require_minimum_same_jan_listings=args.require_minimum_same_jan_listings,
                minimum_rakuten_shops=args.minimum_rakuten_shops,
                forced_company_brand_block=getattr(args, "block_forbidden_company_brands", False),
                ignore_cached_company_brand_ng=getattr(args, "ignore_cached_company_brand_ng", False),
                forced_word_review_mode=getattr(args, "review_uncertain_words", False),
                approved_forced_word_review_token=args.approved_word_tokens.get(asin, ""),
            )
            try:
                dry = await asyncio.to_thread(precheck_local_listing_exclusion, request, batch_local_data=local_data)
                if dry is not None:
                    await prepared_queue.put((index, asin, dry))
                    continue
                if asin in review_caches:
                    cache = review_caches[asin]
                    _old_amazon, old_keepa = restored_observations(cache)
                    request.management_number = str(cache.get("management_number") or "")
                    # Recheck live price/stock/shipping/gift after the human
                    # decision. Keepa product facts are reused for 24h only.
                    page = await prepare_pages.get(1)
                    fresh_amazon = await fetch_amazon_result(asin, page_timeout_ms=args.page_timeout, page=page)
                    age = (datetime.now(timezone.utc) - datetime.fromisoformat(cache["prepared_at"])).total_seconds()
                    if age < -60:
                        raise ValueError("要確認語の商品情報の保存日時が不正です")
                    options = {"amazon_fetcher": lambda _asin, _timeout: fresh_amazon}
                    if age <= 86400:
                        options["keepa_fetcher"] = lambda _asin: old_keepa
                    dry = await asyncio.to_thread(prepare_listing, request, **options)
                    await prepared_queue.put((index, asin, dry))
                    continue
                await keepa_candidate_queue.put((index, asin, request))
            except Exception as exc:
                await prepared_queue.put((index, asin, {"asin": asin, "final_status": "system_error", "error": str(exc)}))

    async def run_keepa_prechecks() -> None:
        next_keepa_precheck_at = 0.0
        while True:
            candidate = await keepa_candidate_queue.get()
            if candidate is None:
                break
            index, asin, request = candidate
            await preparation_allowed.wait()
            try:
                now = asyncio.get_running_loop().time()
                if now < next_keepa_precheck_at:
                    await asyncio.sleep(next_keepa_precheck_at - now)
                next_keepa_precheck_at = asyncio.get_running_loop().time() + KEEPA_PRECHECK_MIN_INTERVAL_SECONDS
                keepa_block, keepa_result = await asyncio.to_thread(
                    precheck_keepa_before_amazon, request,
                    prepare_kwargs={"batch_local_data": local_data},
                )
                if keepa_block is not None:
                    await prepared_queue.put((index, asin, keepa_block))
                else:
                    await amazon_candidate_queue.put((index, asin, request, keepa_result))
            except Exception as exc:
                await prepared_queue.put((index, asin, {"asin": asin, "final_status": "system_error", "error": str(exc)}))
        for _ in range(args.prepare_workers):
            await amazon_candidate_queue.put(None)

    async def run_amazon_precheck_worker(tab_number: int) -> None:
        while True:
            candidate = await amazon_candidate_queue.get()
            if candidate is None:
                return
            index, asin, request, keepa_result = candidate
            await preparation_allowed.wait()
            try:
                await auth_hold.wait()
                amazon_page = await prepare_pages.get(tab_number)
                dry = await prepare_amazon_candidate(
                    index, asin, request, keepa_result, amazon_page, tab_number,
                )
            except Exception as exc:
                dry = {"asin": asin, "final_status": "system_error", "error": str(exc)}
            await prepared_queue.put((index, asin, dry))
            # Persist independently, but keep even the last tab/item open.
            # No challenge interaction or retry of the same item.
            await auth_hold.wait()

    async def close_local_stage() -> None:
        workers = [
            start_preparing(run_local_precheck_worker(worker_number + 1))
            for worker_number in range(local_precheck_workers)
        ]
        await feed_local_prechecks()
        await asyncio.gather(*workers)
        await keepa_candidate_queue.put(None)

    async def close_amazon_stage() -> None:
        await asyncio.gather(
            *(start_preparing(run_amazon_precheck_worker(tab_number + 1)) for tab_number in range(args.prepare_workers))
        )
        await prepared_queue.put(None)

    async def execute_one(index: int, asin: str, dry: dict[str, object]) -> dict[str, object]:
        nonlocal completed
        if dry.get("final_status") == "system_error" and not dry.get("management_number"):
            return dry
        if dry.get("listing_status") in {"already_listed", "business_ng", *HOLD_STATUSES}:
            return {**dry, "final_status": dry["listing_status"], "external_actions_performed": False}
        item_dir = args.output_dir / asin
        item_dir.mkdir(exist_ok=True)
        try:
            if dry.get("listing_status") == "eligible":
                # Screening can be queued for minutes. Re-evaluate with fresh
                # DB rules/settings/duplicates immediately before execution.
                # Reuse the already acquired Amazon/Keepa observations only;
                # never reuse the batch rule cache for this safety gate.
                dry = await asyncio.to_thread(
                    revalidate_prepared_listing, args, asin, dry,
                )
                if dry.get("listing_status") in {"already_listed", "business_ng", *HOLD_STATUSES}:
                    return {**dry, "final_status": dry["listing_status"], "external_actions_performed": False}
            management = str(dry.get("management_number") or "")
            dry_path = item_dir / "dry_run.json"; save_json(dry_path, dry)
            preflight = await asyncio.to_thread(
                build_preflight_result,
                dry,
                input_json_path=dry_path,
                asin=asin,
                store=args.store,
                management_number=management,
            )
            preflight_path = item_dir / "preflight.json"; save_json(preflight_path, preflight)
            mock = await asyncio.to_thread(build_mock_execute_result, dry, preflight, asin=asin, management_number=management, approved=True)
            mock_path = item_dir / "mock.json"; save_json(mock_path, mock)
            readiness = await asyncio.to_thread(
                build_real_readiness_result,
                dry_run_json=dry_path,
                preflight_json=preflight_path,
                mock_result_json=mock_path,
                api_spec_json=API_SPEC,
                asin=asin,
                management_number=management,
                store=args.store,
                allow_existing_update=args.update_existing,
            )
            readiness_path = item_dir / "readiness.json"; save_json(readiness_path, readiness)
            def execute_and_sync():
                if not args.update_existing:
                    from scripts.listing.listing_duplicate_check import find_existing_listing
                    latest_listing = find_existing_listing(asin,args.store)
                    if latest_listing:
                        return {**dry,'listing_status':'already_listed','final_status':'already_listed',
                                'listing_reason':'出品済み、またはASIN入れ替え予約中: '+str(latest_listing.get('management_number') or ''),
                                'external_actions_performed':False}
                # Keep the final ledger check aligned with the explicit forced
                # listing checkbox, including entries added while waiting.
                check_company_ng = (getattr(args, 'block_forbidden_company_brands', False)
                                    or not getattr(args, 'ignore_cached_company_brand_ng', False))
                durable_reason = (load_company_brand_ng(args.store, asin=asin).get(asin)
                                  if not args.update_existing and check_company_ng else None)
                if durable_reason is not None:
                    return {**dry, "listing_status": "company_brand_blocked", "final_status": "company_brand_blocked",
                            "listing_reason": f"蓄積済みの禁止会社・ブランドNG: {durable_reason}",
                            "execution_allowed": False, "external_actions_performed": False,
                            "execution_summary": {**(dry.get("execution_summary") or {}), "can_execute_listing": False},
                            "company_brand_ng_cached": True}
                if not args.update_existing and (getattr(args, "block_forbidden_company_brands", False) or getattr(args, "review_uncertain_words", False)):
                    # A human may edit a class while this item waits for the
                    # shared write slot. Read it again inside that slot,
                    # before any image upload or Item/Inventory API call.
                    latest = screen_forced_words(
                        dry, read_active_words(args.store),
                        block_company=getattr(args, "block_forbidden_company_brands", False),
                        review_uncertain=getattr(args, "review_uncertain_words", False),
                        approved_token=args.approved_word_tokens.get(asin, ""),
                    )
                    if latest.get("listing_status") in HOLD_STATUSES:
                        persist_company_brand_exclusion(latest)
                        return {**latest, "final_status": latest["listing_status"], "external_actions_performed": False}
                result = build_real_execute_result(RealExecuteRequest(
                    readiness_json=readiness_path,
                    dry_run_json=dry_path,
                    preflight_json=preflight_path,
                    mock_result_json=mock_path,
                    asin=asin,
                    management_number=management,
                    store=args.store,
                    execute=True,
                    approved=True,
                    confirm_real_api=True,
                    confirm_asin=asin,
                    confirm_management_number=management,
                    confirm_store=args.store,
                    allow_live_transport=True,
                    content_refresh=args.update_existing,
                ), cabinet_folder_resolver=CachedCabinetUploadFolderResolver())
                # Refresh the folder lookup for each slot: another process
                # may have consumed Cabinet capacity since the previous item.
                save_json(item_dir / "execute.json", result)
                if result.get("final_status") == "completed":
                    sync_result = sync_listing_content_result_to_db if args.update_existing else sync_listing_result_to_db
                    db_sync = sync_result(
                        ListingDbSyncRequest(result_json=item_dir / "execute.json", dry_run_json=dry_path, store=args.store, execute=True))
                    result["db_sync"] = db_sync
                    if not db_sync.get("external_db_writes_performed"):
                        result["final_status"] = "db_sync_failed"
                    save_json(item_dir / "execute.json", result)
                return result

            refresh_stage("waiting_write")
            result = await asyncio.to_thread(
                run_with_listing_write_slot, args.store, execute_and_sync,
                priority=priority_refresh, on_acquired=lambda: refresh_stage("updating"),
            )
            if result.get("final_status") == "completed":
                completed += 1
            return result
        except Exception as exc:
            return {"asin": asin, "final_status": "system_error", "error": str(exc)}

    print(
        "LISTING_BATCH_EXECUTE_PIPELINE "
        f"local_precheck_workers={local_precheck_workers} "
        "keepa_precheck_workers=1 "
        f"amazon_prepare_workers={args.prepare_workers} "
        "rms_execute_workers=1 "
        f"buffer={pipeline_buffer_size}",
        flush=True,
    )
    saved = 0
    async def write_result(index, asin, dry, deleted, handle):
        nonlocal saved
        result = ({'asin': asin, 'final_status': 'deleted_during_run',
                   'listing_reason': 'この出品処理中に削除が指定されたため再出品しません',
                   'external_actions_performed': False}
                  if deleted else await execute_one(index, asin, dry))
        refresh_stage("completed" if result.get("final_status") == "completed" else "failed",
                      final_status=str(result.get("final_status") or "unknown"))
        result["batch_index"] = index
        handle.write(json.dumps(to_jsonable(sanitize_for_output(result)), ensure_ascii=False) + "\n"); handle.flush()
        saved = index
        print(f"LISTING_BATCH_EXECUTE_PROGRESS {index}/{len(asins)} asin={asin} status={result.get('final_status')}", flush=True)

    try:
        stages = [start_preparing(coro()) for coro in (close_local_stage, run_keepa_prechecks, close_amazon_stage)]
        with results_path.open("w", encoding="utf-8") as handle:
            async for index, asin, dry in ordered_prepared_items(prepared_queue, len(asins)):
                async with item_turn(asin) as deleted:
                    await finish_item(write_result(index, asin, dry, deleted, handle))
                outstanding_items.release()
        await asyncio.gather(*stages)
    except BaseException as exc:
        report_error("LISTING_BATCH_INTERRUPTED", exc, saved=saved, total=len(asins),
                     next_unsaved=asins[saved] if saved < len(asins) else "-")
        raise
    finally:
        for task in preparations:
            if not task.done():
                task.cancel()
        clean = await settle({*preparations, asyncio.create_task(prepare_pages.close())}, 10)
    if not clean:
        raise RuntimeError("出品準備処理を正常に終了できませんでした。出品は再実行していません")
    summary = {"mode": "real_execute", "store": args.store, "input_count": len(asins), "completed_count": completed, "results_jsonl": str(results_path), "completed_at": datetime.now(timezone.utc).isoformat(),
               "require_minimum_same_jan_listings": args.require_minimum_same_jan_listings,
               "minimum_rakuten_shops": args.minimum_rakuten_shops}
    save_json(args.output_dir / "summary.json", summary)
    print("LISTING_BATCH_EXECUTE_SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


def main() -> int:
    args = parse_args()
    return run_listing_cli(run_batch(args, load_asins(args.asin_file)))


if __name__ == "__main__":
    raise SystemExit(main())
