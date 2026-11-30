"""Cold parser benchmark with generated retail rows and an address-space cap.

This measures parsing only. It does not substitute for a whole-service 512 MB test.
"""

import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SIZES = (100, 1000, 10000, 100000, 500000, 600000)
MAPPING = {"InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"}


def child(source, output):
    from app.uploads import parse_file

    cap = 384 * 1024**2
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    stop = threading.Event()
    peak_temp_bytes = 0

    def measure_disk():
        nonlocal peak_temp_bytes
        directory = Path(output).parent
        while not stop.wait(0.05):
            total = 0
            for item in directory.iterdir():
                try:
                    if item.is_file():
                        total += item.stat().st_size
                except OSError:
                    continue
            peak_temp_bytes = max(peak_temp_bytes, total)

    watcher = threading.Thread(target=measure_disk, daemon=True)
    watcher.start()
    started = time.perf_counter()
    try:
        result = parse_file(Path(source), "csv", MAPPING, Path(output))
    finally:
        stop.set()
        watcher.join(timeout=1)
    final_bytes = sum(p.stat().st_size for p in Path(output).parent.rglob("*") if p.is_file())
    print(json.dumps({
        "seconds": round(time.perf_counter() - started, 3),
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "rows": result["summary"]["original_records"],
        "baskets": result["summary"]["basket_count"],
        "temporary_bytes": final_bytes,
        "peak_workspace_bytes": max(peak_temp_bytes, final_bytes),
    }))


if __name__ == "__main__":
    if len(sys.argv) == 3:
        child(*sys.argv[1:])
    else:
        with tempfile.TemporaryDirectory(prefix="retail-benchmark-") as directory:
            directory = Path(directory)
            results = []
            for rows in SIZES:
                source = directory / "source.csv"
                with source.open("w") as stream:
                    stream.write("InvoiceNo,StockCode,Quantity\n")
                    for i in range(rows):
                        stream.write(f"{i // 12:07d},P{i % 100:03d},1\n")
                output = directory / "result.json"
                response = subprocess.run(
                    [sys.executable, __file__, str(source), str(output)],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, text=True, timeout=300,
                    check=False,
                    env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
                )
                if response.returncode:
                    print(json.dumps({"rows": rows, "exit_code": response.returncode, "error": response.stderr[-500:]}))
                    break
                result = {"input_rows": rows, **json.loads(response.stdout)}
                print(json.dumps(result), flush=True)
                results.append(result)
                for path in directory.glob("result*"):
                    path.unlink()
