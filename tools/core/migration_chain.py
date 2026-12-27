"""Composable multi-version SQLite schema migration chains (`v1 -> v2 -> v3`, `platform.md` §§5.4, 11.5)."""

from contextlib import closing
from pathlib import Path
import sqlite3

from migration import MigrationPlan
from tree import At, Diagnostic


class MigrationChain:
    """Validates a linear sequence of Z3-proved `MigrationPlan`s (`v1 -> v2 -> ... -> vK`) and routes any pinned DB to `HEAD`."""

    def __init__(self, plans: list[MigrationPlan]):
        if not plans:
            raise Diagnostic("MIGRATE", At(1, 1), "migration chain requires at least one verified MigrationPlan")
        seen_pins: set[str] = {plans[0].old_plan.pin}
        for idx, p in enumerate(plans):
            if idx > 0 and p.old_plan.pin != plans[idx - 1].new_plan.pin:
                raise Diagnostic(
                    "E-CHAIN-DISCONNECTED",
                    At(1, 1),
                    f"migration step {idx} expects old pin {p.old_plan.pin[:12]}, "
                    f"but step {idx - 1} produced {plans[idx - 1].new_plan.pin[:12]}",
                )
            if p.new_plan.pin in seen_pins:
                raise Diagnostic("E-CHAIN-CYCLE", At(1, 1),
                                 f"migration chain contains a layout pin cycle at step {idx}")
            seen_pins.add(p.new_plan.pin)
        self.plans = tuple(plans)

    @property
    def head_pin(self) -> str:
        return self.plans[-1].new_plan.pin

    def route_from_pin(self, current_pin: str) -> tuple[MigrationPlan, ...]:
        if current_pin == self.head_pin:
            return ()
        for idx, p in enumerate(self.plans):
            if p.old_plan.pin == current_pin:
                return self.plans[idx:]
        raise Diagnostic("E-UNKNOWN-PIN", At(1, 1),
                         f"database pin {current_pin[:12]} is not on this verified migration chain")

    def upgrade_to_head(self, db_path: Path, *, legacy: dict | None = None, wasm: bool = True) -> dict:
        with closing(sqlite3.connect(db_path)) as db:
            has_meta = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='__daj_layout'"
            ).fetchone()
            cur_pin = None
            if has_meta:
                row = db.execute("SELECT pin FROM __daj_layout").fetchone()
                cur_pin = row[0] if row else None

        if cur_pin is None:
            # Legacy unpinned database starts from step 0 if `legacy` matches `plans[0].old_plan.pin`
            steps = self.plans
        else:
            steps = self.route_from_pin(cur_pin)

        applied_steps = []
        for idx, step in enumerate(steps):
            rep = step.apply(db_path, legacy=(legacy if idx == 0 and cur_pin is None else None), wasm=wasm)
            applied_steps.append({
                "via": step.decl.via,
                "from_pin": step.old_plan.pin,
                "to_pin": step.new_plan.pin,
                "migrated_rows": rep["migrated_rows"],
            })

        return {
            "steps_executed": len(applied_steps),
            "final_pin": self.head_pin,
            "steps": applied_steps,
        }
