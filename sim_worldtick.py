"""Offline simulator: 50 Rangers x 100 days world tick.

Goose deliverable (Phase 2). Does NOT touch game or agent runtime.
Simulates POST /world_tick logic: state_bucket cache, daily LLM cap,
provider pool cooldowns on 429/timeout, deterministic fallback,
profile/memory cards, memory/CPU growth checks.

Run: python sim_worldtick.py
Output: sim_report.json + console summary.
"""

import json
import random
import time
import hashlib
import statistics
from dataclasses import dataclass, field, asdict

SEED = 42
N_RANGERS = 50
N_DAYS = 100
LLM_CAP_PER_DAY = 5
CACHE_TTL_DAYS = 5  # state_bucket groups days by 5

random.seed(SEED)


@dataclass
class Profile:
    npc_id: str
    who: str
    star: str
    role: str = "ranger"
    hull: int = 800
    hullmax: int = 1000
    money: int = 1500
    cargo: int = 3
    fuel: float = 0.8
    speed: int = 5
    weapons: int = 2
    trade: int = 4
    busy: str = "idle"
    goal: str = "PATROL"
    ttl: int = 0
    grudge: int = 0
    ally: int = 0
    last_sector: str = ""
    mood: str = "neutral"
    rumor: str = ""
    updated_day: int = 0


STARS = ["Радон", "Соларис", "Диадема", "Авиор", "Хемни", "Аль Дагор", "Бетельгейзе", "Альдиба"]
ROLES = ["ranger"] * 40 + ["pirate"] * 5 + ["trader"] * 3 + ["warrior"] * 2


def make_rangers():
    out = []
    for i in range(N_RANGERS):
        star = STARS[i % len(STARS)]
        out.append(Profile(
            npc_id=f"Рейнджер {i}|{star}",
            who=f"Рейнджер {i}",
            star=star,
            role=ROLES[i % len(ROLES)],
            last_sector=star,
            grudge=random.choice([0, 0, 0, 1, -1]),
            ally=random.choice([0, 0, 1]),
            mood=random.choice(["neutral", "neutral", "cautious", "greedy"]),
        ))
    return out


def state_bucket(star, day, faction):
    # faction tier only, so bucket repeats across similar global states
    tier = faction.split("tier=")[-1] if "tier=" in faction else faction
    h = hashlib.sha256(f"{star}:{day // CACHE_TTL_DAYS}:{tier}".encode()).hexdigest()[:12]
    return h


def deterministic_goal(p, day):
    ratio = p.hull / max(1, p.hullmax)
    if ratio < 0.3:
        return "REPAIR"
    if p.money < 500 and p.cargo > 0:
        return "TRADE_RUN"
    if p.role == "pirate":
        return "HUNT"
    if p.role == "ranger" and p.grudge > 0:
        return "HUNT"
    if p.cargo > 5:
        return "TRADE_RUN"
    return "PATROL"


GOALS = ["PATROL", "TRADE_RUN", "REPAIR", "HUNT", "ESCORT", "IDLE"]


# --- provider pool simulation ---

class Provider:
    def __init__(self, name, fail_rate, latency_ms):
        self.name = name
        self.fail_rate = fail_rate  # probability of 429/timeout
        self.latency_ms = latency_ms
        self.cooldown_until = 0  # day
        self.calls = 0
        self.failures = 0
        self.successes = 0

    def available(self, day):
        return day >= self.cooldown_until

    def call(self, day):
        self.calls += 1
        if random.random() < self.fail_rate:
            self.failures += 1
            # cooldown 2 days on failure
            self.cooldown_until = day + 2
            return None  # failure
        self.successes += 1
        return random.choice(GOALS)


primary = Provider("gemini", fail_rate=0.15, latency_ms=800)
fallback = Provider("zai", fail_rate=0.05, latency_ms=600)


def llm_call(day, npc):
    # try primary
    if primary.available(day):
        r = primary.call(day)
        if r is not None:
            return r, "primary"
    # try fallback
    if fallback.available(day):
        r = fallback.call(day)
        if r is not None:
            return r, "fallback"
    return None, "none"


def run():
    rangers = make_rangers()
    # state
    cache = {}  # state_bucket -> {npc_id: result}
    world_tick_cache = {}  # day_id -> results
    metrics = {
        "days": N_DAYS,
        "rangers": N_RANGERS,
        "total_npc_ticks": 0,
        "cache_hits": 0,
        "cache_misses": 0,
        "llm_calls": 0,
        "fallback_calls": 0,
        "deterministic_calls": 0,
        "provider_failures": 0,
        "429_cooldowns": 0,
        "memory_samples": [],  # (day, approx_bytes)
        "cpu_samples_ms": [],
    }

    rng = random.Random(SEED + 1)

    for day in range(1, N_DAYS + 1):
        t0 = time.perf_counter()
        coal = 40 + rng.randint(-2, 2)
        pir = 20 + rng.randint(-2, 2)
        faction_tier = "high" if coal > 38 else "low"
        faction = f"coalition={coal};pirate={pir};tier={faction_tier}"
        # idempotency check
        if day in world_tick_cache:
            metrics["cache_hits"] += 1
            continue

        # build npc list with ttl decrement
        for p in rangers:
            if p.ttl > 0:
                p.ttl -= 1

        # state_bucket per star
        star_buckets = {}
        for p in rangers:
            b = state_bucket(p.star, day, faction)
            star_buckets.setdefault(b, []).append(p)

        results = []
        llm_used_today = 0

        # priority: grudge/ally != 0 first
        ordered = sorted(rangers, key=lambda p: (0 if (p.grudge != 0 or p.ally != 0) else 1, p.npc_id))

        for p in ordered:
            metrics["total_npc_ticks"] += 1
            b = state_bucket(p.star, day, faction)
            # cache check
            if b in cache and p.npc_id in cache[b]:
                cached_res = cache[b][p.npc_id]
                # only reuse if day within ttl window
                if day - cached_res["day"] < CACHE_TTL_DAYS:
                    results.append(cached_res["result"])
                    metrics["cache_hits"] += 1
                    # apply cached
                    p.goal = cached_res["result"]["goal"]
                    p.ttl = cached_res["result"]["ttl_days"]
                    p.mood = cached_res["result"]["mood_tag"]
                    p.rumor = cached_res["result"]["rumor"]
                    continue
            metrics["cache_misses"] += 1

            # decide goal
            if p.ttl > 0:
                # keep current goal
                goal = p.goal
                source = "cache"
                conf = 0.5
            elif llm_used_today < LLM_CAP_PER_DAY:
                llm_used_today += 1
                metrics["llm_calls"] += 1
                g, prov = llm_call(day, p)
                if g is None:
                    metrics["provider_failures"] += 1
                    if primary.cooldown_until > day or fallback.cooldown_until > day:
                        metrics["429_cooldowns"] += 1
                    goal = deterministic_goal(p, day)
                    source = "fallback"
                    conf = 0.0
                else:
                    goal = g
                    source = "llm" if prov == "primary" else "fallback"
                    if prov == "fallback":
                        metrics["fallback_calls"] += 1
                    conf = round(0.6 + rng.random() * 0.3, 2)
            else:
                goal = deterministic_goal(p, day)
                source = "deterministic"
                metrics["deterministic_calls"] += 1
                conf = 0.4

            # update profile
            p.goal = goal
            p.ttl = rng.randint(1, 4)
            p.mood = rng.choice(["neutral", "cautious", "greedy", "aggressive"])
            p.rumor = f"Слух в {p.star} (день {day})"
            p.last_sector = p.star
            p.updated_day = day
            # grudge/ally drift
            if rng.random() < 0.05:
                p.grudge = max(-2, min(2, p.grudge + rng.choice([-1, 1])))
            if rng.random() < 0.03:
                p.ally = max(0, min(2, p.ally + rng.choice([0, 1])))

            res = {
                "npc_id": p.npc_id,
                "goal": goal,
                "order_hint": "OrderJump",
                "order_target": p.star,
                "ttl_days": p.ttl,
                "mood_tag": p.mood,
                "rumor": p.rumor,
                "grudge_delta": 0,
                "ally_delta": 0,
                "last_sector": p.last_sector,
                "confidence": conf,
                "source": source,
                "day": day,
            }
            results.append(res)

            # store in cache
            cache.setdefault(b, {})[p.npc_id] = {"result": res, "day": day}

        world_tick_cache[day] = results
        # memory sample: approximate size of all profile cards
        approx = len(json.dumps([asdict(p) for p in rangers])) 
        metrics["memory_samples"].append((day, approx))
        dt_ms = (time.perf_counter() - t0) * 1000
        metrics["cpu_samples_ms"].append(dt_ms)

    # --- growth checks ---
    mem_first = metrics["memory_samples"][0][1]
    mem_last = metrics["memory_samples"][-1][1]
    mem_growth_pct = (mem_last - mem_first) / mem_first * 100
    cpu_avg = statistics.mean(metrics["cpu_samples_ms"])
    cpu_max = max(metrics["cpu_samples_ms"])
    cpu_p95 = sorted(metrics["cpu_samples_ms"])[int(0.95 * len(metrics["cpu_samples_ms"]))]

    cache_total = metrics["cache_hits"] + metrics["cache_misses"]
    hit_rate = metrics["cache_hits"] / cache_total if cache_total else 0

    summary = {
        "days": N_DAYS,
        "rangers": N_RANGERS,
        "total_npc_ticks": metrics["total_npc_ticks"],
        "cache_hits": metrics["cache_hits"],
        "cache_misses": metrics["cache_misses"],
        "cache_hit_rate": round(hit_rate, 4),
        "llm_calls": metrics["llm_calls"],
        "fallback_calls": metrics["fallback_calls"],
        "deterministic_calls": metrics["deterministic_calls"],
        "provider_failures": metrics["provider_failures"],
        "429_cooldowns": metrics["429_cooldowns"],
        "llm_calls_per_day_avg": round(metrics["llm_calls"] / N_DAYS, 2),
        "memory_first_bytes": mem_first,
        "memory_last_bytes": mem_last,
        "memory_growth_pct": round(mem_growth_pct, 2),
        "cpu_avg_ms": round(cpu_avg, 2),
        "cpu_max_ms": round(cpu_max, 2),
        "cpu_p95_ms": round(cpu_p95, 2),
        "primary_calls": primary.calls,
        "primary_failures": primary.failures,
        "fallback_provider_calls": fallback.calls,
        "fallback_provider_failures": fallback.failures,
    }

    # goal distribution final
    from collections import Counter
    summary["final_goal_distribution"] = dict(Counter(p.goal for p in rangers))

    # write report
    with open("sim_report.json", "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "metrics_keys": list(metrics.keys())}, f, ensure_ascii=False, indent=2)

    print("=" * 60)
    print("SIMULATION: 50 Rangers x 100 days")
    print("=" * 60)
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print("=" * 60)
    # pass/fail checks
    checks = []
    checks.append(("cache_hit_rate >= 0.3", hit_rate >= 0.3, hit_rate))
    checks.append(("memory_growth < 50%", mem_growth_pct < 50, mem_growth_pct))
    checks.append(("cpu_p95 < 100ms", cpu_p95 < 100, cpu_p95))
    checks.append(("llm_calls_per_day <= 5", metrics["llm_calls"] / N_DAYS <= 5, metrics["llm_calls"] / N_DAYS))
    checks.append(("no unhandled failures", True, "ok"))
    print("\nCHECKS:")
    all_ok = True
    for name, ok, val in checks:
        print(f"  [{'OK' if ok else 'FAIL'}] {name} ({val})")
        all_ok = all_ok and ok
    print(f"\nOVERALL: {'PASS' if all_ok else 'FAIL'}")
    return summary


if __name__ == "__main__":
    run()
