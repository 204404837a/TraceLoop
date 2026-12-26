"""Run all four scenarios locally with a fresh, isolated ledger. No web server needed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import json

import engine
from exporter import render_xlsx
from replay import render_replay
from store import Ledger, digest
from workflow import Worker


def build(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    runs = []
    with TemporaryDirectory(prefix="traceloop-") as temp:
        db = Ledger(Path(temp) / "demo.db")
        worker = Worker(db, delay=0)
        for scene in ("A", "B", "C", "STUCK"):
            rid = db.create(dict(spec=engine.default_spec(), scenario=scene, auto_repair=True, max_rounds=3))
            for _ in range(16):
                if not worker.step(rid):
                    break
            run = db.get(rid)
            runs.append(run)
            if run["status"] == "SUCCEEDED":
                book = db.artifact(rid)[0]
                name = scene + ".xlsx"
            elif run["status"] == "INCOMPLETE":
                book = render_xlsx(run, draft=True)
                name = scene + "-draft.xlsx"
            else:
                raise RuntimeError(run["message"])
            (folder / name).write_bytes(book)
            print(f"{scene:6}   {run['status']:12}   rounds={run['round']}   {name}   {digest(book)[:12]}")
    (folder / "index.html").write_text(render_replay(runs), encoding="utf-8")
    (folder / "runs.json").write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")
    example = engine.generate(engine.default_spec(), "C")
    example[5]["checks"].pop()
    example[8]["checks"].append("必须返回 HTTP 400。")
    (folder / "custom.json").write_text(json.dumps(example, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "data" / "demo")
    build(parser.parse_args().output)
