"""SOURCE/CPU calendar decisions; callers supply protected workload bounds.

This module neither authenticates profiles nor implements runner admission,
leases, waiting, cancellation, cleanup, or deployment. The default bounds below
are proposals, including the benchmark's unqualified 360-minute job ceiling.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

UTC = timezone.utc
KINDS = frozenset({"pr", "pd", "benchmark"})
MAX_DAILY_SLOT_SECONDS = 22 * 3600 + 30 * 60


class PolicyError(ValueError):
    """The supplied clock/profile/budget cannot support a valid decision."""


@dataclass(frozen=True)
class WorkloadProfile:
    kind: str
    job_max_seconds: int


@dataclass(frozen=True)
class Overheads:
    preparation_seconds: int = 900
    cleanup_seconds: int = 600
    margin_seconds: int = 300


PROPOSED_PR = WorkloadProfile("pr", 60 * 60)
PROPOSED_PD = WorkloadProfile("pd", 170 * 60)
PROPOSED_BENCHMARK = WorkloadProfile("benchmark", 360 * 60)
PROPOSED_OVERHEADS = Overheads()


@dataclass(frozen=True)
class Decision:
    profile: str
    observed_utc: datetime
    earliest_start_utc: datetime
    expected_end_utc: datetime
    occupancy_seconds: int
    wait_reasons: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return self.earliest_start_utc == self.observed_utc

    def as_dict(self) -> dict:
        return {
            "profile": self.profile,
            "status": "ready" if self.ready else "wait",
            "observed_utc": self.observed_utc.isoformat(),
            "earliest_start_utc": self.earliest_start_utc.isoformat(),
            "expected_end_utc": self.expected_end_utc.isoformat(),
            "occupancy_seconds": self.occupancy_seconds,
            "wait_reasons": list(self.wait_reasons),
        }


def _positive_seconds(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise PolicyError(f"{name} must be a positive, finite integer number of seconds")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number <= 0 or number != number.to_integral_value():
            raise PolicyError(f"invalid {name}")
        return int(number)
    except (InvalidOperation, OverflowError) as exc:
        raise PolicyError(f"invalid {name}") from exc


def full_occupancy_seconds(profile: WorkloadProfile, overheads: Overheads) -> int:
    """Return the complete proposed envelope, rejecting impossible daily fits."""
    if (
        not isinstance(profile, WorkloadProfile)
        or not isinstance(profile.kind, str)
        or profile.kind not in KINDS
    ):
        raise PolicyError("unknown workload profile")
    if not isinstance(overheads, Overheads):
        raise PolicyError("unknown overhead budget")
    total = (
        _positive_seconds(profile.job_max_seconds, "job_max_seconds")
        + _positive_seconds(overheads.preparation_seconds, "preparation_seconds")
        + _positive_seconds(overheads.cleanup_seconds, "cleanup_seconds")
        + _positive_seconds(overheads.margin_seconds, "margin_seconds")
    )
    if total > MAX_DAILY_SLOT_SECONDS:
        raise PolicyError("complete occupancy exceeds the daily 22.5-hour Router-free slot")
    return total


def next_admission(
    now: datetime,
    profile: WorkloadProfile,
    overheads: Overheads = PROPOSED_OVERHEADS,
) -> Decision:
    """Find the earliest complete, non-overlapping interval using UTC windows.

    Occupancy and exclusions are half-open intervals. An envelope may end
    exactly at05:00, because its cleanup and margin are already included.
    A returned future time is advisory: re-evaluate on lock acquisition/start.
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise PolicyError("clock must be timezone-aware")
    observed = now.astimezone(UTC)
    seconds = full_occupancy_seconds(profile, overheads)
    candidate = observed
    reasons = []
    try:
        # At most three advances are needed with these daily/weekly windows;
        # retain a finite defensive bound rather than waiting in this module.
        for _ in range(32):
            end = candidate + timedelta(seconds=seconds)
            day = candidate.date()
            conflicts = []
            while day <= end.date():
                router_start = datetime.combine(day, time(5), UTC)
                router_end = datetime.combine(day, time(6, 30), UTC)
                if candidate < router_end and end > router_start:
                    conflicts.append((router_start, router_end, "router-reservation"))
                if profile.kind == "pd" and day.weekday() == 6:
                    pd_start = datetime.combine(day, time(7), UTC)
                    pd_end = datetime.combine(day, time(22, 35), UTC)
                    if candidate < pd_end and end > pd_start:
                        conflicts.append((pd_start, pd_end, "sunday-amd-pd-deferral"))
                day += timedelta(days=1)
            if not conflicts:
                return Decision(profile.kind, observed, candidate, end, seconds, tuple(reasons))
            _, candidate, reason = min(conflicts)
            if reason not in reasons:
                reasons.append(reason)
    except (OverflowError, ValueError) as exc:
        raise PolicyError("clock is outside the supported calendar range") from exc
    raise PolicyError("no complete slot found within the finite calendar search")
