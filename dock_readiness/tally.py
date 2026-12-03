"""Physical tally of unlabeled pallets against candidate manifest lines."""

from dataclasses import dataclass, field


def perfect_matchings(candidates):
    """Every bijection pallet -> manifest line consistent with the candidates."""
    temps = sorted(candidates)
    results = []

    def walk(index, used, chosen):
        if index == len(temps):
            results.append(dict(chosen))
            return
        for manifest in sorted(candidates[temps[index]]):
            if manifest not in used:
                used.add(manifest)
                chosen[temps[index]] = manifest
                walk(index + 1, used, chosen)
                used.discard(manifest)
                del chosen[temps[index]]

    walk(0, set(), {})
    return results


def effective_candidates(candidates):
    """Narrow every pallet to the lines some remaining correspondence still uses."""
    matchings = perfect_matchings(candidates)
    effective = {temp: frozenset(matching[temp] for matching in matchings)
                 for temp in candidates}
    return effective, matchings


@dataclass
class Tally:
    """One physical pallet counted on site under a temporary number."""

    id: str
    visit_id: str
    group_id: str
    position_mm: int
    state: str = 'on_vehicle'
    location: str = 'vehicle'
    manifest: str | None = None

    def snapshot(self):
        return dict(id=self.id, group=self.group_id, position_mm=self.position_mm,
                    state=self.state, location=self.location, manifest=self.manifest)


@dataclass
class TallyGroup:
    """Tallied pallets matched one-to-one against declared manifest lines."""

    id: str
    visit_id: str
    witness: str
    candidates: dict
    created_at: object
    evidence: list = field(default_factory=list)

    def matchings(self):
        return perfect_matchings(self.candidates)

    def resolved(self):
        return {temp: next(iter(options)) for temp, options in self.candidates.items()
                if len(options) == 1}

    def fully_resolved(self):
        return all(len(options) == 1 for options in self.candidates.values())

    def snapshot(self):
        return dict(id=self.id, visit=self.visit_id, witness=self.witness,
                    candidates={temp: sorted(options)
                                for temp, options in sorted(self.candidates.items())},
                    correspondences=[{temp: matching[temp] for temp in sorted(matching)}
                                     for matching in self.matchings()],
                    resolved=self.resolved(), evidence=list(self.evidence))
