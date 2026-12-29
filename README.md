# PJY Research Skill
 
AI can write a report in minutes. **PJY Research Skill** helps your AI agent research a topic, write the report, and show which claims are backed by evidence and how strongly.
 
## What it does
 
- **Does the research and writes the report**, with a verdict on each claim.
- **Captures sources** and saves a fingerprint (hash) and retrieval time for each page.
- **Checks quotes with code**, so each quotation is matched against the captured page.
- **Groups related sources**, so repeated reporting is not counted as independent proof.
- **Reviews harder claims** with separate reviewer agents, one of which looks for counter-evidence.
- **Scores each claim** with a fixed rubric and gives it a verdict.
 
## How it works
 
```mermaid
flowchart TD
  A([Your research question]) --> B[Plan the questions]
  B --> C[Find and capture sources]
  C --> D[Extract claims and quotes]
  D --> E{Quote found on the page?}
  E -- No --> X[Set the claim aside]
  E -- Yes --> F[Group sources and review claims]
  F --> G[Score each claim and give a verdict]
  X --> H([Write the report with labels])
  G --> H
  classDef red fill:#d93025,color:#fff,stroke:#d93025
  classDef orange fill:#ff8a1f,color:#000,stroke:#ff8a1f
  class A,E,X,H red
  class B,C,D,F,G orange
```
 
## Sessions
 
A full research run is detailed work and can take more than one session. Progress is saved to disk, so ask your agent to continue the same run:
 
```text
Continue my verified research run from the saved state and finish the verdicts.
```
 
## Verdict labels
 
| Label | Meaning |
|---|---|
| Confirmed | At least two independent evidence clusters and all checks passed |
| Single Source | Supported by only one independent cluster |
| Disputed | Independent evidence contradicts it |
| Rejected | Directly contradicted, corrected or retracted |
| Unverified | Did not pass every check |
 
## Install
 
You need [Node.js](https://nodejs.org), Python 3 and an AI agent that supports skills (such as Claude Code, Codex or Cline).
 
```bash
npx skills add uyg7x/verified-research-skill
```
 
Choose your agent when asked. To add only this skill, answer **No** if the installer offers extra skills.
 
## Use
 
Ask your agent:
 
```text
Use the verified-research-system skill to research the history of quantum computing.
Label every claim and show the sources.
```
 
Use it for complex research. It is more than you need for a quick fact lookup.
 
## Example research
 
- [Theory of Relativity (PDF)](examples/relativity-report.pdf)
- [Evolution of Quantum Computers (PDF)](examples/quantum-computing-report.pdf)
 
## Limits
 
- **Confirmed does not mean guaranteed true.** It means the claim passed this system's rules.
- **Single Source is common.** Many claims may have only one independent source.
- Check important claims yourself before relying on them.
- Skills run with your agent's permissions, so review the code before installing.
 
