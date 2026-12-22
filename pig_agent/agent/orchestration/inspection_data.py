"""Read-only aggregates scoped to the already resolved task snapshot."""
from pig_agent.agent.workflow.eligibility import candidates, pedigree_coverage


class InspectionData:
    def __init__(self, ctx):
        self.job = ctx.job
        self.branch = ctx.turn

    def sources(self):
        hits = (self.branch.search or {}).get("hits", [])
        return dict(hits=len(hits), distinct_section_titles=len({h["section"] for h in hits if h.get("section")}),
                    nonempty_snippets=sum(bool(h.get("text", "").strip()) for h in hits))

    def phenotype(self, trait):
        if trait not in self.job.info["summary"]["traits"]:
            raise ValueError("未知性状")
        pigs = self.job.data["pigs"]
        records = valid = missing = measured = labeled = 0
        units = set()
        for pig in pigs.values():
            rows = pig["traits"].get(trait, [])
            measured += bool(rows)
            records += len(rows)
            has_label = False
            for row in rows:
                missing += row["status"] == "missing"
                if row["status"] == "valid":
                    has_label = True
                    valid += 1
                    units.add(row.get("unit") or "")
            labeled += has_label
        return dict(total_heads=len(pigs), recorded_heads=measured, valid_heads=labeled,
                    heads_without_records=len(pigs)-measured, records=records, valid_records=valid,
                    missing_records=missing, other_records=records-valid-missing,
                    known_unit_count=len(units-{""}), has_unspecified_unit="" in units)

    def pedigree(self):
        coverage = pedigree_coverage(self.job.data)
        return dict(measured_heads=coverage["measured"], linked_heads=coverage["linked"],
                    all_have_both_parents=coverage["complete"])

    def chips(self):
        groups = self.job.data["genotype_sets"].values()
        total = sum(g["samples"] for g in groups)
        linked = sum(g["linked_samples"] for g in groups)
        if any(not 0 <= g["linked_samples"] <= g["samples"] for g in groups):
            raise ValueError("芯片组计数矛盾")
        return dict(groups=len(groups), sample_records=total, linked_records=linked,
                    unlinked_records=total-linked, groups_without_links=sum(not g["linked_samples"] for g in groups))

    def eligibility(self, trait):
        profile = self.phenotype(trait)
        # Compare the observation-count upper bound with independent head counts.
        info = {**self.job.info, "valid_heads": {}}
        options = candidates(info, trait)["available"]
        sufficient = sum(m["min_training"] <= profile["valid_heads"] for m in options)
        return dict(**profile, observation_based_candidates=len(options),
                    meeting_label_head_minimum=sufficient)

    def requirements(self, goal):
        if goal not in self.job.goals:
            raise ValueError("超出主管分派目标")
        check = self.job.check(goal)
        return dict(blockers=len(check["blockers"]), pending_rules=len(check.get("pending_rules") or []))
