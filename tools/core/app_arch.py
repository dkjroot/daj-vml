"""Verified pure Elm-style `update` / `view` / `accessibility_tree` platform architecture (`platform.md` §§3, 4.1, 4.2)."""

from dataclasses import replace

from core_check import validate, validate_rule
from domain_core import Checker, typed_domain
from domain_library import SHARED, function as parse_domain_fn
from domain_proof import Proof, verify as verify_domain_fn
from library_io import read
from one_wasm import Image
from parser import parse


ARCH_TYPES = """
# ReleaseMode: 0 = propose only, 1 = submit immediately on marker drop
type ReleaseMode = u8 valid it <= 1
# EventKind: 0 = drag_move, 1 = marker_release, 2 = confirm_click, 3 = broker_ack
type EventKind = u8 valid it <= 3
# PresentationMode: 0 = pointer, 1 = keyboard, 2 = screen_reader, 3 = reduced_motion
type PresentationMode = u8 valid it <= 3

type AppModel = {
  proposed_pct: Percent,
  committed_pct: Percent,
  dragging: bool,
  submitted: bool,
  broker_confirmed: bool,
  release_mode: ReleaseMode
} valid (broker_confirmed => not submitted)

type AppEvent = {
  kind: EventKind,
  target_pct: Percent
} valid true

type UpdateOut = {
  proposed_pct: Percent,
  committed_pct: Percent,
  dragging: bool,
  submitted: bool,
  broker_confirmed: bool,
  release_mode: ReleaseMode,
  emit_submit: bool
} valid (emit_submit => submitted and not broker_confirmed)

type SceneA11y = {
  visual_pct: Percent,
  visual_pending: bool,
  a11y_pct: Percent,
  a11y_pending: bool,
  accepted_badge: bool,
  anim_ms: u32
} valid (visual_pending == a11y_pending) and (u8(visual_pct) == u8(a11y_pct))
"""

ARCH_UPDATE_SRC = """@shared
@guaranteed
fn app_update(m: AppModel, e: AppEvent) -> r: UpdateOut
  # Platform §3 rule 1: releasing a marker in 'propose' mode (0) NEVER emits a submit command!
  post u8(e.kind) == 1 and u8(m.release_mode) == 0 => not r.emit_submit
  # Platform §3 rule 2: any submitted order not yet confirmed by the broker remains pending (`r.submitted`)!
  post m.submitted and u8(e.kind) != 3 => r.submitted and not r.broker_confirmed
  # Platform §4.1 rule: only a broker_ack event (kind == 3) on a submitted order can mark broker_confirmed!
  post u8(e.kind) != 3 and not m.broker_confirmed => not r.broker_confirmed
{
  let k: u8 = u8(e.kind);
  if k == 0 {
    {
      proposed_pct: e.target_pct,
      committed_pct: m.committed_pct,
      dragging: true,
      submitted: m.submitted,
      broker_confirmed: m.broker_confirmed,
      release_mode: m.release_mode,
      emit_submit: false
    }
  } else {
    if k == 1 {
      if u8(m.release_mode) == 1 and not m.submitted {
        {
          proposed_pct: m.proposed_pct,
          committed_pct: m.committed_pct,
          dragging: false,
          submitted: true,
          broker_confirmed: false,
          release_mode: m.release_mode,
          emit_submit: true
        }
      } else {
        {
          proposed_pct: m.proposed_pct,
          committed_pct: m.committed_pct,
          dragging: false,
          submitted: m.submitted,
          broker_confirmed: m.broker_confirmed,
          release_mode: m.release_mode,
          emit_submit: false
        }
      }
    } else {
      if k == 2 {
        if not m.submitted {
          {
            proposed_pct: m.proposed_pct,
            committed_pct: m.committed_pct,
            dragging: false,
            submitted: true,
            broker_confirmed: false,
            release_mode: m.release_mode,
            emit_submit: true
          }
        } else {
          {
            proposed_pct: m.proposed_pct,
            committed_pct: m.committed_pct,
            dragging: m.dragging,
            submitted: true,
            broker_confirmed: false,
            release_mode: m.release_mode,
            emit_submit: false
          }
        }
      } else {
        if m.submitted {
          {
            proposed_pct: m.proposed_pct,
            committed_pct: m.proposed_pct,
            dragging: false,
            submitted: false,
            broker_confirmed: true,
            release_mode: m.release_mode,
            emit_submit: false
          }
        } else {
          {
            proposed_pct: m.proposed_pct,
            committed_pct: m.committed_pct,
            dragging: m.dragging,
            submitted: m.submitted,
            broker_confirmed: m.broker_confirmed,
            release_mode: m.release_mode,
            emit_submit: false
          }
        }
      }
    }
  }
}
"""

ARCH_VIEW_SRC = """@shared
@guaranteed
fn app_view(m: AppModel, mode: PresentationMode) -> r: SceneA11y
  # Platform §4.2 rule 1: every pending (submitted & unconfirmed) change is perceptible in BOTH visual scene and accessibility tree across ALL modes!
  post r.a11y_pending == m.submitted and r.visual_pending == m.submitted
  # Platform §4.2 rule 2: reduced-motion mode (3) and screen-reader mode (2) disable landing animation motion (`anim_ms == 0`)!
  post (u8(mode) == 3 or u8(mode) == 2) => r.anim_ms == 0
  # Platform §4.1 rule 3: view can NEVER mark an unconfirmed submission as accepted (`accepted_badge == m.broker_confirmed`)!
  post r.accepted_badge == m.broker_confirmed
{
  let motion_ms: u32 = if u8(mode) >= 2 { 0 } else { if m.dragging { 0 } else { 140 } };
  {
    visual_pct: m.proposed_pct,
    visual_pending: m.submitted,
    a11y_pct: m.proposed_pct,
    a11y_pending: m.submitted,
    accepted_badge: m.broker_confirmed,
    anim_ms: motion_ms
  }
}
"""


def build_verified_mv_architecture() -> dict:
    """Verify and compile `app_update` and `app_view` to `daj.one` Wasm."""
    types = {}
    for node in parse(read(SHARED), fragment="types", domain=True).children:
        t = typed_domain(node, types)
        validate_rule(t, types)
        types[t.name] = t
    for node in parse(ARCH_TYPES, fragment="types", domain=True).children:
        t = typed_domain(node, types)
        validate_rule(t, types)
        Proof(types, 5000).check_type(t)
        types[t.name] = t

    functions = {}
    headers = {}
    records = {}
    proofs = {}
    for src in (ARCH_UPDATE_SRC, ARCH_VIEW_SRC):
        fn_node = parse_domain_fn(src, body=True)
        chk = Checker(types, headers)
        fn = chk.function(fn_node)
        used = {k: headers[k] for k in chk.calls}
        validate(fn, types, used)
        proofs[fn.name] = verify_domain_fn(fn, types, used, 5000, implementations=functions)
        functions[fn.name] = fn
        headers[fn.name] = replace(fn, body=None)
        records[fn.name] = {"replacement": None}

    shim = type("_ArchCat", (), {
        "types": types, "functions": functions, "records": records, "snapshot": "mv-arch-v1",
    })()
    return {
        "catalogue": shim,
        "proofs": proofs,
        "update_wasm": Image(shim, "app_update"),
        "view_wasm": Image(shim, "app_view"),
    }
