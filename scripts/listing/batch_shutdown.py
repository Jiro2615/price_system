"""Shutdown of the standalone listing process, never a deadline on a live listing."""
import asyncio
from pathlib import Path
import traceback


def report_error(marker, exc, **fields):
    # Exception strings/locals can contain URLs, account details or headers.
    frames = traceback.extract_tb(exc.__traceback__)
    where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "-"
    print(marker, *(f"{k}={v}" for k, v in fields.items()),
          f"error={type(exc).__name__} at={where}", flush=True)


async def finish_item(operation):
    """Do not release the item lease or close results.jsonl under an in-flight write."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


async def settle(tasks, timeout):
    if not tasks:
        return True
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    ok = not pending
    for task in done:
        if not task.cancelled() and (error := task.exception()) is not None:
            report_error("LISTING_BATCH_CLEANUP_ERROR", error)
            ok = False
    if pending:
        locations = set()
        for task in pending:
            for frame in task.get_stack(limit=1):
                code = frame.f_code
                locations.add(f"{Path(code.co_filename).name}:{frame.f_lineno}:{code.co_name}")
        print(f"LISTING_BATCH_CLEANUP_TIMEOUT pending={len(pending)} "
              f"locations={','.join(sorted(locations)[:8])}", flush=True)
        for task in pending:
            task.cancel()
    return ok


def run_listing_cli(operation, *, timeout=15):
    # Runner.run provides the normal SIGINT handling. Its default close()
    # gathers canceled tasks forever; use bounded teardown on this private
    # loop instead. This is called only in the dedicated CLI child process.
    runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
    loop = runner.get_loop()
    async def teardown():
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        tasks_ok = await settle(tasks, timeout)
        gens_ok = await settle({asyncio.create_task(loop.shutdown_asyncgens())}, timeout)
        # to_thread work cannot be canceled by canceling its awaiter. Do not
        # report a terminal status while a synchronous DB/API call is alive.
        await loop.shutdown_default_executor()
        return tasks_ok and gens_ok
    try:
        try:
            result = runner.run(operation)
        except BaseException as exc:
            report_error("LISTING_BATCH_ABORT", exc)
            raise
        finally:
            clean = loop.run_until_complete(teardown())
    finally:
        loop.close()
    return result if clean else 1
