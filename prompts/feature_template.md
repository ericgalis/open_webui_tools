## Goal
One or two sentences: what changes for the user when this is done. Written so that someone who has not seen the chat understands it.

## Requirements
- What the change must do, one requirement per line, each short enough to check.
- Name files, stacks and existing behaviour you have read. Never state a version number or URL from memory: say "the newest release at least two weeks old" and let the build look it up.

## Security requirements
- Exposure: who can reach it (this host only, the LAN, Tailscale, the internet) and through which network.
- Authentication: how a caller proves who they are, or "none, because ...".
- Data: what it stores or handles and how sensitive that is.
- Secrets: which secrets it needs, where they live (the central `.env`), and that none go into the repo or the image.
- Least privilege: what it may touch, what it must not (user, capabilities, mounts, networks).

## Risk
Tier 1: it can break other stacks, expose something, touch secrets or auth, or change how things are tested and deployed. Tier 3: documentation and tests only. Tier 2: everything else. The runner raises the tier if the files the change touches say so.
- Tier: N (1, 2 or 3)
- Rollback: how to undo it once it is deployed (the deployer restores images, not compose-file edits).
- Blast radius: what else breaks if it goes wrong (stacks, data, users).

## Acceptance checks
Written as end-to-end checks that run against the stack in the dev sandbox (`<stack>/test/e2e.sh`), each one able to fail before the change exists.
- [ ] A command or request, and the exact result that means it works.
- [ ] A command or request, and the exact result that means a misuse is refused.

## Stacks affected
- `stack_name`: why it changes. Every stack that must be deployed after this is merged.
- A **new** stack ships its own tests: `<stack>/test/compose.test.yml`, `<stack>/test/.env.test.example` and `<stack>/test/e2e.sh`, and `dev_sandbox/stack-test.sh <stack>` passes. Put those files in the Tasks and the end-to-end checks in the Acceptance checks. The gates refuse a new stack without them; exempting a stack is the user's decision and never part of a Feature.

## Not in scope
- What someone might expect but this Feature does not do.

## Tasks
- [ ] One small step the coder can finish in one session, with the files it touches.

## Reproduction
Only for a Feature that fixes a defect; leave this whole section out for anything else. The command or commands, in a code block (one per line), that fail on today's code and show the defect. The runner runs them before it builds anything: if none fails, it stops and tells the user instead of guessing at a patch. They also become checks that must pass at the end.
