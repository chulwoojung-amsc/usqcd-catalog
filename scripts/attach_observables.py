#!/usr/bin/env python3
"""
Attach per-config observables from NERSC gauge headers to catalog records
(optional step, after the gauge_config records are declared).

    # configs on a disk filesystem (cheap: reads only the first 64 KB of each)
    python3 scripts/attach_observables.py 48I --disk-root /path/to/configs            # report only
    python3 scripts/attach_observables.py 48I --disk-root /path/to/configs --apply    # write to MetaCat

    # headers read elsewhere / only on tape (hsi stages the whole file per read!)
    python3 scripts/attach_observables.py 48I --hpss --apply                          # via hsi get -
    python3 scripts/attach_observables.py 48I --from-json observables.json --apply     # pre-extracted

Each NERSC gauge file begins with an ASCII header (see nersc_header.py) carrying
the average PLAQUETTE and LINK_TRACE of that configuration, a header CHECKSUM,
and provenance (SEQUENCE_NUMBER, CREATOR, CREATOR_HARDWARE, CREATION_DATE,
FLOATING_POINT). This resolves each gauge_config record in the dataset, reads its
header, and (with --apply) merges those values into the record's metadata as
lqcd.plaquette / lqcd.link_trace / lqcd.nersc_checksum / lqcd.header.* .

Reads are cheap only when the bytes are on disk. On HPSS tape, `hsi get -` of even
the header forces a full-file stage, so --hpss over 221 x multi-GB configs is slow;
prefer --disk-root if a disk copy exists.

SEQUENCE_NUMBER is cross-checked against the record's lqcd.trajectory; a mismatch
is reported as an error and that record is skipped (wrong file).

Without --apply only work/<ensemble>/observables.json and a summary are written.
With --apply it needs a MetaCat token and calls update_file() per record
(merge, never replace), stamping lqcd.obs.header.source / .updated_at.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from catalog_common import dataset_did, load_catalog_config, metacat_client, read_json, utcnow, work_dir, write_json  # noqa: E402
from nersc_header import parse_header, read_head  # noqa: E402

# NERSC header KEY -> (metadata key, converter)
_NUM = lambda x: (int(x) if str(x).lstrip("-").isdigit() else float(x))  # noqa: E731
OBS_FIELDS = {
    "PLAQUETTE":       ("lqcd.plaquette", _NUM),
    "LINK_TRACE":      ("lqcd.link_trace", _NUM),
    "CHECKSUM":        ("lqcd.nersc_checksum", str),
    "SEQUENCE_NUMBER": ("lqcd.header.sequence_number", _NUM),
    "CREATOR":         ("lqcd.header.creator", str),
    "CREATOR_HARDWARE": ("lqcd.header.creator_hardware", str),
    "CREATION_DATE":   ("lqcd.header.creation_date", str),
    "FLOATING_POINT":  ("lqcd.header.floating_point", str),
    "DATATYPE":        ("lqcd.header.datatype", str),
}


def header_to_metadata(fields: dict) -> dict:
    md = {}
    for key, (mdkey, conv) in OBS_FIELDS.items():
        if key in fields and fields[key] != "":
            try:
                md[mdkey] = conv(fields[key])
            except (ValueError, TypeError):
                md[mdkey] = fields[key]
    return md


def source_for(rec: dict, args, disk_index: dict | None) -> str | None:
    """Return a path/URI nersc_header.read_head can read, or None if not locatable."""
    md = rec.get("metadata") or {}
    base = md.get("lqcd.storage.filename") or rec["name"]
    if args.disk_root:
        return disk_index.get(base)                       # resolved by basename
    if args.hpss:
        hp = md.get("lqcd.storage.path")
        return f"hpss:{hp}" if hp else None
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ensemble", help="ensemble name (dataset = <namespace>:<ensemble>)")
    ap.add_argument("--config", help="site config (default: catalog.toml in repo root)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--disk-root", metavar="DIR", help="read headers from configs under this disk directory (matched by basename)")
    src.add_argument("--hpss", action="store_true", help="read headers via `hsi get -` (stages each file from tape!)")
    src.add_argument("--from-json", metavar="FILE", help='pre-extracted {name_or_basename: {"PLAQUETTE": ..., ...}}')
    ap.add_argument("--kind", default="gauge_config", help="lqcd.artifact.kind to process (default gauge_config)")
    ap.add_argument("--bytes", type=int, default=64_000, help="header bytes to read (default 64 KB)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--apply", action="store_true", help="merge observables into MetaCat (needs a token)")
    args = ap.parse_args()

    cfg = load_catalog_config(args.config)
    ns = cfg["metacat"]["namespace"]
    did = dataset_did(cfg, args.ensemble)
    client = metacat_client(cfg, need_auth=args.apply)

    mql = f'files from {did} where lqcd.artifact.kind = "{args.kind}"'
    records = list(client.query(mql, namespace=ns, with_metadata=True))
    if args.limit:
        records = records[: args.limit]
    sys.stderr.write(f"[mql] {mql}: {len(records)} records\n")

    # Build a basename -> path index once, for --disk-root.
    disk_index = {}
    if args.disk_root:
        wanted = {(r.get("metadata") or {}).get("lqcd.storage.filename") or r["name"] for r in records}
        for dirpath, _dirs, files in os.walk(args.disk_root):
            for fn in files:
                if fn in wanted and fn not in disk_index:
                    disk_index[fn] = os.path.join(dirpath, fn)
    given = read_json(args.from_json) if args.from_json else None

    found, skipped, errors, mismatches = {}, [], [], []
    for r in records:
        name = r["name"]
        md = r.get("metadata") or {}
        if given is not None:
            fields = given.get(name) or given.get(md.get("lqcd.storage.filename") or "")
            if fields is None:
                skipped.append(name); continue
        else:
            path = source_for(r, args, disk_index)
            if not path:
                skipped.append(name); continue
            try:
                fields = parse_header(read_head(path, args.bytes))
            except Exception as e:                        # noqa: BLE001
                errors.append(f"{name}: {e}"); continue
            if fields is None:
                errors.append(f"{name}: no NERSC header in first {args.bytes} bytes"); continue

        obs = header_to_metadata(fields)
        if not obs:
            skipped.append(name); continue
        # Sanity: header SEQUENCE_NUMBER must match the record's trajectory.
        traj = md.get("lqcd.trajectory")
        seq = obs.get("lqcd.header.sequence_number")
        if traj is not None and seq is not None and int(traj) != int(seq):
            mismatches.append(f"{name}: trajectory {traj} != header SEQUENCE_NUMBER {seq}")
            continue
        found[name] = obs

    wd = work_dir(cfg, args.ensemble)
    source = f"disk:{args.disk_root}" if args.disk_root else ("hpss" if args.hpss else f"json:{Path(args.from_json).name}")
    report = {"checked_at": utcnow(), "dataset": did, "source": source, "n_records": len(records),
              "n_with_observables": len(found), "n_skipped": len(skipped),
              "errors": errors, "mismatches": mismatches, "observables": found}
    write_json(wd / "observables.json", report)
    print(f"{len(found)} records with observables, {len(skipped)} without a locatable header, "
          f"{len(mismatches)} trajectory/SEQUENCE_NUMBER mismatches, {len(errors)} errors; "
          f"wrote {wd / 'observables.json'}")
    for m in mismatches[:5]:
        print("  mismatch:", m)
    for e in errors[:5]:
        print("  error:", e)

    if not args.apply:
        if found:
            print("add --apply to write them to MetaCat")
        return 1 if (errors or mismatches) else 0

    n = 0
    for name, obs in found.items():
        client.update_file(did=f"{ns}:{name}", replace=False,
                           metadata={**obs, "lqcd.obs.header.source": source,
                                     "lqcd.obs.header.updated_at": utcnow()})
        n += 1
        if n % 100 == 0:
            print(f"  updated {n}/{len(found)}")
    print(f"wrote observables onto {n} records in {did}")
    return 1 if (errors or mismatches) else 0


if __name__ == "__main__":
    sys.exit(main())
