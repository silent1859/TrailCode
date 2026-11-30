"""Bounded local load probes. Requires explicit test DB; never calls an LLM."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import monotonic
from uuid import uuid4


def measurements(values):
    values = sorted(values)
    return {"samples_ms": [round(value, 3) for value in values], "p50_ms": round(values[(len(values) - 1) // 2], 3),
            "p95_ms": round(values[math.ceil(len(values) * .95) - 1], 3)}


def local_probe(source):
    sys.path.insert(0, str(source.resolve()))
    from background_jobs import run_background_process
    from evidence_runtime import code_fingerprint

    report = {"source_root": str(source.resolve()), "modules": {name: sha256((source / name).read_bytes()).hexdigest()
              for name in ("background_jobs.py", "evidence_runtime.py", "s01_agent_loop.py")}}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for index in range(1000):
            (root / f"file_{index:04}.py").write_bytes(b"x" * 2048)
        (root / "large.bin").write_bytes(b"z" * 4_194_304)
        latencies, hashes = [], []
        for _ in range(5):
            start = monotonic()
            hashes.append(code_fingerprint(root))
            latencies.append((monotonic() - start) * 1000)
        report["fingerprint"] = {"files": 1001, "bytes": 6_242_304, "stable": len(set(hashes)) == 1, **measurements(latencies)}
    rows = []
    for scenario in ["cancel"] * 3 + ["timeout", "parent_exit"]:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.joinpath("parent.py").write_text("import subprocess, sys, pathlib, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])\n"
                "pathlib.Path('child.pid').write_text(str(child.pid))\n" + ("" if scenario == "parent_exit" else "time.sleep(6)\n"), encoding="utf-8")
            command = "& '" + sys.executable.replace("'", "''") + "' parent.py" if os.name == "nt" else f'"{sys.executable}" parent.py'
            cancel, result = Event(), {}
            worker = Thread(target=lambda: result.update(run_background_process(command, root, cancel, 2 if scenario == "timeout" else 15)))
            worker.start()
            deadline = monotonic() + 8
            while not root.joinpath("child.pid").exists() and worker.is_alive() and monotonic() < deadline:
                Event().wait(.02)
            ready = root.joinpath("child.pid").exists()
            start = monotonic()
            if scenario == "cancel":
                cancel.set()
            worker.join(18)
            latency = (monotonic() - start) * 1000
            if worker.is_alive():
                cancel.set()
                worker.join(15)
            child = int(root.joinpath("child.pid").read_text()) if ready else None
            alive = None
            if os.name == "nt" and child:
                import ctypes
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.restype = ctypes.c_void_p
                kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
                kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
                handle = kernel.OpenProcess(0x1000, False, child)
                alive = bool(handle)
                if handle:
                    exit_code = ctypes.c_ulong()
                    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
                    kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    alive = exit_code.value == 259
                    kernel.CloseHandle(handle)
            rows.append({"scenario": scenario, "child_started": ready, "child_alive_on_return": alive,
                         "returned": not worker.is_alive(), "return_latency_ms": round(latency, 3), "result": result})
            # Measure the bug before fixture cleanup. Old code can return while its
            # bounded child still owns this directory; wait for that fixture to end.
            print(json.dumps({"process_probe": rows[-1]}), flush=True)
            if alive or not result.get("cleanup_verified"):
                Event().wait(6.2)
    report["processes"] = rows
    report["cancel_latency"] = measurements([row["return_latency_ms"] for row in rows if row["scenario"] == "cancel"])
    return report


def database_probe():
    from postgres_store import PostgresJournal, connect
    from team_store import TeamStore
    from web_runtime import WebService

    dsn = os.environ["TRAILCODE_TEST_DATABASE_URL"]
    report = {}
    with TemporaryDirectory() as directory, connect(dsn) as db:
        root = Path(directory)
        workspace, actor = db.register_workspace(root, "load-tests", "tester", uuid4().hex)
        journal = PostgresJournal(db, workspace, actor)
        with redirect_stdout(StringIO()), journal.session("offline"):
            store = TeamStore(journal)
            workers = [uuid4() for _ in range(4)]
            for worker in workers:
                store.register(worker, "probe")
            results, duplicates = [], 0
            for count in (1, 2, 4):
                timings = []
                for _ in range(5):
                    item = store.board.create("single claim")["task"]
                    store.queue(item["id"], "read_only")
                    barrier = Barrier(count, timeout=8)
                    def claim(worker):
                        with connect(dsn) as claimant:
                            barrier.wait()
                            start = monotonic()
                            assignment = TeamStore(journal, claimant).next(worker)
                            return assignment, (monotonic() - start) * 1000
                    with ThreadPoolExecutor(count) as pool:
                        rows = list(pool.map(claim, workers[:count]))
                    assignments = [row[0] for row in rows if row[0]]
                    duplicates += max(0, len(assignments) - 1)
                    if len(assignments) != 1:
                        raise AssertionError("single ready task must be claimed once")
                    for assignment, worker in [(row[0], worker) for row, worker in zip(rows, workers) if row[0]]:
                        store.finish(assignment[0], worker, assignment[2], "completed", None, "disabled")
                    timings.extend(row[1] for row in rows)
                results.append({"workers": count, "rounds": 5, **measurements(timings)})
            report["claims"] = {"duplicate_claims": duplicates, "scenarios": results}
        service = WebService(dsn, root, "load-tests", "tester")
        try:
            with redirect_stdout(StringIO()):
                session = service.create_session()
            run = uuid4()
            db.execute("INSERT INTO codeagent.web_runs(id, session_id, request_id, request_hash, message, status) VALUES (%s, %s, 'load', 'load', 'load', 'running')", (run, session))
            def append(index):
                start = monotonic()
                service.emit(run, {"kind": "text.delta", "text": "x" * 40, "index": index})
                return (monotonic() - start) * 1000
            with ThreadPoolExecutor(4) as pool:
                timings = list(pool.map(append, range(80)))
            sequences = [row[0] for row in db.execute("SELECT seq FROM codeagent.web_events WHERE run_id = %s ORDER BY seq", (run,)).fetchall()]
            report["event_append"] = {"workers": 4, "continuous_unique_sequence": sequences == list(range(1, 81)), **measurements(timings)}
            snapshots = []
            for size in (1000, 5000):
                previous = db.execute("SELECT event_seq FROM codeagent.web_runs WHERE id = %s", (run,)).fetchone()[0]
                with db.transaction():
                    db.execute("INSERT INTO codeagent.web_events(run_id, seq, data) SELECT %s, n, jsonb_build_object('kind', 'text.delta', 'text', repeat('x', 40)) FROM generate_series(%s::bigint, %s::bigint) n", (run, previous + 1, size))
                    db.execute("UPDATE codeagent.web_runs SET event_seq = %s WHERE id = %s", (size, run))
                timings = []
                for _ in range(5):
                    start = monotonic()
                    snapshot = service.snapshot(session)
                    timings.append((monotonic() - start) * 1000)
                assert len(snapshot["runs"][0]["events"]) == size
                snapshots.append({"events": size, "json_bytes": len(json.dumps(snapshot).encode("utf-8")), **measurements(timings)})
            report["snapshots"] = snapshots
        finally:
            service.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--database", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output already exists")
    report = local_probe(args.source_root)
    if args.database:
        report["database"] = database_probe()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "fingerprint": report["fingerprint"], "cancel_latency": report["cancel_latency"]}))


if __name__ == "__main__":
    main()
