"""Wire vocabulary for generation-bearing maps, independent of drivers and placement classes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, cast

from .errors import MigrationRefused

if TYPE_CHECKING:
    from .model import LogicalModel
    from .physical import PhysicalFinding
    from .placement import GroupPlacement, PhysicalLayout, PlacementMap
    from .session import Engine
    from .write_fence import WriteFence


class Fencable(Protocol):
    def write_fence(self, table: str, *, project_id: str) -> WriteFence: ...
    def validate_schema(
        self, layout: PhysicalLayout, *, keys: Mapping[str, Sequence[str]] | None = None
    ) -> tuple[PhysicalFinding, ...]: ...


DRAIN_TABLE = "__sde_fence_drains"
EPOCH_COLUMN = "__sde_write_epoch"
MAX_EPOCH = 9_007_199_254_740_991
GENERATIONS_SINCE = 4
"""The placement map contract that introduced ``project_id`` and per-group ``write_epoch``."""


def check_epoch(epoch: int) -> int:
    if type(epoch) not in (int, float) or not 1 <= epoch <= MAX_EPOCH or int(epoch) != epoch:
        raise MigrationRefused("write epoch must be a positive safe integer")
    return int(epoch)


def json_numbers(value: Any) -> Any:
    """JSON has one number type. Match integral JS numbers before checking/signing a v4 map.

    Canonical encoding itself remains strict. Nonintegral/nonfinite numbers survive this pass and
    are refused by the map's canonical boundary. Earlier map contracts retain their old behavior.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_numbers(item) for item in value]
    if isinstance(value, tuple):
        return tuple(json_numbers(item) for item in value)
    return value


def check_map_project(placement: PlacementMap, project_id: str | None) -> str | None:
    if placement.contract < 4:
        if project_id is not None:
            # A map below contract 4 carries no project and no write generation, so neither a
            # fence nor a mark applies to it (format contract §7r): taken where a project is
            # configured, a forged map of an older contract would reach any table of its shape.
            raise MigrationRefused(
                f"a map of contract {placement.contract} carries no project and no write "
                f"generation, and this session has a project configured: a map below contract "
                f"{GENERATIONS_SINCE} is taken only without one (docs/upgrading.md)"
            )
        return None
    if project_id is None or project_id != placement.project_id:
        raise MigrationRefused(
            "this generation-bearing map needs its locally configured project_id; "
            "do not learn that identity from the supplied map"
        )
    if placement.fingerprint is None:
        raise MigrationRefused("generation-bearing sessions need an immutable loaded placement map")
    return project_id


def fenced_groups(placement: PlacementMap) -> dict[str, GroupPlacement]:
    """The groups whose writes carry a generation, by name: every group of a contract-4 or 5 map.

    These are the only groups a local operator acts on. A contract-6 group without a generation is
    on an engine that cannot fence writes, which no staging, cutover or index build can reach, so
    an operator neither needs a binding for that engine nor reads its tables.
    """
    return {
        name: spot
        for name, spot in sorted(placement.groups.items())
        if spot.write_epoch is not None
    }


def refuse_a_fencing_engine(group: str, engine_name: str, engine: object) -> None:
    """Contract 6: a group without a write generation must be on an engine that cannot fence.

    A map names its engines and carries no dialect, so this is answerable only where the adapters
    are - when a session opens and when a schema is prepared.
    """
    if callable(getattr(engine, "write_fence", None)):
        raise MigrationRefused(
            f"group {group} carries no write generation on {engine_name}, which fences writes; "
            f"a map we issue gives every group on such an engine a generation, so this one was "
            f"built for another engine"
        )


def _catalogue_reader(engine: Any) -> Callable[[list[str]], Any] | None:
    """The read of its catalogue an adapter offers the check of a session's write generations, or
    None to check it table by table.

    Only an adapter of this library's own, used as it is, reads its catalogue: its class declares
    the read itself (``_READS_ITS_CATALOGUE``, which a subclass does not inherit), naming the
    ``catalogue``, ``validate_schema`` and ``write_fence`` it declared it for, and the session
    reaches those three. A subclass, a wrapper - one that delegates through ``__getattr__`` too -,
    a method replaced on the instance or patched on the class, and an adapter of the client's are
    checked table by table, through their own methods, as they were: a read of the catalogue would
    otherwise answer for a ``validate_schema`` it never called.
    """
    declared = vars(type(engine)).get("_READS_ITS_CATALOGUE")
    if not isinstance(declared, tuple) or len(declared) != 3:
        return None
    methods = ("catalogue", "validate_schema", "write_fence")
    for method, original in zip(methods, declared, strict=True):
        if getattr(getattr(engine, method, None), "__func__", None) is not original:
            return None
    reader: Callable[[list[str]], Any] = engine.catalogue
    return reader


def validate_generations(
    model: LogicalModel,
    placement: PlacementMap,
    engines: Mapping[str, Engine],
    project_id: str | None,
) -> tuple[PhysicalFinding, ...]:
    """Check generations and columns; return how tables differ from the declared physical design.

    The physical design is reported rather than refused: a running application must not stop
    because a table's sort key or index differs from the map (requirement 3.6). Columns, types
    and generations still refuse.
    """
    if placement.contract < 4:
        check_map_project(placement, project_id)  # refuses it where a project is configured
        return ()
    findings: list[PhysicalFinding] = []
    local_project = check_map_project(placement, project_id)
    assert local_project is not None
    if model.version != placement.model_version:
        raise MigrationRefused("the generation-bearing map names another session model")
    from .write_fence import checked_fence_state  # write_fence reads this module's constants

    # One read of the catalogue a binding, where the binding is one of this library's own adapters
    # (`_catalogue_reader`): every table of its groups with a write generation, read when the check
    # first reaches the binding, so a refusal comes where it came when each table was read on its
    # own. A read the adapter could not make is None, and the binding is checked table by table, as
    # it was: whatever failed meets the check where it met it. The read is a value of this call
    # alone, never the adapter's.
    fenced: dict[str, set[str]] = {}
    for spot in placement.groups.values():
        if spot.write_epoch is not None:
            for material in spot.all():
                fenced.setdefault(material.engine, set()).update(material.layout.tables.values())
    catalogues: dict[str, Any] = {}

    def catalogue_of(engine_name: str) -> Any:
        if engine_name not in catalogues:
            reader = _catalogue_reader(engines[engine_name])
            catalogues[engine_name] = (
                None if reader is None else reader(sorted(fenced[engine_name]))
            )
        return catalogues[engine_name]

    for name in sorted(placement.groups):
        spot = placement.groups[name]
        if spot.write_epoch is None:
            # Contract 6: a group with no write generation, on an engine that cannot fence. The
            # map carries no dialect, so this is the first place either half can be checked.
            for material in spot.all():
                engine = engines[material.engine]
                refuse_a_fencing_engine(name, material.engine, engine)
                validate = getattr(engine, "validate_schema", None)
                if callable(validate):
                    keys = {entity: model.entity(entity).key for entity in material.layout.tables}
                    findings.extend(validate(material.layout, keys=keys))
            continue
        for material in spot.all():
            factory = getattr(engines[material.engine], "write_fence", None)
            if not callable(factory) or not callable(
                getattr(engines[material.engine], "validate_schema", None)
            ):
                raise MigrationRefused(
                    f"engine {material.engine} does not implement write generations"
                )
            keys = {entity: model.entity(entity).key for entity in material.layout.tables}
            catalogue = catalogue_of(material.engine)
            checked = cast(Fencable, engines[material.engine]) if catalogue is None else catalogue
            findings.extend(checked.validate_schema(material.layout, keys=keys))
            for table in sorted(material.layout.tables.values()):
                # The fence is made either way, so what its constructor refuses is refused where
                # it was; the catalogue stands in for the fence's own reads alone.
                fence = cast(Fencable, engines[material.engine]).write_fence(
                    table, project_id=local_project
                )
                state = (
                    fence.state()
                    if catalogue is None
                    else checked_fence_state(catalogue.fence_metadata(table), local_project)
                )
                if not state.complete or state.epoch != spot.write_epoch:
                    raise MigrationRefused(
                        f"the write generation for {name} is not active in {material.engine}; "
                        "provision the signed map or load the current map before opening a session"
                    )
    return tuple(findings)


def stamp_values(
    placement: PlacementMap, group: str, values: Mapping[str, Any]
) -> Mapping[str, Any]:
    epoch = placement.placement_of(group).write_epoch
    # Reserved in every group of a generation-bearing map, including one without a generation of
    # its own (contract 6): a read strips the column from every row such a map returns.
    if placement.contract >= GENERATIONS_SINCE and EPOCH_COLUMN in values:
        raise MigrationRefused("the write-epoch column is reserved for the SDK")
    if epoch is None:
        return values
    return {**values, EPOCH_COLUMN: epoch}


def logical_row(placement: PlacementMap, row: Any) -> Any:
    if placement.contract >= 4 and isinstance(row, dict):
        return {key: value for key, value in row.items() if key != EPOCH_COLUMN}
    return row
