# Gate

`gate` decides whether a canonically evaluated child is eligible to join the
parent population. It is required. It consumes evaluator truth; it does not
calculate or overwrite scores.

## Does `accept` mean the child passed the sealed split?

No. During agent research, a child can enter the parent population and
later lose to another candidate. Even `publish_best` leaves the sealed
split untouched. After `finish_research`, a separate
[`seal-research` step](../operators.md#continuous-outer-agent-research)
evaluates the initial baseline and the selected final candidate on the sealed
split. Compare their scores in the evaluation records. For a reused result,
the command reports `already complete` without repeating the score.
It requires `--confirm` because evaluation costs fall outside the research action
budget. With no sealed cohort, it reports `sealed: not_configured`.

For the distinction between selection during search and evidence for
keeping a change, see [Wang et al., Section 8.3](https://wkqdzkd.github.io/Awesome-Reliable-Self-Evolving-Agents/Diving_into_Reliable_Self-Evolving_Agents_A_Survey.pdf#page=55).

## Contract

```python
class GateOperator:
    def decide(self, child, parent, ctx) -> GateResult: ...
```

The result is `accept` or `reject` with a reason.

## Library operators

| Operator | Decision rule |
| --- | --- |
| `hillclimb` | compare the child's score with the matched parent's score |
| `parent_eligible` | accept a canonical benchmark-complete child that is marked selection-eligible |
| `ahe_artifact_valid` | require canonical AHE completion, selection eligibility, and valid artifacts |

## Configuration

```yaml
operators:
  gate:
    operator: hillclimb
    timeout_s: 600
    config:
      strict: true
```

For `hillclimb`:

- `strict: true` requires an improvement;
- `strict: false` allows a tie under the gate rule.

The comparison must use the matched parent under the same evaluation identity.
Gate cannot admit an incomplete, infrastructure-invalid, or noncanonical
evaluation by manufacturing a score.

The mechanism retains the gate decision with the generation run and durable
archive event.
