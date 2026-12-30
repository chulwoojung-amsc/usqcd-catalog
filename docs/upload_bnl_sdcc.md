# Uploading an ensemble from BNL SDCC

Operational runbook for cataloging an HPSS-resident ensemble from an SDCC submit
node (e.g. `ic2submit01`). Worked example: the RBC/UKQCD **48I** ensemble
(`RBC_UKQCD.toml`).

## The gotcha: Kerberos (hsi) vs. the Python module conflict

`hsi` at SDCC needs a **Kerberos ticket**, and the catalog scripts need
**Python 3.11+**. But `module load python` (a conda-based module) prepends
conda's `PATH`/`LD_LIBRARY_PATH`, which shadows the system `hsi` with conda's
own `krb5` libraries. Symptoms:

- `kinit: Unknown credential cache type while getting default ccache`
- `hsi` works before `module load python`, then fails after.

(`KRB5CCNAME` is not the lever here — it is unset; the breakage is library
shadowing from the module.)

### Fix: two shells, never run `hsi` with the module loaded

`hsi` is only needed to produce a directory listing; `hpss_inventory.py
--listing` parses a saved dump instead of calling `hsi`. So split the work:

**Shell 1 — clean env (system `hsi` + Kerberos; NO `module load`):**
```bash
kinit chulwoo@SDCC.BNL.GOV
klist                                   # confirm a valid ticket
DIR=/lhsm/lqcd-long-term/archive/RBC/qcddata/MDWF/2+1f/48nt96/IWASAKI/b2.13/ls24b+c2/M1.8/ms0.0362/mu0.00078/rhmc_H_R_G/archived
hsi -q ls -lR "$DIR" > qcddata_ls.txt   # the only hsi step
```

**Shell 2 — Python env (module + venv; NO `hsi` needed):**
```bash
module load python                      # 3.11+ (3.12 here); do this AFTER kinit, in its own shell
source .venv/bin/activate
python3 --version                       # must be >= 3.11 (register_ensemble.py imports tomllib)
```

## Prerequisites (one-time / per session)

- **Python venv** built with the loaded 3.12 (recreate if it was made with an
  older python): `rm -rf .venv && python3 -m venv .venv && source .venv/bin/activate && pip install -e .`
  (or just `pip install metacat-client`). No `--user` inside a venv.
- **`catalog.toml` has `[storage.bnl_hpss]`** (system = "hpss", the SDCC Globus
  UUID, `hsi`, root `/lhsm/lqcd-long-term/archive/RBC/qcddata/`). `RBC_UKQCD.toml`
  points at `storage = "bnl_hpss"`. Verify: `grep -A1 '\[storage.bnl_hpss\]' catalog.toml`.
- **MetaCat token** for register/declare (not needed for inventory):
  `bin/metacat_login.sh <fnal-services-username>` then `bin/check_auth.sh` (exit 0).
  Needs the `lqcd_write` role.

## The upload sequence (Shell 2, after the listing exists)

```bash
NAME=MDWF_2p1f_48nt96_IWASAKI_b2.13_ls24bpc2_M1.8_ms0.0362_mu0.00078

# 1. Register the ensemble (dry-run, then for real). Generates ensembles/$NAME.toml
python3 scripts/register_ensemble.py RBC_UKQCD.toml --dry-run
python3 scripts/register_ensemble.py RBC_UKQCD.toml

# 2. Inventory from the saved listing (no hsi call)
python3 scripts/hpss_inventory.py ensembles/$NAME.toml --listing qcddata_ls.txt

# 3. Build file records (offline + one catalog read)
python3 scripts/build_records.py ensembles/$NAME.toml

# 4. Declare (idempotent): small push first, then the rest
python3 scripts/declare_records.py work/$NAME/records.json --dry-run
python3 scripts/declare_records.py work/$NAME/records.json --limit 5
python3 scripts/declare_records.py work/$NAME/records.json

# 5. Round-trip check (exits 0 only when catalog == records.json)
python3 scripts/retrieve_records.py $NAME --diff work/$NAME/records.json
```

## Checkpoints

- After **step 3**: expect **221 `gauge_config`** records and **0 unmatched**
  (confirms the `ckpoint_lat.<traj>` regex matched every file).
- **Step 5** exits 0 only when every declared record matches `records.json`.

## Notes

- Remaining `TODO`s in `RBC_UKQCD.toml` (`code`, `tau0`, `save_interval`,
  `[observables]`) do **not** block registration — add later with
  `update_ensemble.py` + `declare_records.py --update-existing --dataset-only`.
- If you must stay in one shell, the alternative to the two-shell split is to
  stop conda's libs from shadowing the system ones (restore system `PATH`/
  `LD_LIBRARY_PATH` before `hsi`, or `module unload python`), but two shells is
  cleaner.
- Python < 3.11 fails with `ModuleNotFoundError: No module named 'tomllib'`
  because `register_ensemble.py` / `update_ensemble.py` import `tomllib`
  directly (no `tomli` fallback). Use 3.11+.
