"""Grade a frozen schedule with either whole-arm or per-contract stopping."""

from collections import Counter

from . import screen
from .evidence import Incomplete

TARGETS = {(screen.CONTRACTS[0], False), (screen.CONTRACTS[1], False), (screen.CONTRACTS[2], True)}


def grade_prefix(cohort, baseline, grades, *, contracts=screen.CONTRACTS):
    counts = Counter()
    agreements = Counter()
    paired = Counter()
    outcome = "pending"
    if len(baseline) != len(cohort) or len(grades) > len(cohort):
        raise Incomplete("invalid judge screen grade count")
    for case, grade, prior in zip(cohort, grades, baseline, strict=False):
        if outcome != "pending":
            raise Incomplete("judge screen acquired past a decisive stop")
        key = case.contract, case.label
        counts[key] += 1
        if type(grade) is not bool:
            outcome = "invalid_grade"
            continue
        agreements[key] += grade is case.label
        paired[key] += prior is case.label
        if counts[key] - agreements[key] == 2:
            outcome = "eliminated"
    strata = [(contract, label) for contract in contracts for label in (False, True)]
    if outcome == "pending" and len(grades) == len(cohort):
        survivor = all(agreements[k] >= 4 and agreements[k] >= paired[k] + (k in TARGETS) for k in strata)
        outcome = "survives" if survivor else "eliminated"
    return {"outcome": outcome, "classes": [
        {"contract": k[0], "reference_passed": k[1], "scheduled": screen.CASES_PER_CLASS,
         "observed": counts[k], "correct": agreements[k], "paired_baseline_correct": paired[k]}
        for k in strata
    ]}


class ArmProgress:
    """One deterministic grader for both serial acquisition and detached replay."""

    def __init__(self, cohort, baseline, *, independent):
        self.independent = independent
        self.keys = [case.contract if independent else None for case in cohort]
        self.groups = {}
        self.skipped = set()
        for key, case, prior in zip(self.keys, cohort, baseline, strict=True):
            selected, paired, grades = self.groups.setdefault(key, ([], [], []))
            selected.append(case)
            paired.append(prior)
        self.verdicts = {key: self._grade(key) for key in self.groups}

    def _grade(self, key):
        scope = (key,) if self.independent else screen.CONTRACTS
        return grade_prefix(*self.groups[key], contracts=scope)

    def pending(self, index):
        return index not in self.skipped and self.verdicts[self.keys[index]]["outcome"] == "pending"

    def skip_acquired(self, indices):
        self.skipped.update(indices)

    def quarantine(self, contract):
        if self.verdicts[contract]["outcome"] != "pending":
            raise Incomplete("judge screen quarantined a finished contract")
        self.verdicts[contract]["outcome"] = "incomplete"

    def record(self, index, grade):
        key = self.keys[index]
        self.groups[key][2].append(grade)
        self.verdicts[key] = self._grade(key)

    def result(self):
        if not self.independent:
            return self.verdicts[None]
        outcomes = {verdict["outcome"] for verdict in self.verdicts.values()}
        outcome = next(name for name in ("pending", "incomplete", "invalid_grade", "survives", "eliminated")
                       if name in outcomes)
        return {"outcome": outcome, "contracts": self.verdicts}


def require_improvement_headroom(cohort, baseline):
    paired = Counter((case.contract, case.label) for case, grade in zip(cohort, baseline, strict=True)
                     if grade is case.label)
    if any(paired[key] >= screen.CASES_PER_CLASS for key in TARGETS):
        raise Incomplete("judge screen target class has no room to improve on Flash")
