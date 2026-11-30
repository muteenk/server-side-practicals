"""Interactive benchmark shell for the consistent-hashing reverse proxy.

    python client.py [--base-url http://127.0.0.1:9000]
    ulimit -n 10240   # raise first for high concurrency (macOS default is 256)

Commands (type `help` inside the shell). Add/remove backends in the proxy's own
`ADD <url>` / `REM <url>` prompt, then run `fetch` here to see what moved.
"""
import argparse
import asyncio
import random
import shlex
import statistics
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from uuid import uuid4

import aiohttp


@dataclass
class Result:
    user_id: str
    status: int          # 0 = transport error
    upstream: str | None
    cache: str | None
    latency: float       # seconds


async def seed_users(session, base_url, count, concurrency) -> list[str]:
    sem = asyncio.Semaphore(concurrency)
    user_ids: list[str] = []
    errors = 0

    async def one(i):
        nonlocal errors
        name = f"bench-{i}-{uuid4().hex[:8]}"
        async with sem:
            try:
                async with session.post(f"{base_url}/users/add",
                                        json={"username": name, "email": f"{name}@email.com"}) as r:
                    r.raise_for_status()
                    body = await r.json()
                    user_ids.append(body["data"]["user_id"])
            except Exception:
                errors += 1

    await asyncio.gather(*(one(i) for i in range(count)))
    if errors:
        print(f"  seed: {errors}/{count} inserts failed (SQLite write contention? lower --seed-concurrency)")
    return user_ids


async def fetch(session, base_url, user_id, sem) -> Result:
    async with sem:
        start = time.perf_counter()
        try:
            async with session.get(f"{base_url}/users/profile", headers={"x-user-id": user_id}) as r:
                await r.read()
                return Result(user_id, r.status, r.headers.get("X-Upstream"),
                              r.headers.get("X-Cache"), time.perf_counter() - start)
        except Exception:
            return Result(user_id, 0, None, None, time.perf_counter() - start)


def pick_users(user_ids, n, skew):
    """skew <= 0: uniform. skew > 0: Zipf-like (a few hot users), exposes hot-key imbalance."""
    if skew <= 0:
        return [random.choice(user_ids) for _ in range(n)]
    weights = [1 / (rank ** skew) for rank in range(1, len(user_ids) + 1)]
    return random.choices(user_ids, weights=weights, k=n)


def pct(sorted_vals, p):
    return sorted_vals[min(len(sorted_vals) - 1, int(len(sorted_vals) * p))]


def report(results: list[Result], wall: float, prev_map: dict[str, str]) -> dict[str, str]:
    """Print stats; return user -> backend map for this run."""
    ok = [r for r in results if r.status == 200]
    failed = len(results) - len(ok)
    print("\n================ RESULTS ================")
    print(f"requests: {len(results)}   ok: {len(ok)}   failed: {failed}   "
          f"wall: {wall:.2f}s   throughput: {len(results) / wall:.0f} req/s")
    if not ok:
        return {}

    lat = sorted(r.latency * 1000 for r in ok)
    print(f"latency ms: p50={pct(lat, .50):.1f}  p95={pct(lat, .95):.1f}  "
          f"p99={pct(lat, .99):.1f}  max={lat[-1]:.1f}")

    # -- load distribution across backends --
    by_backend = Counter(r.upstream for r in ok)
    total = len(ok)
    ideal = total / len(by_backend)
    print("\nLoad distribution (requests per backend):")
    for backend, cnt in sorted(by_backend.items(), key=lambda kv: str(kv[0])):
        bar = "#" * int(40 * cnt / max(by_backend.values()))
        print(f"  {str(backend):<26} {cnt:>6}  {cnt / total:6.1%}  {bar}")
    counts = list(by_backend.values())
    cv = statistics.pstdev(counts) / statistics.mean(counts) if len(counts) > 1 else 0.0
    print(f"  max/min = {max(counts) / min(counts):.2f}   "
          f"std-dev/mean (CV) = {cv:.3f}   ideal/backend = {ideal:.0f}")

    # -- affinity: every user should map to exactly one backend --
    user_backends: dict[str, set] = defaultdict(set)
    for r in ok:
        user_backends[r.user_id].add(r.upstream)
    moved = {u: b for u, b in user_backends.items() if len(b) > 1}
    print(f"\nAffinity: {len(user_backends) - len(moved)}/{len(user_backends)} users "
          f"always hit one backend; {len(moved)} hit multiple")

    # -- remapping vs. previous fetch (what add/remove server did to the ring) --
    cur_map = {u: Counter(r.upstream for r in ok if r.user_id == u).most_common(1)[0][0]
               for u in user_backends} if len(user_backends) <= 5000 else {
        u: next(iter(b)) for u, b in user_backends.items()}
    common = [u for u in cur_map if u in prev_map]
    if common:
        moved_n = sum(1 for u in common if cur_map[u] != prev_map[u])
        print(f"\nRemapped since previous fetch: {moved_n}/{len(common)} users "
              f"({moved_n / len(common):.1%}) now served by a different backend")
        gained = Counter(cur_map[u] for u in common if cur_map[u] != prev_map[u])
        lost = Counter(prev_map[u] for u in common if cur_map[u] != prev_map[u])
        for b in sorted(set(gained) | set(lost), key=str):
            print(f"  {str(b):<26} +{gained[b]:<5} -{lost[b]}")
    else:
        print("\nRemapped: no previous fetch to compare against (this run is the baseline)")

    # -- cache behaviour: ideal = one MISS per unique user (first touch), rest HIT --
    hits = sum(1 for r in ok if r.cache == "HIT")
    misses = sum(1 for r in ok if r.cache == "MISS")
    unique = len(user_backends)
    best_hits = total - unique
    print(f"\nCache: HIT={hits}  MISS={misses}   hit-rate={hits / total:.1%}   "
          f"(ceiling with perfect affinity on a cold cache: {best_hits / total:.1%})")
    print("  note: backend caches persist between runs, so re-runs on warm servers read higher.")

    errs = Counter(r.status for r in results if r.status != 200)
    if errs:
        print(f"\nNon-200: {dict(errs)}  (status 0 = connection error / timeout)")
    return cur_map


async def run_with_session(args, fn):
    connector = aiohttp.TCPConnector(limit=max(args.concurrency, 1))
    async with aiohttp.ClientSession(connector=connector,
                                     timeout=aiohttp.ClientTimeout(total=30)) as session:
        return await fn(session)


async def do_seed(base_url, args, state):
    async def go(session):
        t0 = time.perf_counter()
        ids = await seed_users(session, base_url, args.count, args.concurrency)
        print(f"  seeded {len(ids)} users in {time.perf_counter() - t0:.2f}s")
        return ids
    state["users"].extend(await run_with_session(args, go))
    print(f"  total users known: {len(state['users'])}")


async def do_fetch(base_url, args, state):
    users = state["users"]
    if not users:
        print("  no users yet; run `seed` first")
        return
    targets = pick_users(users, args.requests, args.skew)

    async def go(session):
        sem = asyncio.Semaphore(args.concurrency)
        t0 = time.perf_counter()
        res = await asyncio.gather(*(fetch(session, base_url, u, sem) for u in targets))
        return res, time.perf_counter() - t0
    results, wall = await run_with_session(args, go)
    new_map = report(results, wall, {} if args.fresh else state["map"])
    if new_map:
        state["map"].update(new_map)


def build_parsers():
    def p(name, **kw):
        return argparse.ArgumentParser(prog=name, add_help=False, exit_on_error=False, **kw)
    seed = p("seed")
    seed.add_argument("count", type=int, nargs="?", default=1000)
    seed.add_argument("-c", "--concurrency", type=int, default=50)
    fetch_p = p("fetch")
    fetch_p.add_argument("requests", type=int, nargs="?", default=10000)
    fetch_p.add_argument("-c", "--concurrency", type=int, default=200)
    fetch_p.add_argument("--skew", type=float, default=0.0, help="Zipf exponent; 0 = uniform")
    fetch_p.add_argument("--fresh", action="store_true", help="ignore previous mapping (no remap diff)")
    return {"seed": seed, "fetch": fetch_p}


HELP = """commands:
  seed [N] [-c CONC]                 create N users via the proxy (default 1000, conc 50)
  fetch [N] [-c CONC] [--skew S] [--fresh]
                                     N concurrent GETs (default 10000, conc 200); compares
                                     user->backend mapping with the previous fetch
  users                              how many users are known
  forget                             drop remembered users and mapping
  reset-map                          drop only the mapping baseline
  url [BASE_URL]                     show / change proxy URL
  help | quit"""


def shell(base_url: str):
    parsers = build_parsers()
    state = {"users": [], "map": {}}
    print(HELP)
    while True:
        try:
            line = input(f"bench[{len(state['users'])} users]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        cmd, *rest = shlex.split(line)
        try:
            if cmd in ("quit", "exit", "q"):
                return
            elif cmd in ("help", "h", "?"):
                print(HELP)
            elif cmd == "users":
                print(f"  {len(state['users'])} users, {len(state['map'])} in mapping baseline")
            elif cmd == "forget":
                state["users"].clear(); state["map"].clear(); print("  cleared")
            elif cmd == "reset-map":
                state["map"].clear(); print("  mapping baseline cleared")
            elif cmd == "url":
                if rest:
                    base_url = rest[0].rstrip("/")
                print(f"  {base_url}")
            elif cmd in ("seed", "s"):
                asyncio.run(do_seed(base_url, parsers["seed"].parse_args(rest), state))
            elif cmd in ("fetch", "f", "bench"):
                asyncio.run(do_fetch(base_url, parsers["fetch"].parse_args(rest), state))
            else:
                print(f"  unknown command: {cmd} (try `help`)")
        except (argparse.ArgumentError, SystemExit) as e:
            print(f"  bad arguments: {e}")
        except KeyboardInterrupt:
            print("\n  interrupted")
        except Exception as e:
            print(f"  error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Consistent-hashing benchmark shell")
    ap.add_argument("--base-url", default="http://127.0.0.1:9000")
    shell(ap.parse_args().base_url.rstrip("/"))
