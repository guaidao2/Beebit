from __future__ import annotations

import json
import random
import sys

from beebit.dispatcher.config import WorkerConfig, resolve_mock_behavior
from beebit.dispatcher.workers.base import DriverResult, SeedSessionDriver
from beebit.dispatcher.workers.health import HealthResult

_SCRIPT = """
import json,random,sys,time

try:
    cfg=json.loads(sys.argv[1])
    prompt=json.loads(sys.argv[2])
    phase=prompt["phase"]
    phase_cfg=cfg[phase]
except Exception as exc:
    print(f"mock setup failed: {exc}", file=sys.stderr)
    raise SystemExit(1)
delay=phase_cfg["delay"]
time.sleep(random.uniform(delay["min"],delay["max"]))

weights=dict(phase_cfg["outcomes"])
if phase=="decide":
    fact_ids=prompt.get("fact_ids") or []
    open_steps=prompt.get("open_steps") or []
    if not fact_ids:
        weights.pop("complete",None)
        weights.pop("step",None)
    if not open_steps:
        weights.pop("noop",None)
choices=[(name,weight) for name,weight in weights.items() if weight>0]
if not choices:
    print(f"mock {phase} has no legal outcomes for prompt context", file=sys.stderr)
    raise SystemExit(2)

def _rule_matches(rule, prompt):
    fact_ids = prompt.get("fact_ids") or []
    open_steps = prompt.get("open_steps") or []
    for key,count in (("fact_ids",len(fact_ids)),("open_steps",len(open_steps))):
        if key+"_gte" in rule and count < rule[key+"_gte"]:
            return False
        if key+"_lte" in rule and count > rule[key+"_lte"]:
            return False
    if "open_steps_empty" in rule and (len(open_steps)==0)!=rule["open_steps_empty"]:
        return False
    return True

rules = phase_cfg.get("rules") or []
forced = None
for rule in rules:
    if _rule_matches(rule, prompt):
        forced = rule["force"]
        break

if forced is not None:
    outcome = forced
else:
    pick=random.uniform(0,sum(weight for _,weight in choices))
    total=0
    outcome=choices[-1][0]
    for name,weight in choices:
        total+=weight
        if pick<=total:
            outcome=name
            break

if phase=="healthcheck":
    raise SystemExit(0 if outcome=="ok" else 1)
if outcome=="command_fail":
    print(f"mock {phase} command failed", file=sys.stderr)
    raise SystemExit(1)
if outcome=="invalid_json":
    print("{invalid json")
    raise SystemExit(0)

if phase=="decide":
    fact_ids=prompt.get("fact_ids") or []
    goal_ids=prompt.get("goal_ids") or []
    max_steps=prompt.get("max_steps",3)
    if outcome=="complete":
        if not goal_ids:
            goal_ids=["g001"]
        print(json.dumps({"accepted":True,"data":{"complete":{"goal_id":goal_ids[0],"from":[random.choice(fact_ids)],"description":"mock complete from "+random.choice(fact_ids)}}}, ensure_ascii=False))
    elif outcome=="step":
        count=max(1,max_steps)
        steps=[]
        for idx in range(count):
            fi=[random.choice(fact_ids)] if fact_ids else []
            steps.append({"from":fi,"description":f"mock step {idx+1} from {fi[0] if fi else 'none'}","goal_id":goal_ids[0] if goal_ids else None,"priority":0})
        print(json.dumps({"accepted":True,"data":{"steps":steps}}, ensure_ascii=False))
    elif outcome=="noop":
        print(json.dumps({"accepted":True,"data":{}}, ensure_ascii=False))
    elif outcome=="rejected":
        print(json.dumps({"accepted":False,"reason":"mock_rejected"}, ensure_ascii=False))
    else:
        print(json.dumps({"accepted":True,"data":{"complete":{"description":"mock invalid payload"}}}, ensure_ascii=False))
    raise SystemExit(0)

step_id=prompt.get("step_id") or phase
if outcome=="fact":
    print(json.dumps({"accepted":True,"data":{"description":f"mock fact for {step_id}"}}, ensure_ascii=False))
elif outcome=="finding_fact":
    print(json.dumps({"accepted":True,"data":{"description":f"mock finding fact for {step_id}","findings":[{"title":f"Mock finding {step_id}","description":f"mock finding from {step_id}","severity":"high","kind":"mock","data":{"step_id":step_id}}]}}, ensure_ascii=False))
elif outcome=="rejected":
    print(json.dumps({"accepted":False,"reason":"mock_rejected"}, ensure_ascii=False))
else:
    print(json.dumps({"accepted":True,"data":{}}, ensure_ascii=False))
""".strip()


class MockDriver(SeedSessionDriver):
    type_name = "mock"

    @staticmethod
    def _argv(worker: WorkerConfig, prompt: str) -> list[str]:
        behavior = resolve_mock_behavior(worker.name, worker.env)
        return [sys.executable, "-c", _SCRIPT, json.dumps(behavior, ensure_ascii=False), prompt]

    def check_health(self, worker: WorkerConfig, *, timeout: float) -> HealthResult:
        outcomes = resolve_mock_behavior(worker.name, worker.env)["healthcheck"]["outcomes"]
        ok = random.random() < outcomes.get("ok", 0.0)
        return HealthResult(ok=ok, status=200 if ok else 503, detail="" if ok else "mock healthcheck fail")

    def describe_health(self, worker: WorkerConfig) -> str:
        return "mock in-process healthcheck"

    def build_execute(self, worker: WorkerConfig, prompt: str, session: str | None) -> DriverResult:
        return DriverResult(argv=self._argv(worker, prompt), session=session)

    def build_conclude(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        return self._argv(worker, prompt)
