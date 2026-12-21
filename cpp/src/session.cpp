#include "sde/session.hpp"

#include <algorithm>
#include <ranges>
#include <chrono>
#include <iterator>
#include <stdexcept>
#include <string>

#include "admission.hpp"
#include "bulk.hpp"
#include "generation.hpp"
#include "physical_internal.hpp"
#include "placement_internal.hpp"
#include "python_compat.hpp"
#include "session_use.hpp"
#include "storage_internal.hpp"
#include "table_marks_internal.hpp"
#include "sde/errors.hpp"
#include "sde/layout.hpp"
#include "sde/migration.hpp"
#include "sde/routing.hpp"

namespace sde {

namespace {

using detail::batch_columns;
using detail::names_of;
using detail::python_repr;

std::int64_t steady_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

std::map<std::string, std::string> as_map(const NeutralColumns& columns) {
  return std::map<std::string, std::string>(columns.begin(), columns.end());
}

/// The reference names an exception by its class in a divergence line, never by its message: the
/// message of an engine's error can carry a value of the row.
std::string error_class(const std::exception& error) {
  if (dynamic_cast<const ResourceBusy*>(&error) != nullptr) return "ResourceBusy";
  if (dynamic_cast<const ResourceClosed*>(&error) != nullptr) return "ResourceClosed";
  if (dynamic_cast<const EngineError*>(&error) != nullptr) return "EngineError";
  if (dynamic_cast<const BulkWriteRefused*>(&error) != nullptr) return "BulkWriteRefused";
  if (dynamic_cast<const QueryRefused*>(&error) != nullptr) return "QueryRefused";
  if (dynamic_cast<const ModelPlanningError*>(&error) != nullptr) return "ModelPlanningError";
  if (dynamic_cast<const MigrationRefused*>(&error) != nullptr) return "MigrationRefused";
  if (dynamic_cast<const SdeError*>(&error) != nullptr) return "SdeError";
  return "Exception";
}

/// The first required field a row gives null, in code point order.
const std::string* null_required(const Row& values, const std::vector<std::string>& required) {
  for (const std::string& name : required) {
    const auto found = values.find(name);
    if (found != values.end() && is_null(found->second)) return &name;
  }
  return nullptr;
}

/// What a read filtered on, for telemetry: field names only, never a value.
Filter predicates(const ReadPlan& plan) {
  std::set<std::string> equal;
  std::set<std::string> bounded;
  for (const ReadFilter& filter : plan.filters) {
    (filter.operation == ReadOperation::eq ? equal : bounded).insert(filter.column.name);
  }
  Filter out;
  out.equal.assign(equal.begin(), equal.end());
  if (!bounded.empty()) out.range = *bounded.begin();
  return out;
}

/// `refused` when the catalogue denied the login - PostgreSQL's SQLSTATE 42501, ClickHouse's access
/// error 497, which a login without the `system.parts` grant receives - and `failed` otherwise. The
/// adapter read the server's code and says so by the error's type; its text decides nothing.
std::string storage_refusal(const std::exception& error) {
  return dynamic_cast<const detail::CatalogueRefused*>(&error) != nullptr ? "refused" : "failed";
}

/// A write or a point read of an entity the model does not declare (format contract 8d): one
/// refusal, in every library, before any operation shape is looked up or any engine is called.
ModelPlanningError no_entity(std::string_view entity) {
  return ModelPlanningError("this model has no entity '" + std::string(entity) + "'");
}

/// `Session::target_of` for a write or a point read: with hashed identifiers, a name with no hash
/// is one the model does not declare, and is refused as such. A query keeps the name map's
/// refusal, as the reference does.
template <typename TargetOf>
std::string operation_target(std::string_view entity, TargetOf&& target_of) {
  try {
    return target_of(entity);
  } catch (const DeclarationError&) {
    throw no_entity(entity);
  }
}

}  // namespace

Session::Session(const Model& model_given, const PlacementMap& placement_given,
                 std::map<std::string, Engine*> engines, SessionOptions options)
    : model_(model_given),
      placement_(placement_given),
      engines_(std::move(engines)),
      recorder_(options.recorder),
      names_(options.names),
      project_id_(std::move(options.project_id)),
      log_(std::move(options.log)),
      hook_(std::move(options.hook)),
      groups_(model_.groups()) {
  detail::check_project_id(project_id_);
  if (names_ != nullptr) {
    for (const auto& [original, hashed] : names_->entities) application_names_.emplace(hashed, original);
  }

  // The one place the client's names and the hashed ones meet: everything downstream speaks
  // digests, and the application keeps saying its own names.
  if (names_ != nullptr) {
    std::map<std::string, std::string> original_entities;
    for (const auto& [original, hashed] : names_->entities) original_entities[hashed] = original;
    for (const auto& [entity, declared_fields] : names_->fields) {
      std::map<std::string, std::string> mapping = declared_fields;
      if (const auto relations = names_->relations.find(entity); relations != names_->relations.end()) {
        for (const auto& [original_relation, hashed_relation] : relations->second) {
          const std::string& source = names_->entity(entity);
          const auto relation = std::find_if(
              model_.relations().begin(), model_.relations().end(), [&](const Relation& r) {
                return r.from == source && r.name == hashed_relation;
              });
          const Entity& target = model_.entity(relation->to);
          const auto& target_fields = names_->fields.at(original_entities.at(target.name));
          for (const auto& [original_key, hashed_key] : target_fields) {
            if (std::find(target.key.begin(), target.key.end(), hashed_key) != target.key.end()) {
              mapping[original_relation + "_" + original_key] = hashed_relation + "_" + hashed_key;
            }
          }
        }
      }
      auto& reverse = reverse_fields_[names_->entity(entity)];
      for (const auto& [original, hashed] : mapping) reverse[hashed] = original;
      input_fields_[entity] = std::move(mapping);
    }
    for (const auto& [original, unused] : names_->entities) declared_.push_back(original);
  }

  for (const OperationShape& shape : model_.shapes()) {
    shapes_[{shape.entity, shape.kind, shape.fields}] = &shape;
  }
  // What a row of each entity must and may carry, once per session. The write-generation column is
  // left to `stamp_values`, which refuses it with its own reason: it is reserved, not undeclared.
  std::set<std::string> long_columns;
  for (const Group& group : groups_) {
    const auto columns = group_columns(model_, group);
    for (const std::string& member : group.members) {
      const Entity& spec = model_.entity(member);
      Admission admission;
      for (const auto& [name, unused] : columns.at(member)) {
        admission.declared.insert(name);
        if (detail::postgres_name_too_long(name)) long_columns.insert(group.name);
      }
      // `columns` is a map, so the checks are in code point order, the order a refusal names.
      for (const auto& [name, kind] : columns.at(member)) {
        if (detail::Check check = detail::check_for(kind)) admission.checks.emplace_back(name, kind, std::move(check));
        if (kind == "date" || kind == "timestamp" || kind == "timestamptz") {
          admission.temporal.emplace_back(name, kind);
        }
      }
      if (placement_.contract() >= 4) admission.declared.insert(std::string(EPOCH_COLUMN));
      for (const Field& field : spec.fields) {
        const bool keyed = std::find(spec.key.begin(), spec.key.end(), field.name) != spec.key.end();
        if (!field.nullable || keyed) admission.required.push_back(field.name);
      }
      std::sort(admission.required.begin(), admission.required.end());
      admission_[member] = std::move(admission);
    }
  }

  std::set<std::string> missing;
  for (const auto& [name, spot] : placement_.groups()) {
    for (const Materialization* material : spot.all()) {
      if (engines_.count(material->engine) == 0) missing.insert(material->engine);
    }
  }
  if (!missing.empty()) {
    throw EngineError("the placement map refers to engines that were not supplied: " +
                      python_repr(std::vector<std::string>(missing.begin(), missing.end())) +
                      ". A session cannot route an operation to an engine it has no adapter for, "
                      "and guessing at a connection is not something a library should do.");
  }

  // A temporal column keeps its field's zone (format contract 7a): groups in name order,
  // materialisations in document order. Here, as the fan-out rule below, because only an engine says
  // which dialect's spelling a layout is written in.
  for (const auto& [name, spot] : placement_.groups()) {  // a std::map: groups in name order
    for (const Materialization* material : spot.all()) {
      const std::string where = "group " + python_repr(name) + ": " + python_repr(material->id);
      detail::check_layout_entities(material->layout, model_, where);
      if (engines_.at(material->engine)->dialect() == "postgres" &&
          (long_columns.contains(name) || detail::postgres_layout_too_long(material->layout))) {
        throw MapError(where + ": " + std::string(detail::kPostgresIdentifierError));
      }
      if (auto refusal = zone_refusal(model_, name, material->id, material->layout,
                                      engines_.at(material->engine)->dialect())) {
        throw MapError(*refusal);
      }
    }
  }

  // A point read's shape and where it goes are fixed by the model and the map, so with nothing
  // translating names they are found here once rather than by lookups on every call: requirement
  // 3.5 gives this library one percent of an operation, and building those lookups' keys was most
  // of a point read (measured). An entity whose read cannot be decided here has none, and the
  // general path decides it - and refuses it - as before.
  if (names_ == nullptr) {
    for (const Entity& entity : model_.entities()) {
      PointRead read{entity.key, nullptr, {}, {}, {}};
      std::sort(read.key.begin(), read.key.end());
      const auto found = shapes_.find({entity.name, "point_read", read.key});
      if (found == shapes_.end()) continue;
      read.shape = found->second;
      // The key's own checks, in code point order: `admission_` lists every typed field so.
      for (const auto& check : admission_.at(entity.name).checks) {
        if (std::binary_search(read.key.begin(), read.key.end(), std::get<0>(check))) {
          read.checks.push_back(check);
        }
      }
      try {
        const auto place = [&](bool source) {
          // Named, as in `target`: GCC cannot tell that `resolve` returns into the map.
          const RouteContext context{false, source};
          const Materialization& at = resolve(placement_, *read.shape, context);
          return PointRead::Place{engines_.at(at.engine), &at,
                                  &at.layout.table_for(entity.name)};
        };
        read.routed = place(false);
        read.source = place(true);
      } catch (const std::exception&) {
        continue;
      }
      point_reads_.emplace(entity.name, std::move(read));
    }
  }

  // A copy that silently holds different values from its source is refused before the first write
  // rather than found by `verify` after one. Here rather than in the map loader, because a map names
  // engines and carries no dialect: this is the first door holding the adapters.
  for (const Group& group : groups_) {
    const auto spot = placement_.groups().find(group.name);
    if (spot == placement_.groups().end() || spot->second.also_write.empty()) continue;
    const auto columns = group_columns(model_, group);
    const std::string_view source_dialect = engines_.at(spot->second.source.engine)->dialect();
    for (const Materialization* copy : spot->second.also_write_targets()) {
      for (const auto& [entity, neutral] : columns) {
        if (auto refusal = precision_refusal(group.name, entity, as_map(neutral), source_dialect,
                                             engines_.at(copy->engine)->dialect())) {
          throw MigrationRefused(*refusal + " This map fans writes out to " + copy->engine +
                                 ", so it would happen on every write rather than once during a "
                                 "copy, and nothing would report it.");
        }
      }
    }
  }

  // On the path every start takes - a rolled-back map file is read at process start - and costing
  // nothing for an unsigned map.
  physical_ = detail::validate_generations(model_, placement_, engines_, project_id_);
  // What the fan-out writes to: a copy's table carries its own mark, a source's no copy's, and no
  // two names of the map reach one table (format contract section 7r).
  if (placement_.contract() >= GENERATIONS_SINCE && project_id_) {
    detail::check_table_marks(placement_, engines_, *project_id_);
  }
  report_physical();
  forward_only_ = enforce_forward_only(placement_, engines_, log_);
}

Session::~Session() = default;

std::int64_t Session::now() const { return recorder_ != nullptr ? steady_ns() : 0; }

// --- the hashing boundary -----------------------------------------------------------------------

std::string Session::target_of(std::string_view entity) const {
  if (names_ == nullptr) return std::string(entity);
  return names_->entity(entity);
}

Row Session::fields_in(std::string_view entity, const Row& values) const {
  if (names_ == nullptr) return values;
  const auto mapping = input_fields_.find(std::string(entity));
  Row out;
  for (const auto& [field, value] : values) {
    const auto hashed = mapping == input_fields_.end() ? std::map<std::string, std::string>::const_iterator{}
                                                       : mapping->second.find(field);
    if (mapping == input_fields_.end() || hashed == mapping->second.end()) {
      throw ModelPlanningError(std::string(entity) + " declares no field " + field +
                               ". With hashed identifiers a field the model does not declare "
                               "cannot be translated, so it is refused here rather than sent to "
                               "an engine under a name nothing will recognise.");
    }
    out[hashed->second] = value;
  }
  return out;
}

Row Session::fields_out(std::string_view entity, Row row) const {
  if (names_ == nullptr) return row;
  const auto reverse = reverse_fields_.find(names_->entity(entity));
  if (reverse == reverse_fields_.end()) return row;
  Row out;
  for (auto& [field, value] : row) {
    const auto original = reverse->second.find(field);
    out[original == reverse->second.end() ? field : original->second] = std::move(value);
  }
  return out;
}

std::string Session::client_name(std::string_view entity, const std::string& field) const {
  if (names_ == nullptr) return field;
  const auto reverse = reverse_fields_.find(names_->entity(entity));
  if (reverse == reverse_fields_.end()) return field;
  const auto original = reverse->second.find(field);
  return original == reverse->second.end() ? field : original->second;
}

// --- structure ----------------------------------------------------------------------------------

const Group& Session::group_of(std::string_view entity) const {
  const std::string target = target_of(entity);
  for (const Group& group : groups_) {
    if (group.contains(target)) return group;
  }
  throw ModelPlanningError(python_repr(entity) +
                           " is not in this model. A session routes what the model declares; an "
                           "entity that is not declared has no group, no placement and no table.");
}

const OperationShape& Session::shape(const std::string& entity, std::string_view kind,
                                     const std::vector<std::string>& fields) const {
  const auto found = shapes_.find({entity, std::string(kind), fields});
  if (found == shapes_.end()) {
    // Asked only once the lookup has failed: an entity typed wrong is not a shape the model
    // forgot, and the caller is told which (format contract 8d).
    if (model_.find_entity(entity) == nullptr) throw no_entity(entity);
    throw ModelPlanningError("the model admits no " + std::string(kind) + " on " + entity +
                             " over " + python_repr(fields) +
                             ". Shapes are enumerated from the model, so an operation with no "
                             "shape is one the planner never saw and therefore never routed, which "
                             "makes it a modelling gap rather than a runtime error.");
  }
  return *found->second;
}

std::pair<Engine*, const Materialization*> Session::target(const OperationShape& shape,
                                                           bool fresh) const {
  // Named, not a temporary: `resolve` returns into the map, and GCC cannot tell the context apart.
  const RouteContext context{in_write_transaction_, fresh};
  const Materialization& materialization = resolve(placement_, shape, context);
  return {engines_.at(materialization.engine), &materialization};
}

Row Session::admit(std::string_view entity, const std::string& target, const Row& values) const {
  // A field declared without `nullable` and every key field must be present and not null, and a
  // field the entity does not declare is refused by name. The engines would not agree on any of
  // it: measured on 2 October 2026, PostgreSQL stored NULL in a required field and ClickHouse a
  // value nobody wrote. Section 8b; `errors/078` to `082`. Then every value must be one its
  // field's type holds (`typed`), and the row is returned as engines receive it.
  const Admission& admission = admission_.at(target);
  const auto declared = [&](const std::string& name) { return admission.declared.count(name) != 0; };
  const bool all_declared =
      std::all_of(values.begin(), values.end(), [&](const auto& item) { return declared(item.first); });
  const bool all_present = std::all_of(admission.required.begin(), admission.required.end(),
                                       [&](const std::string& name) { return values.count(name) != 0; });
  if (all_declared && all_present) {
    if (const std::string* name = null_required(values, admission.required)) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, *name) +
                               " is required and this row gives it null");
    }
    return typed(entity, admission, values);
  }
  for (const auto& [name, unused] : values) {
    if (!declared(name)) {
      throw ModelPlanningError(std::string(entity) + " declares no field " +
                               client_name(entity, name));
    }
  }
  for (const std::string& name : admission.required) {
    if (values.count(name) == 0) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, name) +
                               " is required and this row leaves it out");
    }
  }
  throw std::logic_error("admit: a row refused by no rule");  // unreachable: one of the loops threw
}

Row Session::typed(std::string_view entity, const Admission& admission, Row values,
                   std::string_view noun) const {
  // Section 8b, point 4: a value takes a form a filter of its type takes, and the type holds it
  // (`admission.hpp`). Each driver and engine used to convert what it was given in its own way,
  // measured on 7 October 2026 in the other two libraries: a decimal rounded by PostgreSQL was
  // truncated by ClickHouse, an integer outside int32 wrapped to the opposite sign. A row now
  // reaches every engine with each value in the form a filter gets.
  for (const auto& [name, kind, check] : admission.checks) {
    const auto found = values.find(name);
    if (found == values.end() || is_null(found->second)) continue;
    try {
      found->second = check(found->second);
    } catch (const detail::Misfit& misfit) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, name) + " is " + kind +
                               " and this " + std::string(noun) + " gives it " + misfit.what());
    }
  }
  return values;
}

namespace {

/// Whether a checked value is the given one in the form engines receive: the same alternative and
/// the same value - and for a decimal the same digits and scale, since `1.230 == 1.23` as numbers
/// and an engine would receive the first as written.
bool same_form(const Value& checked, const Value& given) {
  if (checked.index() != given.index()) return false;
  if (const auto* decimal = std::get_if<Decimal>(&checked)) {
    const Decimal& other = std::get<Decimal>(given);
    return decimal->negative() == other.negative() && decimal->scale() == other.scale() &&
           decimal->coefficient() == other.coefficient();
  }
  return checked == given;
}

}  // namespace

const Row& Session::checked_point_key(std::string_view entity, const PointRead& read,
                                      const Row& key, std::optional<Row>& changed) const {
  // The rules of `checked_key`, in its order and words, without a copy of the key when none is
  // needed: requirement 3.5 gives this library one percent of a point read, and copying the key
  // on every read cost more than the rest of the path (measured on 31 October 2026).
  for (const std::string& name : read.key) {
    if (is_null(key.at(name))) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, name) +
                               " is required and this key gives it null");
    }
  }
  for (const auto& [name, kind, check] : read.checks) {
    const Value& given = key.at(name);
    Value checked;
    try {
      checked = check(given);
    } catch (const detail::Misfit& misfit) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, name) + " is " + kind +
                               " and this key gives it " + misfit.what());
    }
    if (!same_form(checked, given)) {
      if (!changed) changed = key;
      (*changed)[name] = std::move(checked);
    }
  }
  return changed ? *changed : key;
}

Row Session::checked_key(std::string_view entity, const std::string& target, const Row& key,
                         const std::vector<std::string>& fields) const {
  // A key went to the engine as given until 31 October 2026, and each engine answered for it in
  // the other two libraries: `1.234` for a `decimal(12,2)` found no row on PostgreSQL and the row
  // stored as `1.23` on ClickHouse, and a boolean for an `int64` was an engine error on one and no
  // row on the other. A null first, then the types, each naming the first field in code-point
  // order, as a row's refusals do. `errors/131` to `136`.
  for (const std::string& name : fields) {
    if (is_null(key.at(name))) {
      throw ModelPlanningError(std::string(entity) + "." + client_name(entity, name) +
                               " is required and this key gives it null");
    }
  }
  return typed(entity, admission_.at(target), key, "key");
}

// --- schema -------------------------------------------------------------------------------------

void Session::ensure_schema() {
  const Use use(*this);
  if (placement_.contract() >= 4) {
    physical_ = detail::validate_generations(model_, placement_, engines_, project_id_);
    if (project_id_) detail::check_table_marks(placement_, engines_, *project_id_);
    report_physical();
    return;
  }
  std::vector<PhysicalFinding> findings;
  for (const Group& group : groups_) {
    const GroupPlacement& spot = placement_.placement_of(group.name);
    Keys keys;
    for (const std::string& member : group.members) keys[member] = model_.entity(member).key;
    for (const Materialization* material : spot.all()) {
      const std::vector<PhysicalFinding> found =
          engines_.at(material->engine)->ensure_schema(material->layout, keys);
      findings.insert(findings.end(), found.begin(), found.end());
    }
  }
  physical_ = std::move(findings);
  report_physical();
  Json fields = Json::object();
  fields.set("groups", static_cast<std::int64_t>(groups_.size()));
  detail::emit(log_, "sde.schema.applied", fields);
}

void Session::report_physical() const {
  if (physical_.empty()) return;
  std::set<std::string> tables;
  for (const PhysicalFinding& finding : physical_) tables.insert(finding.table);
  Json fields = Json::object();
  fields.set("findings", static_cast<std::int64_t>(physical_.size()));
  Json named = Json::array();
  for (const std::string& table : tables) named.as_array().push_back(table);
  fields.set("tables", std::move(named));
  detail::emit(log_, "sde.schema.physical_mismatch", fields);
}

// --- data ---------------------------------------------------------------------------------------

void Session::save(std::string_view entity, const Row& given) {
  const Use use(*this);
  const std::string target_entity =
      operation_target(entity, [this](std::string_view name) { return target_of(name); });
  const Row translated = fields_in(entity, given);
  const OperationShape& write = shape(target_entity, "write");
  const Row values = admit(entity, target_entity, translated);
  const auto [engine, materialization] = target(write, false);
  held(entity, target_entity, write.group, materialization->engine, {values}, false);
  const std::string& table = materialization->layout.table_for(target_entity);
  const std::int64_t started = now();
  try {
    engine->insert(table, detail::stamp_values(placement_, write.group, values));
    fan_out(target_entity, write.group, {values}, false);
  } catch (...) {
    // A failed write is the operation whose latency and errors matter most to a placement.
    observe(write, started, 1, "save", *materialization, std::current_exception());
    throw;
  }
  // The fan-out is inside the timed region, deliberately: it is what the client pays.
  observe(write, started, 1, "save", *materialization, nullptr);
}

void Session::save_many(std::string_view entity, const std::vector<Row>& given) {
  const Use use(*this);
  const std::string target_entity =
      operation_target(entity, [this](std::string_view name) { return target_of(name); });
  const OperationShape& write = shape(target_entity, "bulk_write");
  const auto [engine, materialization] = target(write, false);
  const GroupPlacement& spot = placement_.placement_of(write.group);
  const std::vector<std::string> columns =
      batch_columns(given, spot.write_epoch.has_value() ? 1 : 0);
  if (columns.empty()) return;
  std::vector<Row> rows;
  rows.reserve(given.size());
  try {
    for (const Row& row : given) rows.push_back(fields_in(entity, row));
  } catch (const ModelPlanningError& error) {
    throw BulkWriteRefused(error.what());
  }
  const Entity& spec = model_.entity(target_entity);
  const auto grouped = group_columns(model_, group_of(entity));
  std::set<std::string> declared;
  for (const auto& [name, unused] : grouped.at(target_entity)) declared.insert(name);
  std::set<std::string> required(spec.key.begin(), spec.key.end());
  for (const Field& field : spec.fields) {
    if (!field.nullable) required.insert(field.name);
  }
  const std::vector<std::string> fields = names_of(rows.front());
  const bool all_declared = std::all_of(fields.begin(), fields.end(),
                                        [&](const std::string& name) { return declared.count(name) != 0; });
  const bool all_required = std::all_of(required.begin(), required.end(), [&](const std::string& name) {
    return std::find(fields.begin(), fields.end(), name) != fields.end();
  });
  if (!all_declared || !all_required) {
    throw BulkWriteRefused(
        "batch fields must be declared and include the key and all non-nullable fields");
  }
  const Admission& admission = admission_.at(target_entity);
  for (std::size_t index = 0; index < rows.size(); ++index) {
    if (const std::string* name = null_required(rows[index], admission.required)) {
      throw BulkWriteRefused("row " + std::to_string(index) + ": " + std::string(entity) + "." +
                             client_name(entity, *name) + " is required and this row gives it null");
    }
    try {
      rows[index] = typed(entity, admission, std::move(rows[index]));
    } catch (const ModelPlanningError& error) {
      throw BulkWriteRefused("row " + std::to_string(index) + ": " + error.what());
    }
  }
  held(entity, target_entity, write.group, materialization->engine, rows, true);
  BulkWritable* writer = engine->capabilities().bulk;
  if (writer == nullptr) {
    throw BulkWriteRefused("this adapter does not support bulk writes (insert_many)");
  }
  for (const Materialization* copy : spot.also_write_targets()) {
    if (engines_.at(copy->engine)->capabilities().bulk == nullptr) {
      throw BulkWriteRefused("this adapter does not support bulk writes (insert_many)");
    }
  }
  std::vector<Row> stamped;
  stamped.reserve(rows.size());
  for (const Row& row : rows) stamped.push_back(detail::stamp_values(placement_, write.group, row));
  const std::string& table = materialization->layout.table_for(target_entity);
  const std::int64_t started = now();
  try {
    writer->insert_many(table, stamped);
    fan_out(target_entity, write.group, rows, true);
  } catch (...) {
    observe(write, started, rows.size(), "save_many", *materialization, std::current_exception());
    throw;
  }
  observe(write, started, rows.size(), "save_many", *materialization, nullptr);
}

// Format contract section 8b. ClickHouse 24.8 holds a date and a timestamp from 1900-01-01 to
// 2299-12-31 and moved a value outside to the nearer end without an error (measured on 1 November
// 2026: 1800-01-01 stored as 1900-01-01); 26.9 holds the contract's whole range. The range is the
// server's, and every engine the row goes to is asked - the one the write is routed to and each
// `also_write` copy - so that no copy is written before another refuses. An engine that is not
// `TemporalBounded`, or that answers nothing, holds them all.
void Session::held(std::string_view entity, const std::string& target, const std::string& group,
                   const std::string& engine, const std::vector<Row>& rows, bool batch) const {
  const Admission& admission = admission_.at(target);
  if (admission.temporal.empty()) return;
  std::vector<std::string> names{engine};
  for (const Materialization* copy : placement_.placement_of(group).also_write_targets()) {
    names.push_back(copy->engine);
  }
  for (const std::string& name : names) {
    TemporalBounded* bounded = engines_.at(name)->capabilities().temporal;
    if (bounded == nullptr) continue;
    const std::optional<TemporalRange> span = bounded->temporal_range();
    if (!span.has_value()) continue;
    for (std::size_t index = 0; index < rows.size(); ++index) {
      for (const auto& [field, kind] : admission.temporal) {
        const auto value = rows[index].find(field);
        if (value == rows[index].end() || is_null(value->second) || span->holds(kind, value->second)) {
          continue;
        }
        throw EngineError((batch ? "row " + std::to_string(index) + ": " : std::string()) + name +
                          " holds " + std::string(temporal_noun(kind)) + " " + span->describe() +
                          ", and this row gives " + std::string(entity) + "." +
                          client_name(entity, field) + " one outside it; nothing was sent");
      }
    }
  }
}

void Session::fan_out(const std::string& entity, const std::string& group,
                      const std::vector<Row>& rows, bool batch) {
  // Additionally, never authoritatively: a failure here does not interrupt the client's operation.
  // Inside a write transaction the fan-out waits for the commit - the copy is another engine,
  // outside the source's transaction, so a row written there now would survive a rollback.
  const GroupPlacement& spot = placement_.placement_of(group);
  for (const Materialization* copy : spot.also_write_targets()) {
    Deferred write{copy->engine, copy->layout.table_for(entity), group, copy->id, steady_ns(), rows,
                   batch};
    if (in_write_transaction_) {
      deferred_.push_back(std::move(write));
      continue;
    }
    replay_one(write);
  }
}

void Session::replay_one(const Deferred& write) {
  bool failed = false;
  try {
    Engine& engine = *engines_.at(write.engine);
    if (write.batch) {
      std::vector<Row> stamped;
      stamped.reserve(write.rows.size());
      for (const Row& row : write.rows) {
        stamped.push_back(detail::stamp_values(placement_, write.group, row));
      }
      BulkWritable* writer = engine.capabilities().bulk;
      if (writer == nullptr) {
        throw BulkWriteRefused("this adapter does not support bulk writes (insert_many)");
      }
      writer->insert_many(write.table, stamped);
    } else {
      engine.insert(write.table, detail::stamp_values(placement_, write.group, write.rows.front()));
    }
  } catch (const std::exception& error) {
    // The only place this library swallows a write failure: the row is in the source, which is the
    // copy that counts, and `verify` is the gate that refuses to switch reads while any remain.
    failed = true;
    Json fields = Json::object();
    fields.set("engine", write.engine);
    fields.set("table", write.table);
    fields.set("error", error_class(error));
    detail::emit(log_, "sde.migration.divergence", fields);
  }
  if (recorder_ != nullptr) {
    recorder_->record_fan_out(write.group, write.materialization, steady_ns() - write.queued_ns,
                              failed);
  }
}

std::optional<Row> Session::get(std::string_view entity, const Row& key, bool fresh) {
  const Use use(*this);
  // The model's key, exactly, of an entity of a model whose names nothing translates: the steps
  // below, without copying the key or building a lookup key. Anything else - a hashed model, another
  // key, an entity the model does not declare - takes the general path, which is the one refusing.
  if (const auto known = point_reads_.find(entity);
      known != point_reads_.end() && std::ranges::equal(key | std::views::keys, known->second.key)) {
    const PointRead::Place& place =
        fresh || in_write_transaction_ ? known->second.source : known->second.routed;
    // Names nothing translates, so the entity is its own target and the key is the model's.
    std::optional<Row> changed;
    return read_one(*known->second.shape, entity, *place.engine, *place.materialization,
                    *place.table, checked_point_key(entity, known->second, key, changed));
  }
  const std::string target_entity =
      operation_target(entity, [this](std::string_view name) { return target_of(name); });
  const Row given = fields_in(entity, key);
  const Entity* declared = model_.find_entity(target_entity);
  if (declared == nullptr) throw no_entity(entity);
  const Entity& spec = *declared;
  std::vector<std::string> expected = spec.key;
  std::sort(expected.begin(), expected.end());
  if (names_of(given) != expected) {
    std::vector<std::string> wanted;
    for (const std::string& name : expected) wanted.push_back(client_name(entity, name));
    std::sort(wanted.begin(), wanted.end());
    std::vector<std::string> received;
    for (const auto& [name, unused] : given) received.push_back(client_name(entity, name));
    std::sort(received.begin(), received.end());
    throw ModelPlanningError("a point read of " + std::string(entity) + " needs exactly its key " +
                             python_repr(wanted) + ", and was given " + python_repr(received) +
                             ". A partial key is a range read, which is a different shape and may "
                             "well be routed somewhere else.");
  }
  const Row checked = checked_key(entity, target_entity, given, expected);
  const OperationShape& read = shape(target_entity, "point_read", expected);
  const auto [engine, materialization] = target(read, fresh);
  return read_one(read, entity, *engine, *materialization,
                  materialization->layout.table_for(target_entity), checked);
}

std::optional<Row> Session::read_one(const OperationShape& read, std::string_view entity,
                                     Engine& engine, const Materialization& served,
                                     const std::string& table, const Row& given) {
  const std::int64_t started = now();
  std::optional<Row> row;
  try {
    row = engine.get(table, given);
  } catch (...) {
    observe(read, started, 0, "get", served, std::current_exception());
    throw;
  }
  observe(read, started, row ? 1 : 0, "get", served, nullptr);
  if (!row) return std::nullopt;
  return fields_out(entity, detail::logical_row(placement_, std::move(*row)));
}

std::pair<std::string, ReadPlan> Session::prepare_read(
    std::string_view entity, const std::optional<Row>& where, const std::optional<Range>& bounds,
    const std::optional<std::string>& order_by, bool descending, const std::optional<Row>& after,
    PageLimit limit, bool paginate) const {
  // A name the hashing map does not know is the map's refusal (`DeclarationError`), as in the
  // reference; a name the model does not declare is the query's.
  const std::string target_entity = target_of(entity);
  const Entity* spec = model_.find_entity(target_entity);
  if (spec == nullptr) throw QueryRefused("query refers to an entity this model does not declare");
  const auto translated = [&](const std::optional<Row>& values) -> std::optional<Row> {
    if (!values) return std::nullopt;
    try {
      return fields_in(entity, *values);
    } catch (const ModelPlanningError& error) {
      throw QueryRefused(error.what());
    }
  };
  const auto field = [&](const std::string& name) {
    const std::optional<Row> mapped = translated(Row{{name, Null{}}});
    return mapped->begin()->first;
  };
  std::optional<Range> range;
  if (bounds) range = Range{field(bounds->field), bounds->low, bounds->high};
  std::vector<ReadColumn> columns;
  const auto grouped = group_columns(model_, group_of(entity));
  for (const auto& [name, type] : as_map(grouped.at(target_entity))) {
    columns.push_back(ReadColumn{name, type});
  }
  ReadOptions options;
  options.where = translated(where);
  options.bounds = range;
  if (order_by) options.order_by = field(*order_by);
  options.descending = descending;
  options.after = translated(after);
  options.limit = limit;
  options.paginate = paginate;
  return {target_entity, plan_read(columns, spec->key, options)};
}

namespace {

void read_projection(const Materialization& material, const std::string& entity,
                     const ReadPlan& plan, bool count) {
  std::set<std::string> required;
  for (const ReadFilter& filter : plan.filters) required.insert(filter.column.name);
  if (!count) {
    for (const ReadColumn& column : plan.columns) required.insert(column.name);
  }
  const auto available = material.layout.columns.find(entity);
  for (const std::string& name : required) {
    if (available == material.layout.columns.end() || available->second.count(name) == 0) {
      throw QueryRefused(
          "the routed materialization does not contain every field this query needs; request "
          "fresh=True to read the source or have the placement revised");
    }
  }
}

}  // namespace

ScanPage Session::scan(std::string_view entity, const ScanOptions& options) {
  const Use use(*this);
  const auto [target_entity, plan] =
      prepare_read(entity, options.where, options.bounds, options.order_by, options.descending,
                   options.after, options.limit, true);
  const OperationShape* read = nullptr;
  if (!options.bounds) {
    read = &shape(target_entity, "full_scan");
  } else {
    const auto ranged = std::find_if(plan.filters.begin(), plan.filters.end(), [](const ReadFilter& f) {
      return f.operation == ReadOperation::ge || f.operation == ReadOperation::lt;
    });
    read = &shape(target_entity, "range_read", {ranged->column.name});
  }
  const auto [engine, material] = target(*read, options.fresh);
  read_projection(*material, target_entity, plan, false);
  Queryable* reader = engine->capabilities().query;
  if (reader == nullptr) {
    throw QueryRefused("this adapter does not support logical reads (select_rows)");
  }
  const std::string& table = material->layout.table_for(target_entity);
  const std::int64_t started = now();
  ScanPage page;
  try {
    std::vector<Row> rows = reader->select_rows(table, plan);
    const auto limit = static_cast<std::size_t>(plan.limit);
    if (rows.size() > limit) {
      Row position;
      for (const ReadColumn& column : plan.order) position[column.name] = rows[limit - 1].at(column.name);
      page.next_after = fields_out(entity, std::move(position));
      rows.resize(limit);
    }
    for (Row& row : rows) page.rows.push_back(fields_out(entity, std::move(row)));
  } catch (...) {
    observe(*read, started, 0, "scan", *material, std::current_exception(), &plan);
    throw;
  }
  observe(*read, started, page.rows.size(), "scan", *material, nullptr, &plan);
  return page;
}

std::uint64_t Session::count(std::string_view entity, const CountOptions& options) {
  const Use use(*this);
  const auto [target_entity, plan] =
      prepare_read(entity, options.where, options.bounds, std::nullopt, false, std::nullopt,
                   PageLimit{}, false);
  const OperationShape& aggregate = shape(target_entity, "aggregate");
  const auto [engine, material] = target(aggregate, options.fresh);
  read_projection(*material, target_entity, plan, true);
  const Capabilities offered = engine->capabilities();
  if (offered.count == nullptr) {
    throw QueryRefused(offered.count_refusal.empty()
                           ? "this adapter does not support counts (count_rows)"
                           : offered.count_refusal);
  }
  const std::string& table = material->layout.table_for(target_entity);
  const std::int64_t started = now();
  std::uint64_t result = 0;
  try {
    result = offered.count->count_rows(table, plan);
  } catch (...) {
    observe(aggregate, started, 0, "count", *material, std::current_exception(), &plan);
    throw;
  }
  observe(aggregate, started, 1, "count", *material, nullptr, &plan);
  return result;
}

NumericSummary Session::summarize(std::string_view entity, std::string_view field,
                                  const SummaryOptions& options) {
  const Use use(*this);
  const auto [target_entity, plan] =
      prepare_read(entity, options.where, options.bounds, std::nullopt, false, std::nullopt,
                   PageLimit{}, false);
  std::string name;
  try {
    name = fields_in(entity, Row{{std::string(field), Null{}}}).begin()->first;
  } catch (const ModelPlanningError& error) {
    throw QueryRefused(error.what());
  }
  const auto column = std::find_if(plan.columns.begin(), plan.columns.end(),
                                   [&](const ReadColumn& c) { return c.name == name; });
  if (column == plan.columns.end()) {
    throw QueryRefused("summary refers to a field this entity does not declare");
  }
  (void)summary_scale(*column, options.mean_scale);
  const OperationShape& aggregate = shape(target_entity, "aggregate");
  const auto [engine, material] = target(aggregate, options.fresh);
  read_projection(*material, target_entity, plan, true);
  const auto available = material->layout.columns.find(target_entity);
  if (available == material->layout.columns.end() || available->second.count(name) == 0) {
    throw QueryRefused("the routed materialization does not contain the summary field");
  }
  const Capabilities offered = engine->capabilities();
  if (offered.summary == nullptr) {
    throw QueryRefused(offered.summary_refusal.empty()
                           ? "this adapter does not support numeric summaries (summarize_rows)"
                           : offered.summary_refusal);
  }
  const std::string& table = material->layout.table_for(target_entity);
  const std::int64_t started = now();
  NumericSummary summary;
  try {
    summary = numeric_summary(offered.summary->summarize_rows(table, plan, *column), *column,
                              options.mean_scale);
  } catch (...) {
    observe(aggregate, started, 0, "summarize", *material, std::current_exception(), &plan);
    throw;
  }
  observe(aggregate, started, 1, "summarize", *material, nullptr, &plan);
  return summary;
}

StorageMeasurement Session::measure_storage() {
  const Use use(*this);
  std::map<std::string, std::vector<std::pair<std::string, const Materialization*>>> by_engine;
  for (const auto& [name, spot] : placement_.groups()) {
    by_engine[spot.source.engine].emplace_back(name, &spot.source);
  }
  StorageMeasurement out;
  for (const auto& [engine_name, members] : by_engine) {
    StorageMeasurable* reader = engines_.at(engine_name)->capabilities().storage;
    if (reader == nullptr) {
      for (const auto& [name, unused] : members) out.unavailable[name] = "unsupported";
      continue;
    }
    std::set<std::string> tables;
    for (const auto& [name, source] : members) {
      for (const auto& [entity, table] : source->layout.tables) tables.insert(table);
    }
    std::map<std::string, std::pair<std::int64_t, std::int64_t>> found;
    try {
      found = reader->storage_sizes(std::vector<std::string>(tables.begin(), tables.end()));
    } catch (const ResourceBusy&) {
      throw;  // misuse of an adapter is the caller's to see, not an unknown size
    } catch (const ResourceClosed&) {
      throw;
    } catch (const std::exception& error) {
      for (const auto& [name, unused] : members) out.unavailable[name] = storage_refusal(error);
      continue;
    }
    for (const auto& [name, source] : members) {
      StorageSize size{name, source->id, engine_name, 0, 0};
      bool complete = true;
      for (const auto& [entity, table] : source->layout.tables) {
        const auto measured = found.find(table);
        if (measured == found.end()) {
          complete = false;
          break;
        }
        size.total_bytes += measured->second.first;
        size.secondary_index_bytes += measured->second.second;
      }
      if (!complete) {
        out.unavailable[name] = "missing_table";
        continue;
      }
      if (recorder_ != nullptr) {
        recorder_->record_storage(name, size.total_bytes, size.secondary_index_bytes);
      }
      out.sizes.push_back(std::move(size));
    }
  }
  for (const auto& [name, reason] : out.unavailable) {
    Json fields = Json::object();
    fields.set("engine", placement_.placement_of(name).source.engine);
    fields.set("reason", reason);
    detail::emit(log_, "sde.telemetry.storage_unavailable", fields);
  }
  std::sort(out.sizes.begin(), out.sizes.end(),
            [](const StorageSize& a, const StorageSize& b) { return a.group < b.group; });
  return out;
}

// --- book streams -------------------------------------------------------------------------------

class Session::StreamSink final : public BookSink {
 public:
  StreamSink(Session& session, std::string target, const OperationShape& shape, std::string symbol,
             std::string exchange)
      : session_(session),
        target_(std::move(target)),
        shape_(shape),
        symbol_(std::move(symbol)),
        exchange_(std::move(exchange)) {}

  void send_whole(BookSide side, const std::vector<BookLevel>& levels,
                  std::int64_t timestamp_ns) override {
    session_.book_write(target_, shape_, symbol_, exchange_, side, levels, timestamp_ns, true);
  }
  void send_changes(BookSide side, const std::vector<BookLevel>& levels,
                    std::int64_t timestamp_ns) override {
    session_.book_write(target_, shape_, symbol_, exchange_, side, levels, timestamp_ns, false);
  }

 private:
  Session& session_;
  std::string target_;
  const OperationShape& shape_;
  std::string symbol_;
  std::string exchange_;
};

BookStream Session::book_stream(std::string_view entity, const std::string& symbol,
                                const std::string& exchange, BookStreamMode mode, Resync resync) {
  const Use use(*this);
  // The entity as the model knows it, as both other libraries look it up for a stream.
  const std::string target_entity = target_of(entity);
  const OperationShape& write = shape(target_entity, "bulk_write");
  Engine* engine = target(write, false).first;
  BookWritable* books = engine->capabilities().books;
  if (books == nullptr) {
    throw EngineError(std::string(entity) +
                      " is placed on an engine that does not take a book by price: a book stream "
                      "writes to the orderbook engine, which applies an update by price and "
                      "replaces a side whole");
  }
  if (!books->supports_replace_side()) {
    throw EngineError(
        "this orderbook server does not replace a side of a book (capability replace_side), which "
        "a book stream needs: in full mode for every update, in incremental mode for each resync. "
        "Upgrade the server; nothing was sent.");
  }
  books->check_book(symbol, exchange);
  BookStreamOptions options;
  options.mode = mode;
  options.resync = resync;
  return BookStream(std::make_shared<StreamSink>(*this, target_entity, write, symbol, exchange),
                    std::move(options));
}

void Session::book_write(const std::string& target_entity, const OperationShape& write,
                         const std::string& symbol, const std::string& exchange, BookSide side,
                         const std::vector<BookLevel>& levels, std::int64_t timestamp_ns,
                         bool whole) {
  const Use use(*this);
  const auto [engine, materialization] = target(write, false);
  if (!placement_.placement_of(write.group).also_write.empty()) {
    // Unreachable while a map refuses copies of a group without generations, which every group on
    // the orderbook engine is. Refused rather than skipped if that ever changes: a copy that misses
    // the stream's updates is a copy that is silently wrong.
    throw EngineError(target_entity +
                      " has copies being written, and a book stream writes only the source");
  }
  BookWritable* books = engine->capabilities().books;
  if (books == nullptr) {
    throw EngineError(target_entity + " is placed on an engine that does not take a book by price");
  }
  const std::string& table = materialization->layout.table_for(target_entity);
  const std::int64_t started = now();
  try {
    if (whole) {
      books->replace_levels(table, symbol, exchange, side, timestamp_ns, levels);
    } else {
      books->apply_levels(table, symbol, exchange, side, timestamp_ns, levels);
    }
  } catch (...) {
    observe(write, started, levels.size(), "book_stream", *materialization,
            std::current_exception());
    throw;
  }
  observe(write, started, levels.size(), "book_stream", *materialization, nullptr);
}

Book Session::book_at(std::string_view entity, const std::string& symbol,
                      const std::string& exchange, std::int64_t at_ns,
                      std::optional<std::int64_t> depth, bool fresh) {
  const Use use(*this);
  const std::string target_entity = target_of(entity);
  const auto field = [&](const std::string& name) {
    try {
      return fields_in(entity, Row{{name, Value()}}).begin()->first;
    } catch (const ModelPlanningError& error) {
      throw QueryRefused(std::string(entity) + " is not a book: it has no field '" + name + "' (" +
                         error.what() + ")");
    }
  };
  const std::string moment = field("timestamp_ns");
  std::vector<std::string> equal = {field("symbol"), field("exchange")};
  std::sort(equal.begin(), equal.end());
  const OperationShape& read = shape(target_entity, "range_read", {moment});
  const auto [engine, materialization] = target(read, fresh);
  BookWritable* books = engine->capabilities().books;
  if (books == nullptr) {
    throw QueryRefused(std::string(entity) +
                       " is placed on an engine that does not compose a book: the orderbook "
                       "engine does");
  }
  const std::string& table = materialization->layout.table_for(target_entity);
  const std::int64_t started = now();
  // Recorded as the reference records it: a range read of the time, filtered on the book's names.
  const Filter filter{equal, moment};
  Book book;
  try {
    book = books->book_at(table, symbol, exchange, at_ns, depth);
  } catch (...) {
    if (recorder_ != nullptr) recorder_->record(read, steady_ns() - started, 0, true, &filter);
    throw;
  }
  if (recorder_ != nullptr) {
    recorder_->record(read, steady_ns() - started, book.bid.size() + book.ask.size(), false, &filter);
  }
  return book;
}

void Session::observe(const OperationShape& shape, std::int64_t started, std::uint64_t rows,
                      std::string_view operation, const Materialization& served,
                      const std::exception_ptr& error, const ReadPlan* plan) {
  if (recorder_ == nullptr && !hook_) return;
  const std::int64_t elapsed = steady_ns() - started;
  const bool failed = static_cast<bool>(error);
  if (recorder_ != nullptr) {
    if (plan == nullptr) {
      recorder_->record(shape, elapsed, rows, failed);
    } else {
      const Filter filter = predicates(*plan);
      recorder_->record(shape, elapsed, rows, failed, &filter);
    }
  }
  if (hook_) call_hook(operation, shape.entity, shape.group, shape.id, served, elapsed, rows, error);
}

void Session::call_hook(std::string_view operation, const std::string& entity,
                        const std::string& group, const std::string& shape,
                        const Materialization& served, std::int64_t elapsed, std::uint64_t rows,
                        const std::exception_ptr& error) {
  try {
    OperationRecord record;
    record.operation = std::string(operation);
    record.entity = application_name(entity);
    record.group = application_name(group);
    record.shape = shape;
    record.engine = served.engine;
    record.dialect = std::string(engines_.at(served.engine)->dialect());
    record.materialization = served.id;
    record.duration_ns = elapsed;
    record.rows = rows;
    record.outcome = outcome_of(error);
    hook_(record);
  } catch (...) {  // NOLINT(bugprone-empty-catch): the application's hook never fails its operation
  }
}

std::string Session::application_name(const std::string& model_name) const {
  const auto found = application_names_.find(model_name);
  return found == application_names_.end() ? model_name : found->second;
}

// --- transactions -------------------------------------------------------------------------------

void Session::transaction(const std::vector<std::string>& entities,
                          const std::function<void()>& body) {
  const Use use(*this);
  // Named as the client names them, so that an error and the entities passed are in one language.
  std::vector<std::string> names = entities;
  if (names.empty()) {
    if (!declared_.empty()) {
      names = declared_;
    } else {
      for (const Entity& entity : model_.entities()) names.push_back(entity.name);
    }
  }
  std::set<std::string> groups;
  for (const std::string& name : names) groups.insert(group_of(name).name);
  if (groups.size() > 1) {
    std::vector<std::string> sorted = names;
    std::sort(sorted.begin(), sorted.end());
    std::map<std::string, std::vector<std::string>> by_group;
    for (const std::string& name : sorted) by_group[group_of(name).name].push_back(name);
    std::string layout;
    for (const auto& [group, members] : by_group) {
      if (!layout.empty()) layout += "; ";
      layout += group + ": ";
      for (std::size_t i = 0; i < members.size(); ++i) {
        if (i > 0) layout += ", ";
        layout += members[i];
      }
    }
    throw ModelPlanningError(
        "a transaction cannot span colocation groups (" + layout +
        "). One group is one engine and one engine's transaction; there is no distributed "
        "transaction here and there will not be one. If these entities have to commit together, "
        "declare it with `atomic_with` on either side, and the planner will place them in the same "
        "engine - which turns the requirement into a placement constraint instead of a two-phase "
        "commit.");
  }
  const Group& group = group_of(names.front());
  const Materialization& source = placement_.placement_of(group.name).source;
  Engine& engine = *engines_.at(source.engine);
  const bool previous = in_write_transaction_;
  const std::size_t outer = deferred_.size();
  in_write_transaction_ = true;
  bool committed = false;
  const auto settle = [&] {
    in_write_transaction_ = previous;
    std::vector<Deferred> pending(std::make_move_iterator(deferred_.begin() + static_cast<std::ptrdiff_t>(outer)),
                                  std::make_move_iterator(deferred_.end()));
    deferred_.resize(outer);
    if (committed && !previous) {
      // Replayed after the source transaction has committed, and only by the outermost one.
      for (const Deferred& write : pending) replay_one(write);
    } else if (committed) {
      // A nested block returning to a transaction still open has committed nothing yet.
      for (Deferred& write : pending) deferred_.push_back(std::move(write));
    }
    // Rolled back: the rows never existed in the source, so they must never exist in the copy.
  };
  // The whole transaction is one record of the hook, beside a record of each operation in it:
  // from opening to its end, committed or not.
  const std::int64_t started = hook_ ? steady_ns() : 0;
  try {
    engine.transaction(body);
    committed = true;
  } catch (...) {
    if (hook_) {
      call_hook("transaction", names.front(), group.name, "", source, steady_ns() - started, 0,
                std::current_exception());
    }
    settle();
    throw;
  }
  if (hook_) {
    call_hook("transaction", names.front(), group.name, "", source, steady_ns() - started, 0,
              nullptr);
  }
  settle();
}

}  // namespace sde
