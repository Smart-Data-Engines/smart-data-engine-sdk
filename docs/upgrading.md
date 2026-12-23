# Preparing to upgrade a 0.2.0 installation

The [review builds](publishing.md#021-release-candidate-rehearsal) are
`smart-data-engine-sdk` 0.2.1rc1 and `@smart-data-engines/sde` 0.2.1-rc.1.
They are for explicit testing with synthetic data. Use [the published 0.3.0 upgrade
guide](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/blob/5995201ab4ef1c7f31e3155f900c6f517fb8aefa/docs/upgrading.md)
if you are moving directly to 0.3.0. See the [security notices](https://github.com/Smart-Data-Engines/smart-data-engine-sdk/security/advisories)
for the versions available from the registries.

## Check the active maps

1. Inventory source tables, copies, database bindings and migration records.
   Preserve a recovery point for each database and the operator's project
   directory. Finish or safely abandon outstanding operations with the
   matching operator before upgrading. Keep the migration paused if its
   outcome is uncertain.
2. Load each map against its model in an isolated environment. Entity, field,
   relation and physical names containing `%`, `{` or `}` now fail validation.
   Render both SQL dialects that your installation uses. Review hand-written
   column types against the [documented vocabulary](format-contract.md#what-a-layout-may-name-and-spell).
   Regenerate invalid maps with the issuer. Preserve the signature checks.
3. If the application specifies a local project, use a map of contract 4 or
   later for that project. Complete generation and fence preparation before
   opening a session. Keep the project identifier configured. Older maps
   remain usable in deployments that have no project.
4. Check for multiple names resolving to the same physical table, including
   aliases in the connection configuration. Each copy needs its own table.
   Reconcile any overlaps with the approved inventory before allowing writes.

## Upgrade the operator before starting new sessions

Deploy the candidate operator in a rehearsal environment first. Keep the
original operator and project directory paired for recovery. A successful
cutover changes table metadata, so restarting an older binary alone is
insufficient to undo a cutover.

A source promoted by the 0.2.0 operator may still carry an old staging mark.
With the updated operator, the current signed map, the original project
records and bindings for every generation-bearing group, run:

```sh
sde-operator --project-dir <directory> --config <configuration> mark-sources
```

Read all three lists in the result. `marked` names sources updated after
checking recorded staging and successful cutover receipts. `left` lists
unresolved sources and the reasons. `unexamined` lists missing bindings.
Either unresolved list produces exit code 1. Resolve the cause and repeat.
Keep writes paused if the records cannot establish ownership. Never assign
a mark manually. Existing user sources with no copy or staging mark may
remain in place.

A copy provisioned by 0.2.0 may have no ownership mark. Verify the source
of truth and stage a new copy under a fresh name. The old copy must stay
intact until the replacement has been independently verified. Existing
staged copies can use their recorded legacy staging mark. Fresh staging
marks bind the group as well as the project, stage and table.

## Rehearse the application

Use a normal session for Python `backfill`. An inspection context is
read-only. A custom adapter holding copies must support both marked copy
creation and table metadata lookup. Check startup and provisioning with the
same bindings that the application uses. Confirm reads, writes, copy
verification and cutover recovery before resuming the migration.

The Python PostgreSQL planner accepts one statement per call. Split requests
that contain several queries. A semicolon within a string literal is valid.

The wire contract and the names of the published 0.2.0 artifacts remain
unchanged. The extra refusals and operator migration above are important
compatibility changes for existing deployments.
